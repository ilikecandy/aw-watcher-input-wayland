"""Input device discovery and classification for evdev devices."""

import logging
from dataclasses import dataclass, field
from typing import Optional

from evdev import InputDevice, ecodes, list_devices

logger = logging.getLogger(__name__)


@dataclass
class DeviceInfo:
    path: str
    name: str
    vendor: int
    product: int
    capabilities: dict
    device_type: str  # "keyboard", "mouse", "keyboard+mouse", "other"

    def is_keyboard(self) -> bool:
        return self.device_type in ("keyboard", "keyboard+mouse")

    def is_mouse(self) -> bool:
        return self.device_type in ("mouse", "keyboard+mouse")


# Keycodes that strongly indicate a keyboard (alphanumeric typing)
_KEYBOARD_INDICATOR_KEYS = {
    ecodes.KEY_A,
    ecodes.KEY_Z,
    ecodes.KEY_ENTER,
    ecodes.KEY_SPACE,
}

# Keycodes that strongly indicate a pointing device (mouse/touchpad)
_MOUSE_INDICATOR_BTNS = {
    ecodes.BTN_LEFT,
    ecodes.BTN_MOUSE,
    ecodes.BTN_TOUCH,
}

# A generous minimum set of keyboard keys — catches compact/non-standard keyboards
_MIN_KEYBOARD_KEYS = {ecodes.KEY_ENTER, ecodes.KEY_SPACE}


def classify_device(dev: InputDevice) -> str:
    """Classify an evdev device as 'keyboard', 'mouse', 'keyboard+mouse', or 'other'."""
    caps = dev.capabilities(verbose=False)

    has_keys = ecodes.EV_KEY in caps
    has_rel = ecodes.EV_REL in caps
    has_abs = ecodes.EV_ABS in caps

    is_kbd = False
    is_mouse = False

    if has_keys:
        key_set = set(caps[ecodes.EV_KEY])

        # Keyboard: has alphanumeric indicators (generous match)
        if _MIN_KEYBOARD_KEYS.issubset(key_set):
            is_kbd = True

        # Mouse: has pointing buttons
        if bool(key_set & _MOUSE_INDICATOR_BTNS):
            is_mouse = True

        # Also treat devices with relative/absolute axes and button events as mouse
        if not is_mouse and not is_kbd and (has_rel or has_abs) and len(key_set) > 0:
            is_mouse = True

    # A device with ONLY relative axes and no keys is probably a mouse
    if has_rel and not has_abs and not has_keys:
        is_mouse = True

    if is_kbd and is_mouse:
        return "keyboard+mouse"
    elif is_kbd:
        return "keyboard"
    elif is_mouse:
        return "mouse"
    else:
        return "other"


def discover_devices() -> list[DeviceInfo]:
    """Discover and classify all input devices currently connected."""
    devices: list[DeviceInfo] = []

    for path in list_devices():
        try:
            dev = InputDevice(path)
        except (OSError, PermissionError):
            continue

        try:
            caps = dev.capabilities(verbose=False)
        except OSError:
            dev.close()
            continue

        dtype = classify_device(dev)

        info = DeviceInfo(
            path=path,
            name=dev.name,
            vendor=dev.info.vendor,
            product=dev.info.product,
            capabilities=caps,
            device_type=dtype,
        )
        dev.close()

        if dtype != "other":
            devices.append(info)

    return devices


def get_device_by_path(devices: list[DeviceInfo], path: str) -> Optional[DeviceInfo]:
    for d in devices:
        if d.path == path:
            return d
    return None
