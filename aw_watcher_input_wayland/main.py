"""Wayland-native keyboard and mouse activity counter for ActivityWatch.

Uses evdev to read input events directly from the kernel, bypassing
the X11/Wayland display server entirely.  Works on both X11 and Wayland
without any display server dependency.

Tracks:
  Keyboard: total presses, per-category breakdown (backspace, modifiers,
    arrows, function keys, numpad, etc.), per-key heatmap data,
    key hold duration, typing speed metrics.
  Mouse: per-button clicks (left, right, middle, side, extra, etc.),
    double-clicks, directional scroll, movement distance, peak speed,
    button hold duration.

Usage:
    aw-watcher-input-wayland [--host HOST] [--port PORT] [--poll-time SECONDS]

Requirements:
    - Python 3.10+
    - evdev package (pip install evdev)
    - Read access to /dev/input/event* (add user to 'input' group)
"""

import logging
import signal
import socket
import sys
import threading
from datetime import datetime, timezone
from time import sleep

import click

from .client import AWClient
from .hidpp import HidppButtonListener
from .keyboard import KeyboardCounter
from .mouse import MouseCounter

logger = logging.getLogger(__name__)

# All fields to sum across devices in the merged heartbeat.
# Each tuple is (field_name, source_dict, default_value).
_KBD_FIELDS = [
    "presses",
    "presses_backspace", "presses_delete", "presses_enter",
    "presses_space", "presses_tab", "presses_escape",
    "presses_arrow", "presses_nav", "presses_function", "presses_numpad",
    "presses_shift", "presses_ctrl", "presses_alt", "presses_meta",
    "keys_held_ms", "active_typing_ms", "typing_speed_max",
]

_MOUSE_FIELDS = [
    "clicks",
    "clicks_left", "clicks_right", "clicks_middle",
    "clicks_side", "clicks_extra", "clicks_forward", "clicks_back",
    "clicks_task", "clicks_gesture", "clicks_smartshift", "clicks_other", "clicks_double",
    "touches", "one_finger", "two_finger", "three_finger", "four_finger", "five_finger",
    "scroll_up", "scroll_down", "scroll_left", "scroll_right",
    "scrollY", "scrollX",
    "deltaX", "deltaY",
    "mouse_speed_max", "buttons_held_ms",
]


def _sum_field(data: dict, field: str) -> int | float:
    """Sum a field across all device snapshots."""
    total = 0
    for d in data.values():
        val = d.get(field, 0)
        if val:
            total += val
    return total


