# AirPods Waybar Module

A Waybar custom module that shows AirPods battery levels (left, right, case) with click-to-connect/disconnect and a right-click menu for noise cancellation control.

Uses Apple's AAP (Apple Accessory Protocol) over a BlueZ Profile1 L2CAP socket to read battery notifications and send ANC commands directly — no polling, no hacks.

| Disconnected | Connecting | Connected |
|:---:|:---:|:---:|
| ![disconnected](assets/disconnected.png) | ![connecting](assets/connecting.png) | ![connected](assets/battery_status.png) |

## Features

- **Auto-detects** paired AirPods — no MAC address required
- Real-time battery for left bud, right bud, and case
- Charging indicator (⚡) in tooltip
- Left-click to connect/disconnect with visual "connecting" feedback
- **Right-click menu** to switch ANC mode (Off / Noise Cancellation / Transparency / Adaptive)
- ANC current mode shown in tooltip when active
- Duplicate click prevention while connecting
- Auto-reconnects when AirPods come back in range

## Requirements

- Linux with BlueZ 5
- Python 3 with PyGObject (`gi` — GLib/Gio bindings)
- Waybar
- `bluetoothctl` and `rfkill` (for click-to-toggle)
- `rofi`, `wofi`, **or** `dmenu` (for the right-click ANC menu)

### Install dependencies

**Arch:**
```sh
sudo pacman -S python-gobject bluez bluez-utils rofi
```

**Debian/Ubuntu:**
```sh
sudo apt install python3-gi gir1.2-glib-2.0 bluez rofi
```

**Fedora:**
```sh
sudo dnf install python3-gobject bluez rofi
```

## Setup

### 1. Pair your AirPods

Pair via your desktop's Bluetooth settings or `bluetoothctl`. The script will auto-detect them.

If you want to pin a specific device (e.g. you have multiple AirPods), find its MAC:

```sh
bluetoothctl devices | grep -i airpods
```

### 2. Copy the script

```sh
cp airpods.py ~/.config/waybar/airpods.py
chmod +x ~/.config/waybar/airpods.py
```

### 3. Add the Waybar module

Add `"custom/airpods"` to your bar's module list in `~/.config/waybar/config.jsonc`:

```jsonc
"modules-right": ["custom/airpods", "bluetooth", "network", "pulseaudio", "battery"],
```

Then add the module config. The MAC is **optional** — omit it for auto-detection:

```jsonc
"custom/airpods": {
    "exec": "~/.config/waybar/airpods.py",
    "return-type": "json",
    "format": "{icon} {text}",
    "format-icons": {
        "connected":    "󱡒",
        "disconnected": "󱡑",
        "connecting":   "󱘖"
    },
    "on-click":       "pkill -USR1 -f 'airpods\\.py'",
    "on-click-right": "pkill -USR2 -f 'airpods\\.py'",
    "tooltip": true
}
```

If you want to pin a specific device, pass its MAC:

```jsonc
"exec": "~/.config/waybar/airpods.py AA:BB:CC:DD:EE:FF",
```

Or set an environment variable instead:

```sh
export AIRPODS_MAC="AA:BB:CC:DD:EE:FF"
```

### 4. Add styles

Add to `~/.config/waybar/style.css`:

```css
#custom-airpods {
    margin-right: 17px;
}

#custom-airpods.disconnected {
    opacity: 0.4;
}

#custom-airpods.connecting {
    opacity: 0.6;
}

#custom-airpods.warning {
    color: #f9e2af;
}

#custom-airpods.critical {
    color: #f38ba8;
}
```

### 5. Restart Waybar

```sh
killall waybar && waybar &
```

## Usage

| Action | Result |
|---|---|
| **Left-click** | Connect or disconnect AirPods |
| **Right-click** | Open ANC menu (Off / Noise Cancellation / Transparency / Adaptive) |

The ANC menu requires `rofi`, `wofi`, or `dmenu` to be installed. The script picks whichever is available.

## How it works

1. The script scans `bluetoothctl devices` for any paired device with "AirPods" in the name
2. It registers a BlueZ Profile1 for the AAP UUID (`74ec2172-0bad-4d01-8f77-997b2be0722a`)
3. When AirPods connect, BlueZ hands over an L2CAP file descriptor via `NewConnection`
4. The script sends a handshake + notification request over the socket
5. AirPods respond with battery packets — left/right/case levels and charging status
6. These are parsed and output as JSON to stdout for Waybar
7. D-Bus `PropertiesChanged` signals detect connect/disconnect events
8. `SIGUSR1` (left-click) toggles the connection
9. `SIGUSR2` (right-click) opens a menu; the selected ANC mode is sent as an AAP command over the live socket

## Noise cancellation support

ANC mode switching uses the AAP protocol directly over the Bluetooth socket. Supported modes:

| Mode | Description |
|---|---|
| Off | Passthrough, no processing |
| Noise Cancellation | Active noise cancellation |
| Transparency | Transparency / Aware mode |
| Adaptive | Adaptive audio (AirPods Pro 2 / AirPods 4 ANC only) |

If your AirPods don't support a mode, the command will silently be ignored by the device.

## Battery states

| Class | Meaning |
|---|---|
| `disconnected` | AirPods not connected |
| `connecting` | Connection in progress |
| `good` | Battery > 40% |
| `warning` | Battery 21–40% |
| `critical` | Battery ≤ 20% |

## Credits

AAP protocol based on [Bluetooth-Battery-Meter](https://github.com/maniacx/Bluetooth-Battery-Meter) by maniacx.

## Disclaimer

Tested with AirPods 2nd Gen. ANC commands follow the observed AAP packet format — results may vary across models. ANC mode switching is best-effort; if your model uses a different opcode layout it may not respond.

Full transparency: This project was built with AI assistance.
