"""Mouse event counter using evdev.

Reads mouse movement, clicks, and scroll events from all
mouse-classified devices.  Tracks per-device with per-button
breakdown, directional scroll, double-clicks, mouse speed,
and button hold duration.
"""

import logging
import select
import threading
import time as _time
from collections import defaultdict
from typing import Optional

from evdev import InputDevice, ecodes

from .device_discovery import DeviceInfo, discover_devices

logger = logging.getLogger(__name__)

# Button code -> field name suffix
_BTN_FIELDS: dict[int, str] = {
    ecodes.BTN_LEFT: "left",
    ecodes.BTN_RIGHT: "right",
    ecodes.BTN_MIDDLE: "middle",
    ecodes.BTN_SIDE: "side",
    ecodes.BTN_EXTRA: "extra",
    ecodes.BTN_FORWARD: "forward",
    ecodes.BTN_BACK: "back",
    ecodes.BTN_TASK: "task",
}

# Touchpad finger-count metrics.
# BTN_TOOL_*TAP codes are sustained states (set to 1 for the entire
# duration N fingers are down), not tap events.  We track 0→1 transitions
# only to count individual finger-down events.
_TOUCHPAD_FINGER_CODES: dict[int, str] = {
    ecodes.BTN_TOUCH: "touches",
    ecodes.BTN_TOOL_FINGER: "one_finger",
    ecodes.BTN_TOOL_DOUBLETAP: "two_finger",
    ecodes.BTN_TOOL_TRIPLETAP: "three_finger",
    ecodes.BTN_TOOL_QUADTAP: "four_finger",
    ecodes.BTN_TOOL_QUINTTAP: "five_finger",
}

# Double-click threshold (seconds between left clicks)
_DOUBLE_CLICK_MAX_MS = 500

# Speed tracking window (moving average over this many seconds)
_SPEED_WINDOW = 2.0


def _default_mouse_counts() -> dict:
    fields = {
        "clicks": 0,
        "clicks_left": 0,
        "clicks_right": 0,
        "clicks_middle": 0,
        "clicks_side": 0,
        "clicks_extra": 0,
        "clicks_forward": 0,
        "clicks_back": 0,
        "clicks_task": 0,
        "clicks_gesture": 0,
        "clicks_smartshift": 0,
        "clicks_other": 0,
        "clicks_double": 0,
        "touches": 0,
        "one_finger": 0,
        "two_finger": 0,
        "three_finger": 0,
        "four_finger": 0,
        "five_finger": 0,
        "scroll_up": 0,
        "scroll_down": 0,
        "scroll_left": 0,
        "scroll_right": 0,
        "scrollY": 0,
        "scrollX": 0,
        "deltaX": 0,
        "deltaY": 0,
        "mouse_speed_max": 0.0,
        "buttons_held_ms": 0,
    }
    return fields