@click.command()
@click.option("--host", default="localhost", help="ActivityWatch server host")
@click.option("--port", default=5600, type=int, help="ActivityWatch server port")
@click.option("--poll-time", default=5.0, type=float, help="Heartbeat interval in seconds")
@click.option("--testing", is_flag=True, help="Use testing server at port 5666")
@click.option("--monitor", is_flag=True, help="Run live terminal dashboard instead of sending to ActivityWatch")
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging")
def main(host: str, port: int, poll_time: float, testing: bool, monitor: bool, verbose: bool):
    """Track keyboard and mouse activity for ActivityWatch."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("urllib3").setLevel(logging.WARNING)

    if testing:
        port = 5666
        logger.info("Using testing server port %d", port)

    if monitor:
        from .monitor import run_monitor
        run_monitor()
        return

    hostname = socket.gethostname()
    client = AWClient("aw-watcher-input-wayland", host=host, port=port)

    if not client.wait_for_start():
        logger.error("ActivityWatch server not available. Exiting.")
        sys.exit(1)

    bucket_id = f"aw-watcher-input_{hostname}"
    client.create_bucket(bucket_id, "os.hid.input")

    keyboard = KeyboardCounter()
    mouse = MouseCounter()
    hidpp = HidppButtonListener()
    keyboard.start()
    mouse.start()
    hidpp.start()

    shutdown = threading.Event()

    def _on_signal(signum, frame):
        logger.info("Received signal %s, shutting down...", signum)
        shutdown.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    logger.info("Watcher running (poll_time=%.1fs)", poll_time)

    now = datetime.now(tz=timezone.utc)
    try:
        while not shutdown.is_set():
            last_run = now
            time_to_sleep = poll_time - (datetime.now().timestamp() % poll_time)
            time_to_sleep = max(min(time_to_sleep, poll_time), 0)
            sleep(time_to_sleep)

            now = datetime.now(tz=timezone.utc)
            duration = (now - last_run).total_seconds()

            kbd_data = keyboard.next_event()
            mouse_data = mouse.next_event()
            hidpp_data = hidpp.next_event()
            per_key_data = keyboard.next_event_per_key()

            merged: dict[str, int | float] = {}
            for field in _KBD_FIELDS:
                merged[field] = _sum_field(kbd_data, field)
            for field in _MOUSE_FIELDS:
                merged[field] = _sum_field(mouse_data, field)

            # Merge HID++ diverted button counts
            for path, counts in hidpp_data.items():
                for btn, cnt in counts.items():
                    field = f"clicks_{btn}"
                    merged[field] = merged.get(field, 0) + cnt
                    merged["clicks"] = merged.get("clicks", 0) + cnt

            # Merge per-key press counts across all keyboard devices
            for pk in per_key_data.values():
                for key_name, cnt in pk.items():
                    merged[f"key_{key_name}"] = merged.get(f"key_{key_name}", 0) + cnt

            pulsetime = 0.0
            nonzero_fields = {k: v for k, v in merged.items() if v and v != 0}
            if not nonzero_fields:
                pulsetime = poll_time + 0.1
                logger.debug("No new input")
            else:
                parts = [f"keys={merged['presses']}"]
                if merged.get("presses_backspace"):
                    parts.append(f"bs={merged['presses_backspace']}")
                if merged.get("presses_shift") or merged.get("presses_ctrl"):
                    mods = []
                    for m in ("shift", "ctrl", "alt", "meta"):
                        v = merged.get(f"presses_{m}", 0)
                        if v:
                            mods.append(f"{m}={v}")
                    parts.append(f"mods({','.join(mods)})")
                parts.append(f"clicks={merged['clicks']}")
                btns = []
                _all_buttons = ("left", "right", "middle", "side", "extra", "forward", "back", "task", "gesture", "smartshift")
                for b in _all_buttons:
                    v = merged.get(f"clicks_{b}", 0)
                    if v:
                        btns.append(f"{b}={v}")
                if btns:
                    parts.append(f"btns({','.join(btns)})")
                if merged.get("clicks_double"):
                    parts.append(f"dbl={merged['clicks_double']}")
                if merged.get("clicks_other"):
                    parts.append(f"other={merged['clicks_other']}")
                parts.append(f"dx={merged['deltaX']}")
                parts.append(f"dy={merged['deltaY']}")
                if merged.get("scroll_up") or merged.get("scroll_down"):
                    parts.append(f"scroll(u={merged['scroll_up']},d={merged['scroll_down']})")
                if merged.get("mouse_speed_max"):
                    parts.append(f"speed={merged['mouse_speed_max']:.0f}px/s")
                touch_parts = []
                for t in ("touches", "two_finger", "three_finger", "four_finger"):
                    v = merged.get(t, 0)
                    if v:
                        touch_parts.append(f"{t}={v}")
                if touch_parts:
                    parts.append(f"touch({','.join(touch_parts)})")
                logger.info("Input: %s", " ".join(str(p) for p in parts))

            client.heartbeat(
                bucket_id,
                merged,
                timestamp=last_run,
                duration=duration,
                pulsetime=pulsetime,
            )

    finally:
        keyboard.stop()
        mouse.stop()
        hidpp.stop()
        logger.info("Watcher stopped.")


if __name__ == "__main__":
    main()
