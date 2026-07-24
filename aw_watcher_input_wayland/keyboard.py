"""Keyboard event counter using evdev.

Reads EV_KEY events from all keyboard-classified devices.
Tracks per-device press counts, per-key heatmap data,
category breakdowns (backspace, modifiers, arrows, etc.),
key hold duration, and typing speed metrics.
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

# Keycode -> field suffix for category-level tracking
# These are grouped so related keys merge into one counter per heartbeat.

_ENTER_KEYS = {ecodes.KEY_ENTER, ecodes.KEY_KPENTER}
_SPACE_KEYS = {ecodes.KEY_SPACE}
_BACKSPACE_KEYS = {ecodes.KEY_BACKSPACE}
_DELETE_KEYS = {ecodes.KEY_DELETE}
_TAB_KEYS = {ecodes.KEY_TAB}
_ESCAPE_KEYS = {ecodes.KEY_ESC}
_ARROW_KEYS = {ecodes.KEY_UP, ecodes.KEY_DOWN, ecodes.KEY_LEFT, ecodes.KEY_RIGHT}
_NAV_KEYS = {
    ecodes.KEY_HOME, ecodes.KEY_END, ecodes.KEY_PAGEUP, ecodes.KEY_PAGEDOWN,
    ecodes.KEY_INSERT,
}
_FUNCTION_KEYS = set(range(ecodes.KEY_F1, ecodes.KEY_F12 + 1))
_NUMPAD_KEYS = set(range(ecodes.KEY_KP0, ecodes.KEY_KP9 + 1)) | {
    ecodes.KEY_KPMINUS, ecodes.KEY_KPPLUS, ecodes.KEY_KPDOT,
    ecodes.KEY_KPSLASH, ecodes.KEY_KPASTERISK, ecodes.KEY_KPJPCOMMA,
    ecodes.KEY_KPEQUAL, ecodes.KEY_KPPLUSMINUS,
}
_SHIFT_KEYS = {ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT}
_CTRL_KEYS = {ecodes.KEY_LEFTCTRL, ecodes.KEY_RIGHTCTRL}
_ALT_KEYS = {ecodes.KEY_LEFTALT, ecodes.KEY_RIGHTALT}
_META_KEYS = {ecodes.KEY_LEFTMETA, ecodes.KEY_RIGHTMETA}

# Category name -> set of keycodes
_CATEGORIES: dict[str, set[int]] = {
    "enter": _ENTER_KEYS,
    "space": _SPACE_KEYS,
    "backspace": _BACKSPACE_KEYS,
    "delete": _DELETE_KEYS,
    "tab": _TAB_KEYS,
    "escape": _ESCAPE_KEYS,
    "arrow": _ARROW_KEYS,
    "nav": _NAV_KEYS,
    "function": _FUNCTION_KEYS,
    "numpad": _NUMPAD_KEYS,
    "shift": _SHIFT_KEYS,
    "ctrl": _CTRL_KEYS,
    "alt": _ALT_KEYS,
    "meta": _META_KEYS,
}

# Build keycode -> human-readable name mapping (from ecodes.KEY dict)
_KEY_NAMES: dict[int, str] = {}
for _name, _code in ecodes.KEY.items():
    if isinstance(_code, int) and not _name.startswith("KEY_"):
        _KEY_NAMES[_code] = _name.lower()
    elif isinstance(_code, int):
        _KEY_NAMES[_code] = _name.removeprefix("KEY_").lower()

# Pre-compute category mapping: keycode -> category name
_KEY_CATEGORY: dict[int, str] = {}
for _cat_name, _codes in _CATEGORIES.items():
    for _code in _codes:
        _KEY_CATEGORY[_code] = _cat_name

# Typing burst threshold: if gap between keypresses is less than this,
# we consider it part of the same typing burst (for speed calculations)
_TYPING_BURST_GAP = 2.0  # seconds
_TYPING_SPEED_WINDOW = 10.0  # seconds window for max burst speed


def _default_kbd_counts() -> dict:
    fields = {
        "presses": 0,
        "keys_held_ms": 0,
        "active_typing_ms": 0,
        "typing_speed_max": 0.0,
    }
    for cat in _CATEGORIES:
        fields[f"presses_{cat}"] = 0
    return fields


class KeyboardCounter:
    """Counts key presses and related metrics from all connected keyboard
    devices via evdev.  Runs a background thread that polls devices
    with non-blocking I/O via select().

    Tracks:
      - Total presses and per-category breakdown (modifiers, arrows, etc.)
      - Per-key press counts (for heatmap data)
      - Key hold duration (ms keys were held down)
      - Typing speed metrics (active typing time, max burst speed)
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None

        # Per-device accumulating data
        self._device_data: dict[str, dict] = defaultdict(_default_kbd_counts)
        self._devices: dict[str, InputDevice] = {}
        self._device_names: dict[str, str] = {}

        # Per-key heatmap: {device_path: {key_name: count}}
        self._per_key: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

        # Key hold tracking: {device_path: {scancode: press_timestamp}}
        self._held_keys: dict[str, dict[int, float]] = defaultdict(dict)

        # Typing speed tracking: list of (timestamp, count) tuples for 10s window
        self._typing_events: list[tuple[float, int]] = []

        # Snapshot for heartbeat consumption
        self._snapshot: dict[str, dict] = {}
        self._snapshot_per_key: dict[str, dict[str, int]] = {}
        self._has_new = threading.Event()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self):
        if self._running:
            return
        self._running = True
        self._scan_and_open()
        self._thread = threading.Thread(target=self._run, daemon=True, name="aw-kbd")
        self._thread.start()
        logger.info(
            "Keyboard counter started with %d device(s): %s",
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
        logger.info("Keyboard counter stopped")

    def next_event(self) -> dict:
        """Consume accumulated data and return per-device snapshot.

        Each device entry is a dict of aggregated fields.
        """
        with self._lock:
            snapshot = dict(self._snapshot)
            self._snapshot.clear()
            self._has_new.clear()
        return snapshot

    def next_event_per_key(self) -> dict[str, dict[str, int]]:
        """Consume per-key press counts (for heatmap data)."""
        with self._lock:
            pk = dict(self._snapshot_per_key)
            self._snapshot_per_key.clear()
        return pk

    def has_new_event(self) -> bool:
        return self._has_new.is_set()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _scan_and_open(self):
        discovered = discover_devices()
        current = set(self._devices.keys())

        for info in discovered:
            if not info.is_keyboard():
                continue
            if info.path in current:
                continue
            try:
                dev = InputDevice(info.path)
                self._devices[info.path] = dev
                self._device_names[info.path] = info.name
                logger.info("Opened keyboard: %s (%s)", info.name, info.path)
            except (OSError, PermissionError) as e:
                logger.warning("Cannot open keyboard %s (%s): %s", info.name, info.path, e)

        for path in list(self._devices.keys()):
            if path not in {d.path for d in discovered if d.is_keyboard()}:
                try:
                    self._devices[path].close()
                except OSError:
                    pass
                del self._devices[path]
                del self._device_names[path]
                logger.info("Closed disconnected keyboard: %s", path)

    def _ensure_snapshot(self, path: str):
        if path not in self._snapshot:
            self._snapshot[path] = _default_kbd_counts()

    def _read_events(self, dev: InputDevice):
        path = dev.path
        try:
            events = dev.read()
        except (BlockingIOError, OSError):
            return

        data = self._device_data[path]
        held = self._held_keys[path]
        now = _time.monotonic()

        with self._lock:
            for event in events:
                if event.type != ecodes.EV_KEY:
                    continue

                if event.value == 1:  # key press
                    data["presses"] += 1
                    self._ensure_snapshot(path)
                    self._snapshot[path]["presses"] += 1

                    # Per-category breakdown
                    cat = _KEY_CATEGORY.get(event.code)
                    if cat:
                        field = f"presses_{cat}"
                        data[field] += 1
                        self._snapshot[path][field] += 1

                    # Per-key heatmap
                    key_name = _KEY_NAMES.get(event.code, str(event.code))
                    self._per_key[path][key_name] += 1
                    if path not in self._snapshot_per_key:
                        self._snapshot_per_key[path] = {}
                    snap_pk = self._snapshot_per_key[path]
                    snap_pk[key_name] = snap_pk.get(key_name, 0) + 1

                    # Key hold tracking: record press time
                    held[event.code] = now

                    # Typing speed: record keypress event
                    self._typing_events.append((now, 1))

                    self._has_new.set()

                elif event.value == 0:  # key release
                    press_time = held.pop(event.code, None)
                    if press_time is not None:
                        duration_ms = int((now - press_time) * 1000)
                        data["keys_held_ms"] += duration_ms
                        self._ensure_snapshot(path)
                        self._snapshot[path]["keys_held_ms"] += duration_ms

            # Compute typing speed metrics from recent events
            self._update_typing_metrics(data, path, now)

    def _update_typing_metrics(self, data: dict, path: str, now: float):
        """Update typing speed and active time counters from the event queue."""
        # Prune old events
        cutoff = now - _TYPING_BURST_GAP
        while self._typing_events and self._typing_events[0][0] < cutoff:
            self._typing_events.pop(0)

        # Active typing time: count consecutive bursts
        if self._typing_events:
            burst_start = self._typing_events[0][0]
            active_ms = int((self._typing_events[-1][0] - burst_start) * 1000)
            if active_ms > data.get("active_typing_ms", 0):
                data["active_typing_ms"] = active_ms
                self._ensure_snapshot(path)
                self._snapshot[path]["active_typing_ms"] = active_ms

        # Max typing speed in a sliding 10s window
        window_start = now - _TYPING_SPEED_WINDOW
        window_events = [e for e in self._typing_events if e[0] >= window_start]
        if len(window_events) >= 2:
            window_duration = window_events[-1][0] - window_events[0][0]
            if window_duration > 0:
                kpm = len(window_events) / window_duration * 60
                if kpm > data.get("typing_speed_max", 0):
                    data["typing_speed_max"] = float(kpm)
                    self._ensure_snapshot(path)
                    self._snapshot[path]["typing_speed_max"] = float(kpm)

        # Clean up old events from the 10s window
        old_idx = 0
        for i, (ts, _) in enumerate(self._typing_events):
            if ts >= window_start:
                old_idx = i
                break
        if old_idx > 0:
            self._typing_events = self._typing_events[old_idx:]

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
