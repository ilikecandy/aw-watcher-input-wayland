# aw-watcher-input-wayland

Keyboard and mouse activity counter for [ActivityWatch](https://activitywatch.net/) that works
natively on **Wayland** (and X11) by reading input events directly from the kernel via `evdev`.

No X11 dependency. No `pynput`. No display server protocol. Works on any Linux desktop.

## Quick Start

```bash
# Install
pip install aw-watcher-input-wayland

# One-time: add yourself to the input group (required to read /dev/input/*)
sudo usermod -aG input $USER
# Log out and back in for the group change to take effect.

# Run
aw-watcher-input-wayland
```

The watcher connects to the ActivityWatch server at `localhost:5600` (default) and
starts sending heartbeat events with aggregated keyboard and mouse activity.

### Usage

```
aw-watcher-input-wayland [OPTIONS]

Options:
  --host TEXT        ActivityWatch server host (default: localhost)
  --port INTEGER     ActivityWatch server port (default: 5600)
  --poll-time FLOAT  Heartbeat interval in seconds (default: 5.0)
  --testing          Use testing server at port 5666
  --monitor          Run a live terminal dashboard (no data sent to server)
  --verbose, -v      Enable debug logging
```

### Live monitor

Run `aw-watcher-input-wayland --monitor` for a real-time terminal dashboard
showing per-device keyboard, mouse, and touchpad activity.  No data is sent
to ActivityWatch in this mode, it's a debugging and testing tool.

### Autostart with aw-qt

Add to `~/.config/activitywatch/aw-qt/aw-qt.toml`:

```toml
[aw-qt]
autostart_modules = ["aw-server", "aw-awatcher", "aw-watcher-input-wayland", "aw-watcher-utilization", "aw-watcher-netstatus", "aw-watcher-media-player", "aw-watcher-lid"]
```

### Autostart with Hyprland

Add to `~/.config/hypr/hyprland.conf`:

```
exec-once = aw-watcher-input-wayland
```

## How It Works

Unlike the official `aw-watcher-input` (which uses `pynput` and requires an X server),
this watcher reads directly from Linux's evdev subsystem at `/dev/input/event*`.
This bypasses the display server entirely, making it compatible with:

- Wayland compositors (Hyprland, Sway, KDE Plasma Wayland, GNOME Wayland)
- X11 sessions
- Even headless/console sessions

### What gets tracked

Every heartbeat (default: every 5 seconds) reports the following fields.

**Keyboard metrics:**

| Field | Type | Description |
|-------|------|-------------|
| `presses` | int | Total key presses across all keyboards |
| `presses_backspace` | int | Backspace key presses |
| `presses_delete` | int | Delete key presses |
| `presses_enter` | int | Enter/return key presses |
| `presses_space` | int | Space bar presses |
| `presses_tab` | int | Tab key presses |
| `presses_escape` | int | Escape key presses |
| `presses_arrow` | int | Arrow key presses (up/down/left/right combined) |
| `presses_nav` | int | Navigation key presses (home/end/pgup/pgdn/insert) |
| `presses_function` | int | Function key presses (F1 through F12) |
| `presses_numpad` | int | Numpad key presses (digits, operators, enter) |
| `presses_shift` | int | Shift key presses (left and right) |
| `presses_ctrl` | int | Control key presses (left and right) |
| `presses_alt` | int | Alt key presses (left and right) |
| `presses_meta` | int | Meta/Super/Windows key presses |
| `keys_held_ms` | int | Total time keys were held down, in milliseconds |
| `active_typing_ms` | int | Time spent actively typing (gaps <2s between keypresses) |
| `typing_speed_max` | float | Peak keystrokes per minute during any 10-second burst |

**Mouse metrics:**

| Field | Type | Description |
|-------|------|-------------|
| `clicks` | int | Total mouse button clicks |
| `clicks_left` | int | Left button clicks |
| `clicks_right` | int | Right button clicks |
| `clicks_middle` | int | Middle button/wheel clicks |
| `clicks_side` | int | Side button clicks (typically "back") |
| `clicks_extra` | int | Extra button clicks |
| `clicks_forward` | int | Forward button clicks |
| `clicks_back` | int | Back button clicks |
| `clicks_task` | int | Task button clicks |
| `clicks_gesture` | int | Gesture button clicks (thumb button, via HID++) |
| `clicks_smartshift` | int | SmartShift/mode shift button clicks (via HID++) |
| `clicks_other` | int | Any other unrecognized button clicks |
| `clicks_double` | int | Double-click count (left button, <500ms gap) |
| `deltaX` | int | Horizontal mouse movement distance (pixels) |
| `deltaY` | int | Vertical mouse movement distance (pixels) |
| `scroll_up` | int | Scroll wheel ticks upward |
| `scroll_down` | int | Scroll wheel ticks downward |
| `scroll_left` | int | Horizontal scroll ticks left |
| `scroll_right` | int | Horizontal scroll ticks right |
| `scrollX` | int | Total horizontal scroll (sum of left + right) |
| `scrollY` | int | Total vertical scroll (sum of up + down) |
| `mouse_speed_max` | float | Peak cursor speed in pixels per second |
| `buttons_held_ms` | int | Total time mouse buttons were held down, in milliseconds |

**Touchpad metrics:**

| Field | Type | Description |
|-------|------|-------------|
| `touches` | int | Touch-down events (finger contact with pad) |
| `one_finger` | int | Single-finger interactions |
| `two_finger` | int | Two-finger interactions (scrolling, pinch, right-click) |
| `three_finger` | int | Three-finger interactions (swipe gestures) |
| `four_finger` | int | Four-finger interactions |
| `five_finger` | int | Five-finger interactions |

Touchpad finger counts use edge detection: only 0,1 transitions are counted,
not the sustained finger-down state.  Touchpad gestures are tracked as raw
activity rather than being mapped to button clicks (that is the compositor's
job and doing it at evdev level would double-count).

### HID++ support (Logitech mice)

When Logitech software (LogiTune, Solaar, logiops) diverts mouse buttons
through HID++, the physical button presses no longer appear on the evdev
mouse device.  This watcher opens the `/dev/hidraw` channel alongside these
tools and reads HID++ diverted button notifications directly from the
hardware, mapping each Control ID (CID) to the correct button field.

Currently supported CIDs (MX Master 3S):

| CID | Button | Field |
|-----|--------|-------|
| `0x0053` | Back | `clicks_side` |
| `0x0056` | Forward | `clicks_forward` |
| `0x00C3` | Gesture (thumb) | `clicks_gesture` |
| `0x00C4` | Mode shift | `clicks_smartshift` |

Additional CIDs from other Logitech HID++ 2.0 mice are counted as
`clicks_other` and can be mapped by editing `hidpp.py`.  Standard mouse
buttons (left, right, middle) still arrive through evdev and are tracked
normally, even when diverted.

The watcher automatically discovers and tracks **all** connected input devices:
internal laptop keyboards, external USB/Bluetooth keyboards, mice, touchpads,
and pointing sticks. Devices are hot-plug aware; plugging in a new keyboard
or mouse is detected within seconds.

### Data format

Events use the same `os.hid.input` bucket type as the official `aw-watcher-input`,
so existing visualizations work without changes.

```json
{
  "timestamp": "2026-07-24T01:41:00Z",
  "duration": 5.0,
  "data": {
    "presses": 87,
    "presses_backspace": 3,
    "presses_shift": 4,
    "presses_ctrl": 2,
    "keys_held_ms": 4500,
    "active_typing_ms": 3800,
    "typing_speed_max": 340.0,
    "clicks": 48,
    "clicks_left": 35,
    "clicks_right": 8,
    "clicks_middle": 3,
    "clicks_side": 2,
    "clicks_forward": 1,
    "clicks_gesture": 1,
    "clicks_smartshift": 1,
    "clicks_double": 2,
    "deltaX": 3630,
    "deltaY": 2437,
    "scroll_up": 12,
    "scroll_down": 4,
    "scrollY": 16,
    "mouse_speed_max": 4820.0,
    "buttons_held_ms": 1200,
    "touches": 14,
    "one_finger": 8,
    "two_finger": 4,
    "three_finger": 2
  }
}
```

## Requirements

- Python 3.10+
- Linux kernel with evdev support (all modern kernels)
- `input` group membership (to read `/dev/input/event*`)
- ActivityWatch server running (`aw-server` or `aw-server-rust`)

## Comparison

| Feature | aw-watcher-input (official) | aw-watcher-input-wayland |
|---------|:---:|:---:|
| Works on X11 | yes | yes |
| Works on Wayland | no | **yes** |
| Display server required | yes (X11) | **no** |
| Multiple keyboards tracked | no | **yes** |
| Hot-plug support | no | **yes** |
| Per-button click breakdown | no | **yes** (10+ button types) |
| HID++ diverted button support | no | **yes** (Logitech mice) |
| Double-click tracking | no | **yes** |
| Directional scroll (up/down/left/right) | no | **yes** |
| Mouse speed (px/s) | no | **yes** |
| Button hold duration | no | **yes** |
| Touchpad finger tracking | no | **yes** (1-5 fingers) |
| Key category breakdown | no | **yes** (modifiers, arrows, numpad, etc.) |
| Backspace/delete tracking | no | **yes** |
| Typing speed (keys/min) | no | **yes** |
| Key hold duration | no | **yes** |
| Per-key heatmap data | no | **yes** (internal) |
| Per-device breakdown | no | **yes** (internal) |
| Live terminal monitor | no | **yes** (`--monitor`) |
| Laptop keyboard detection | partial | **yes** |
| External keyboard detection | partial | **yes** |

## Troubleshooting

### Permission denied on /dev/input/event*

Make sure your user is in the `input` group. Run `groups` to verify, then log out and back in.

### No keypresses detected

Some compositors (particularly GNOME Wayland) use `EVIOCGRAB` to take exclusive
access to keyboard devices. In this case, evdev cannot see keystrokes from those
specific devices. External Bluetooth/USB keyboards are typically NOT grabbed and
work fine.

If you need the internal keyboard to work and it's being grabbed, try:
- Checking if your compositor has a setting to relax input device access
- Using a different compositor (Sway, Hyprland don't grab keyboard devices)

### Heartbeats not appearing

Check that the ActivityWatch server is running at the expected host/port. Use `-v`
to see detailed logs.

## License

MPL-2.0, same as ActivityWatch.
