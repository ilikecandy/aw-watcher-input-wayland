"""HID++ diverted button listener for Logitech HID++ 2.0 devices.

When tools like LogiTune divert mouse buttons via the HID++
REPROG_CONTROLS_V4 feature, the physical button events no longer
appear on the evdev device.  Instead they arrive as HID++
notifications on the hidraw channel.

This module reads those notifications and emits them as mouse
button events, mapping each Control ID (CID) to a button name.
"""

import logging
import os
import select
import struct
import threading
from collections import defaultdict
from typing import Optional

logger = logging.getLogger(__name__)

# Known Control ID -> button field name mappings.
# Sourced from LogiTune device descriptors (MxMaster3sDescriptor, etc.).
# CID 0x0051-0x0057 are the standard REPROG_CONTROLS_V4 CIDs for the
# MX Master 3S.  Other mice may use different CIDs; unrecognized CIDs
# fall through to "other".

_CID_BUTTON_MAP: dict[int, str] = {
    0x0050: "left",
    0x0051: "right",
    0x0052: "middle",
    0x0053: "side",
    0x0054: "extra",
    0x0055: "task",
    0x0056: "forward",
    0x0057: "back",
    0x00C3: "gesture",
    0x00C4: "smartshift",
}


def _find_hidpp_devices() -> list[str]:
    """Return paths to hidraw devices that speak HID++ 2.0."""
    paths: list[str] = []
    for name in os.listdir("/dev"):
        if not name.startswith("hidraw"):
            continue
        path = f"/dev/{name}"
        try:
            with open(f"/sys/class/hidraw/{name}/device/uevent") as f:
                uevent = f.read()
        except OSError:
            continue
        if "DRIVER=logitech-hidpp-device" in uevent:
            paths.append(path)
    return paths


class HidppButtonListener:
    """Listens for diverted button events on Logitech HID++ devices.

    Runs a daemon thread that reads from hidraw and counts button
    presses.  Call :meth:`next_event` on each heartbeat to consume
    accumulated counts.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None

        # {hidraw_path: {button_field: count}}
        self._counts: dict[str, dict[str, int]] = defaultdict(
            lambda: defaultdict(int)
        )

        self._has_new = threading.Event()

    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="aw-hidpp"
        )
        self._thread.start()

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=3)
        logger.info("HID++ listener stopped")

    def next_event(self) -> dict[str, dict[str, int]]:
        """Consume and return accumulated per-device button counts."""
        with self._lock:
            result = dict(self._counts)
            self._counts.clear()
            self._has_new.clear()
        return result

    def has_new_event(self) -> bool:
        return self._has_new.is_set()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _run(self):
        import time as _time

        rescan_interval = 10.0
        last_rescan = 0.0
        open_fds: dict[int, str] = {}  # fd -> path

        while self._running:
            now = _time.monotonic()
            if now - last_rescan > rescan_interval:
                paths = _find_hidpp_devices()
                # Open new devices
                for p in paths:
                    if any(p == op for op in open_fds.values()):
                        continue
                    try:
                        fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
                        open_fds[fd] = p
                        logger.info("Opened HID++ device: %s", p)
                    except OSError:
                        pass
                # Close stale fds
                stale = [fd for fd, p in open_fds.items() if p not in paths]
                for fd in stale:
                    os.close(fd)
                    del open_fds[fd]
                last_rescan = now

            if not open_fds:
                _time.sleep(0.5)
                continue

            fds = list(open_fds.keys())
            try:
                readable, _, _ = select.select(fds, [], [], 0.25)
            except (OSError, ValueError):
                continue

            for fd in readable:
                try:
                    data = os.read(fd, 32)
                except OSError:
                    os.close(fd)
                    del open_fds[fd]
                    continue

                button = self._parse_notification(data)
                if button:
                    path = open_fds[fd]
                    with self._lock:
                        self._counts[path][button] += 1
                        self._has_new.set()

            _time.sleep(0.001)

    @staticmethod
    def _parse_notification(data: bytes) -> Optional[str]:
        """Parse a HID++ notification for a diverted button event.

        Returns the button field name (e.g. "side", "forward") or None.
        """
        if len(data) < 7:
            return None

        # HID++ 2.0 long notification:
        #   byte 0: report ID (0x11)
        #   byte 1: device index (0xFF for directly connected)
        #   byte 2: feature index (0x09 = REPROG_CONTROLS_V4)
        #   byte 3: function (0x00 = DivertedButtonEvent) + sw_id
        if data[0] != 0x11:
            return None
        if data[2] != 0x09:
            return None
        if (data[3] & 0x0F) != 0x00:
            return None

        # Payload starts at byte 4.
        # Up to 4 uint16 CIDs can be present; 0x0000 means no button.
        # HID++ uses big-endian encoding for CIDs.
        cid = struct.unpack_from(">H", data, 4)[0]
        if cid == 0:
            return None

        return _CID_BUTTON_MAP.get(cid, "other")
