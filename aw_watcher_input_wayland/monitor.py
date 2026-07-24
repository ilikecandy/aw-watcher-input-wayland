"""Live terminal monitor for keyboard, mouse, and touchpad events.

Uses Rich to display a real-time dashboard of all input devices
and their event counts.  Run with: aw-watcher-input-wayland --monitor
"""

import logging
import threading
import time as _time
from collections import OrderedDict

from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .keyboard import KeyboardCounter
from .mouse import MouseCounter
from .hidpp import HidppButtonListener

logger = logging.getLogger(__name__)


def run_monitor():
    """Start the live terminal monitor dashboard."""
    console = Console()
    keyboard = KeyboardCounter()
    mouse = MouseCounter()
    hidpp = HidppButtonListener()

    keyboard.start()
    mouse.start()
    hidpp.start()

    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="body"),
        Layout(name="footer", size=3),
    )
    layout["body"].split_row(
        Layout(name="keyboards", ratio=2),
        Layout(name="mice", ratio=2),
        Layout(name="touchpad", ratio=1),
    )

    def _build_header() -> Panel:
        return Panel(
            Text("aw-watcher-input-wayland — Live Monitor", style="bold white on blue"),
        )

    def _build_keyboards(kbd_data: dict, per_key: dict) -> Panel:
        table = Table(show_header=True, header_style="bold cyan", box=None)
        table.add_column("Device", style="dim", width=25)
        table.add_column("Keys", justify="right", style="green")
        table.add_column("Mods", justify="right", style="yellow")
        table.add_column("Spd", justify="right", style="magenta")

        for path, data in sorted(kbd_data.items()):
            if not any(data.values()):
                continue
            name = _short_name(path)
            keys = data.get("presses", 0)
            mods = data.get("presses_shift", 0) + data.get("presses_ctrl", 0) + data.get("presses_alt", 0) + data.get("presses_meta", 0)
            speed = data.get("typing_speed_max", 0)
            speed_str = f"{speed:.0f}/m" if speed else ""
            table.add_row(name, str(keys), str(mods), speed_str)

        if not table.rows:
            table.add_row("(idle)", "", "", "")

        pk = per_key.get("_merged", {})
        if pk:
            top = sorted(pk.items(), key=lambda x: -x[1])[:12]
            heat = "  ".join(f"[bold]{k}[/]:{v}" for k, v in top)
            return Panel(table, title="Keyboards", subtitle=heat)
        return Panel(table, title="Keyboards")

    def _build_mice(mouse_data: dict, hidpp_data: dict) -> Panel:
        table = Table(show_header=True, header_style="bold cyan", box=None)
        table.add_column("Device", style="dim", width=25)
        table.add_column("Clicks", justify="right", style="green")
        table.add_column("Buttons", style="yellow")
        table.add_column("Move", justify="right", style="blue")
        table.add_column("Speed", justify="right", style="magenta")

        for path, data in sorted(mouse_data.items()):
            clicks = data.get("clicks", 0) + sum(hidpp_data.get(path, {}).values())
            if not clicks and not data.get("deltaX") and not data.get("deltaY"):
                continue
            name = _short_name(path)
            btns = _btn_summary(data)
            move = f"{data.get('deltaX',0)},{data.get('deltaY',0)}"
            speed = data.get("mouse_speed_max", 0)
            speed_str = f"{speed:.0f}/s" if speed else ""
            table.add_row(name, str(clicks), btns, move, speed_str)

        for path, counts in hidpp_data.items():
            if path not in mouse_data:
                name = path.split("/")[-1]
                c = sum(counts.values())
                btns = ",".join(f"{k}:{v}" for k, v in counts.items())
                table.add_row(f"[HID++] {name}", str(c), btns, "", "")

        if not table.rows:
            table.add_row("(idle)", "", "", "", "")
        return Panel(table, title="Mice & HID++")

    def _build_touchpad(data: dict) -> Panel:
        table = Table(show_header=True, header_style="bold cyan", box=None)
        table.add_column("Metric", style="dim")
        table.add_column("Count", justify="right", style="green")

        metrics = [
            ("Touches", "touches"),
            ("1-finger", "one_finger"),
            ("2-finger", "two_finger"),
            ("3-finger", "three_finger"),
            ("4-finger", "four_finger"),
            ("5-finger", "five_finger"),
        ]
        for label, field in metrics:
            v = data.get(field, 0)
            if v:
                table.add_row(label, str(v))

        if not table.rows:
            table.add_row("(idle)", "")

        clicks = data.get("clicks", 0)
        right = data.get("clicks_right", 0)
        info = f"clicks={clicks} right={right}" if clicks else ""
        return Panel(table, title="Touchpad", subtitle=info)

    def _build_footer(elapsed: float) -> Panel:
        return Panel(
            Text(f"Running {elapsed:.0f}s | Ctrl+C to quit", style="dim"),
        )

    start_time = _time.monotonic()

    try:
        with Live(layout, console=console, refresh_per_second=4, screen=True) as live:
            while True:
                _time.sleep(0.25)

                kbd_data = keyboard.next_event()
                mouse_data = mouse.next_event()
                hidpp_data = hidpp.next_event()
                per_key = keyboard.next_event_per_key()

                # Merge per-key data across devices
                merged_keys: dict[str, int] = {}
                for pk in per_key.values():
                    for k, v in pk.items():
                        merged_keys[k] = merged_keys.get(k, 0) + v

                # Merge touchpad data
                touchpad_data: dict[str, int] = {}
                for path, data in mouse_data.items():
                    for field in ("touches", "one_finger", "two_finger", "three_finger", "four_finger", "five_finger", "clicks", "clicks_right"):
                        v = data.get(field, 0)
                        if v:
                            touchpad_data[field] = touchpad_data.get(field, 0) + v

                elapsed = _time.monotonic() - start_time

                layout["header"].update(_build_header())
                layout["keyboards"].update(_build_keyboards(kbd_data, {"_merged": merged_keys}))
                layout["mice"].update(_build_mice(mouse_data, hidpp_data))
                layout["touchpad"].update(_build_touchpad(touchpad_data))
                layout["footer"].update(_build_footer(elapsed))
                live.refresh()

    except KeyboardInterrupt:
        pass
    finally:
        keyboard.stop()
        mouse.stop()
        hidpp.stop()
        console.print("\n[dim]Monitor stopped.[/]")


def _short_name(path: str) -> str:
    """Extract a short device name from its evdev path."""
    import os
    try:
        from evdev import InputDevice
        dev = InputDevice(path)
        name = dev.name
        dev.close()
        # Truncate long names
        if len(name) > 25:
            name = name[:22] + "..."
        return name
    except Exception:
        return os.path.basename(path)


def _btn_summary(data: dict) -> str:
    """Build a compact button summary string."""
    parts = []
    for btn in ("left", "right", "middle", "side", "extra", "forward", "back", "gesture", "smartshift"):
        v = data.get(f"clicks_{btn}", 0)
        if v:
            parts.append(f"{btn[0].upper()}:{v}")
    if data.get("clicks_double"):
        parts.append(f"Dbl:{data['clicks_double']}")
    if data.get("clicks_other"):
        parts.append(f"Oth:{data['clicks_other']}")
    return " ".join(parts) if parts else ""