class MouseCounter:
    """Counts mouse clicks, movement, scroll, and derived metrics
    from all connected pointing devices via evdev.

    Tracks:
      - Per-button click counts (left, right, middle, side, extra, etc.)
      - Double-click count
      - Directional scroll (up, down, left, right)
      - Mouse movement distance (pixels, horizontal and vertical)
      - Peak mouse speed (px/s)
      - Button hold duration (ms)
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None

        self._device_data: dict[str, dict] = defaultdict(_default_mouse_counts)
        self._devices: dict[str, InputDevice] = {}
        self._device_names: dict[str, str] = {}
        self._last_abs: dict[str, tuple[int | None, int | None]] = {}

        # Double-click detection
        self._last_left_click: dict[str, float] = {}

        # Button hold tracking: {device_path: {code: press_time}}
        self._held_buttons: dict[str, dict[int, float]] = defaultdict(dict)

        # Finger state tracking for edge detection {path: {code: bool}}
        self._finger_state: dict[str, dict[int, bool]] = defaultdict(dict)

        # Speed tracking: {device_path: [(timestamp, dx, dy)]}
        self._movement_history: dict[str, list[tuple[float, int, int]]] = defaultdict(list)

        self._snapshot: dict[str, dict] = {}
        self._has_new = threading.Event()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self):
        if self._running:
            return
        self._running = True
        self._scan_and_open()
        self._thread = threading.Thread(target=self._run, daemon=True, name="aw-mouse")
        self._thread.start()
        logger.info(
            "Mouse counter started with %d device(s): %s",
            len(self._devices),
            list(self._device_names.values()),
        )

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=3)
        for dev in self._devices.values():
            try:
                dev.close()
            except OSError:
                pass
        self._devices.clear()
        logger.info("Mouse counter stopped")

    def next_event(self) -> dict:
        """Consume accumulated mouse data and return per-device snapshot."""
        with self._lock:
            snapshot = dict(self._snapshot)
            self._snapshot.clear()
            self._has_new.clear()
        return snapshot

    def has_new_event(self) -> bool:
        return self._has_new.is_set()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _scan_and_open(self):
        discovered = discover_devices()
        current = set(self._devices.keys())

        for info in discovered:
            if not info.is_mouse():
                continue
            if info.path in current:
                continue
            try:
                dev = InputDevice(info.path)
                self._devices[info.path] = dev
                self._device_names[info.path] = info.name
                self._last_abs[info.path] = (None, None)
                logger.info("Opened mouse: %s (%s)", info.name, info.path)
            except (OSError, PermissionError) as e:
                logger.warning("Cannot open mouse %s (%s): %s", info.name, info.path, e)

        for path in list(self._devices.keys()):
            if path not in {d.path for d in discovered if d.is_mouse()}:
                try:
                    self._devices[path].close()
                except OSError:
                    pass
                del self._devices[path]
                del self._device_names[path]
                self._last_abs.pop(path, None)
                self._held_buttons.pop(path, None)
                self._last_left_click.pop(path, None)
                logger.info("Closed disconnected mouse: %s", path)

    def _ensure_snapshot(self, path: str):
        if path not in self._snapshot:
            self._snapshot[path] = _default_mouse_counts()

    def _read_events(self, dev: InputDevice):
        path = dev.path
        try:
            events = dev.read()
        except (BlockingIOError, OSError):
            return

        data = self._device_data[path]
        held = self._held_buttons[path]
        last_x, last_y = self._last_abs.get(path, (None, None))
        now = _time.monotonic()

        with self._lock:
            for event in events:
                if event.type == ecodes.EV_KEY:
                    if event.value == 1:  # press
                        field = _BTN_FIELDS.get(event.code)
                        key = f"clicks_{field}" if field else "clicks_other"
                        data[key] += 1
                        data["clicks"] += 1
                        self._ensure_snapshot(path)
                        self._snapshot[path][key] += 1
                        self._snapshot[path]["clicks"] += 1

                        # Track touchpad finger-down events (edge detection:
                        # count only 0→1 transitions, not sustained state).
                        finger_metric = _TOUCHPAD_FINGER_CODES.get(event.code)
                        if finger_metric:
                            if not self._finger_state.get(path, {}).get(event.code, False):
                                data[finger_metric] += 1
                                self._snapshot[path][finger_metric] += 1
                            self._finger_state.setdefault(path, {})[event.code] = True

                        # Double-click detection (left button only)

                    elif event.value == 0:  # release
                        # Track finger-up for edge detection
                        if event.code in _TOUCHPAD_FINGER_CODES:
                            self._finger_state.setdefault(path, {})[event.code] = False

                        press_time = held.pop(event.code, None)
                        if event.code == ecodes.BTN_LEFT:
                            last_time = self._last_left_click.get(path)
                            if last_time is not None and (now - last_time) * 1000 < _DOUBLE_CLICK_MAX_MS:
                                data["clicks_double"] += 1
                                self._snapshot[path]["clicks_double"] += 1
                            self._last_left_click[path] = now

                        # Button hold tracking
                        held[event.code] = now
                        self._has_new.set()

                    elif event.value == 0:  # release
                        press_time = held.pop(event.code, None)
                        if press_time is not None:
                            duration_ms = int((now - press_time) * 1000)
                            data["buttons_held_ms"] += duration_ms
                            self._ensure_snapshot(path)
                            self._snapshot[path]["buttons_held_ms"] += duration_ms

                elif event.type == ecodes.EV_REL:
                    if event.code == ecodes.REL_X:
                        delta = event.value
                        data["deltaX"] += abs(delta)
                        self._ensure_snapshot(path)
                        self._snapshot[path]["deltaX"] += abs(delta)
                        self._track_movement(path, now, delta, 0)
                        self._has_new.set()
                    elif event.code == ecodes.REL_Y:
                        delta = event.value
                        data["deltaY"] += abs(delta)
                        self._ensure_snapshot(path)
                        self._snapshot[path]["deltaY"] += abs(delta)
                        self._track_movement(path, now, 0, delta)
                        self._has_new.set()
                    elif event.code == ecodes.REL_WHEEL:
                        if event.value > 0:
                            data["scroll_down"] += 1
                            self._ensure_snapshot(path)
                            self._snapshot[path]["scroll_down"] += 1
                        else:
                            data["scroll_up"] += 1
                            self._ensure_snapshot(path)
                            self._snapshot[path]["scroll_up"] += 1
                        data["scrollY"] += abs(event.value)
                        self._snapshot[path]["scrollY"] += abs(event.value)
                        self._has_new.set()
                    elif event.code == ecodes.REL_HWHEEL:
                        if event.value > 0:
                            data["scroll_right"] += 1
                            self._ensure_snapshot(path)
                            self._snapshot[path]["scroll_right"] += 1
                        else:
                            data["scroll_left"] += 1
                            self._ensure_snapshot(path)
                            self._snapshot[path]["scroll_left"] += 1
                        data["scrollX"] += abs(event.value)
                        self._snapshot[path]["scrollX"] += abs(event.value)
                        self._has_new.set()

                elif event.type == ecodes.EV_ABS:
                    if event.code == ecodes.ABS_X:
                        if last_x is not None:
                            delta = event.value - last_x
                            data["deltaX"] += abs(delta)
                            self._ensure_snapshot(path)
                            self._snapshot[path]["deltaX"] += abs(delta)
                            self._track_movement(path, now, delta, 0)
                            self._has_new.set()
                        last_x = event.value
                    elif event.code == ecodes.ABS_Y:
                        if last_y is not None:
                            delta = event.value - last_y
                            data["deltaY"] += abs(delta)
                            self._ensure_snapshot(path)
                            self._snapshot[path]["deltaY"] += abs(delta)
                            self._track_movement(path, now, 0, delta)
                            self._has_new.set()
                        last_y = event.value

            self._last_abs[path] = (last_x, last_y)

    def _track_movement(self, path: str, now: float, dx: int, dy: int):
        """Record a movement event and update speed metrics."""
        history = self._movement_history[path]
        history.append((now, dx, dy))

        # Remove events older than speed window
        cutoff = now - _SPEED_WINDOW
        while history and history[0][0] < cutoff:
            history.pop(0)

        # Calculate current speed (px/s over the window)
        if len(history) >= 2 and history[-1][0] > history[0][0]:
            total_distance = sum(abs(h[1]) + abs(h[2]) for h in history)
            duration = history[-1][0] - history[0][0]
            if duration > 0:
                speed = total_distance / duration
                if speed > self._device_data[path].get("mouse_speed_max", 0):
                    self._device_data[path]["mouse_speed_max"] = float(speed)
                    self._ensure_snapshot(path)
                    self._snapshot[path]["mouse_speed_max"] = float(speed)

    def _run(self):
        rescan_interval = 5.0
        last_rescan = 0.0

        while self._running:
            now = _time.monotonic()
            if now - last_rescan > rescan_interval:
                self._scan_and_open()
                last_rescan = now

            with self._lock:
                fds = {dev.fd: dev for dev in self._devices.values()}

            if not fds:
                _time.sleep(0.25)
                continue

            try:
                readable, _, _ = select.select(list(fds.keys()), [], [], 0.25)
            except (OSError, ValueError):
                continue

            for fd in readable:
                dev = fds.get(fd)
                if dev:
                    self._read_events(dev)
