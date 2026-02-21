#!/usr/bin/env python3
"""
AirPods battery monitor for Waybar using Apple's AAP protocol.
Registers a BlueZ Profile1 to receive the L2CAP socket, then reads
battery notifications and outputs JSON for Waybar's custom module.

Features:
  - Auto-detects paired AirPods (no MAC needed)
  - Click to connect/disconnect
  - Right-click menu for noise cancellation mode (ANC/Transparency/Off)
  - Real-time battery for left, right, and case
  - Charging indicators

Based on protocol from:
https://github.com/maniacx/Bluetooth-Battery-Meter
"""

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

import gi
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

# ─── AAP constants ───────────────────────────────────────────────────────────

AIRPODS_UUID  = "74ec2172-0bad-4d01-8f77-997b2be0722a"
PROFILE_PATH  = "/com/airpods/waybar/profile"

HANDSHAKE = bytes([
    0x00, 0x00, 0x04, 0x00, 0x01, 0x00, 0x02, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
])
REQUEST_NOTIFICATIONS = bytes([
    0x04, 0x00, 0x04, 0x00, 0x0f, 0x00, 0xff, 0xff, 0xff, 0xff,
])
BATTERY_PREFIX = bytes([0x04, 0x00, 0x04, 0x00, 0x04, 0x00])

BATT_SINGLE = 0x01
BATT_RIGHT  = 0x02
BATT_LEFT   = 0x04
BATT_CASE   = 0x08

# Noise cancellation mode command (AAP)
# mode: 1=Off, 2=Noise Cancellation, 3=Transparency, 4=Adaptive (if supported)
def anc_command(mode: int) -> bytes:
    return bytes([
        0x04, 0x00, 0x04, 0x00, 0x09, 0x00,
        0x0d, 0x00,          # ANC control opcode
        mode & 0xFF,          # mode byte
        0x00,
    ])

ANC_MODE_OFF           = 1
ANC_MODE_NOISE_CANCEL  = 2
ANC_MODE_TRANSPARENCY  = 3
ANC_MODE_ADAPTIVE      = 4  # AirPods Pro 2 / AirPods 4 ANC

ANC_LABELS = {
    ANC_MODE_OFF:          "Off",
    ANC_MODE_NOISE_CANCEL: "Noise Cancellation",
    ANC_MODE_TRANSPARENCY: "Transparency",
    ANC_MODE_ADAPTIVE:     "Adaptive",
}

CONNECT_TIMEOUT = 15  # seconds

PROFILE_XML = """
<node>
  <interface name="org.bluez.Profile1">
    <method name="Release"/>
    <method name="NewConnection">
      <arg type="o" name="device"        direction="in"/>
      <arg type="h" name="fd"            direction="in"/>
      <arg type="a{sv}" name="fd_properties" direction="in"/>
    </method>
    <method name="RequestDisconnection">
      <arg type="o" name="device" direction="in"/>
    </method>
  </interface>
</node>
"""

# ─── Global state ─────────────────────────────────────────────────────────────

mac         = None
device_name = "AirPods"
device_path = None

state = {
    "left": None, "right": None, "case": None,
    "left_charging": False, "right_charging": False, "case_charging": False,
    "connected": False,
    "connecting": False,
    "anc_mode": None,          # current ANC mode (int or None)
    "anc_supported": False,    # set True once we successfully send an ANC cmd
}

_bus             = None
_connecting_timer = None
_sock_ref        = None   # weak ref to the live socket for ANC commands
_sock_lock       = threading.Lock()

# ─── Auto-detection ───────────────────────────────────────────────────────────

AIRPODS_KEYWORDS = [
    "airpods", "airpod", "air pods",
]

def find_airpods():
    """
    Scan bluetoothctl paired devices for anything that looks like AirPods.
    Returns list of (mac, name) tuples.
    """
    try:
        result = subprocess.run(
            ["bluetoothctl", "devices"],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as e:
        sys.stderr.write(f"airpods: bluetoothctl error: {e}\n")
        return []

    found = []
    for line in result.stdout.splitlines():
        # lines look like: "Device AA:BB:CC:DD:EE:FF My AirPods"
        parts = line.strip().split(" ", 2)
        if len(parts) < 3 or parts[0] != "Device":
            continue
        m, name = parts[1], parts[2]
        if any(kw in name.lower() for kw in AIRPODS_KEYWORDS):
            found.append((m, name))
    return found


def pick_airpods(prefer_mac=None):
    """Return (mac, name) to use, or (None, None) if nothing found."""
    candidates = find_airpods()
    if not candidates:
        return None, None
    if prefer_mac:
        prefer_mac_norm = prefer_mac.upper()
        for m, n in candidates:
            if m.upper() == prefer_mac_norm:
                return m, n
        sys.stderr.write(
            f"airpods: specified MAC {prefer_mac} not found in paired devices.\n"
            f"airpods: found: {candidates}\n"
        )
        return None, None
    # Just pick the first one
    return candidates[0]

# ─── Waybar output ────────────────────────────────────────────────────────────

def anc_label():
    if not state["anc_supported"] or state["anc_mode"] is None:
        return ""
    return f"\nANC: {ANC_LABELS.get(state['anc_mode'], '?')}"


def output():
    if state["connecting"]:
        data = {
            "text": "",
            "tooltip": f"{device_name}: connecting…",
            "class": "connecting",
            "alt": "connecting",
        }
    elif not state["connected"]:
        data = {
            "text": "",
            "tooltip": f"{device_name}: disconnected",
            "class": "disconnected",
            "alt": "disconnected",
        }
    else:
        levels = []
        tooltip_parts = []

        left, right, case = state["left"], state["right"], state["case"]

        if left is not None and right is not None:
            levels.append((left + right) // 2)
            lc = " ⚡" if state["left_charging"] else ""
            rc = " ⚡" if state["right_charging"] else ""
            tooltip_parts.append(f"L: {left}%{lc}  R: {right}%{rc}")
        elif left is not None:
            levels.append(left)
            c = " ⚡" if state["left_charging"] else ""
            tooltip_parts.append(f"L: {left}%{c}")
        elif right is not None:
            levels.append(right)
            c = " ⚡" if state["right_charging"] else ""
            tooltip_parts.append(f"R: {right}%{c}")

        if case is not None:
            c = " ⚡" if state["case_charging"] else ""
            tooltip_parts.append(f"Case: {case}%{c}")

        tooltip_parts.append(anc_label()) if anc_label() else None

        if levels:
            avg = levels[0]
            cls = "critical" if avg <= 20 else "warning" if avg <= 40 else "good"
            data = {
                "text": f"{avg}%",
                "tooltip": f"{device_name}\n" + "\n".join(p for p in tooltip_parts if p),
                "class": cls,
                "alt": "connected",
            }
        else:
            data = {
                "text": "",
                "tooltip": f"{device_name}: connected (waiting for battery…)",
                "class": "good",
                "alt": "connected",
            }

    print(json.dumps(data), flush=True)

# ─── AAP battery parsing ──────────────────────────────────────────────────────

def parse_battery(data):
    if len(data) < 12 or data[:6] != BATTERY_PREFIX:
        return
    count = data[6]
    if count < 1 or count > 3:
        return
    pos = 7
    for _ in range(count):
        if pos + 4 >= len(data):
            break
        btype      = data[pos]
        raw_level  = data[pos + 2]
        status     = data[pos + 3]
        charging   = (status & 0x01) != 0
        disconnected = (status & 0x04) != 0

        level = None if raw_level > 100 or disconnected else raw_level

        if btype in (BATT_SINGLE, BATT_LEFT) and level is not None:
            state["left"] = level
            state["left_charging"] = charging
        elif btype == BATT_RIGHT and level is not None:
            state["right"] = level
            state["right_charging"] = charging
        elif btype == BATT_CASE and level is not None:
            state["case"] = level
            state["case_charging"] = charging
        pos += 5
    output()


def socket_reader(fd):
    global _sock_ref
    owned_fd = os.dup(fd)
    sock = socket.socket(fileno=owned_fd)
    sock.setblocking(True)
    sock.settimeout(30)

    with _sock_lock:
        _sock_ref = sock

    try:
        sock.sendall(HANDSHAKE)
        time.sleep(0.3)
        sock.sendall(REQUEST_NOTIFICATIONS)

        while True:
            try:
                data = sock.recv(1024)
                if not data:
                    break
                parse_battery(data)
            except socket.timeout:
                try:
                    sock.sendall(REQUEST_NOTIFICATIONS)
                except Exception:
                    break
    except Exception as e:
        sys.stderr.write(f"airpods: socket error: {e}\n")
    finally:
        with _sock_lock:
            _sock_ref = None
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        sock.close()
        state.update(connected=False, left=None, right=None, case=None,
                     anc_mode=None)
        output()


def send_anc(mode: int):
    """Send an ANC mode command over the live socket."""
    with _sock_lock:
        sock = _sock_ref
    if sock is None:
        sys.stderr.write("airpods: ANC: no live socket\n")
        return False
    try:
        sock.sendall(anc_command(mode))
        state["anc_mode"] = mode
        state["anc_supported"] = True
        output()
        return True
    except Exception as e:
        sys.stderr.write(f"airpods: ANC send error: {e}\n")
        return False

# ─── BlueZ Profile1 server ───────────────────────────────────────────────────

class ProfileServer:
    def __init__(self, bus):
        self._bus    = bus
        self._reg_id = 0
        self._iface  = Gio.DBusNodeInfo.new_for_xml(PROFILE_XML).interfaces[0]

    def register(self):
        self._reg_id = self._bus.register_object(
            PROFILE_PATH, self._iface, self._on_method_call, None, None,
        )
        proxy = Gio.DBusProxy.new_sync(
            self._bus, Gio.DBusProxyFlags.NONE, None,
            "org.bluez", "/org/bluez", "org.bluez.ProfileManager1", None,
        )
        proxy.call_sync(
            "RegisterProfile",
            GLib.Variant.new_tuple(
                GLib.Variant("o", PROFILE_PATH),
                GLib.Variant("s", AIRPODS_UUID),
                GLib.Variant("a{sv}", {
                    "Name":        GLib.Variant("s", "AirPods Waybar"),
                    "Role":        GLib.Variant("s", "client"),
                    "AutoConnect": GLib.Variant("b", True),
                }),
            ),
            Gio.DBusCallFlags.NONE, -1, None,
        )

    def unregister(self):
        if self._reg_id:
            self._bus.unregister_object(self._reg_id)
            self._reg_id = 0
        try:
            proxy = Gio.DBusProxy.new_sync(
                self._bus, Gio.DBusProxyFlags.NONE, None,
                "org.bluez", "/org/bluez", "org.bluez.ProfileManager1", None,
            )
            proxy.call_sync(
                "UnregisterProfile",
                GLib.Variant.new_tuple(GLib.Variant("o", PROFILE_PATH)),
                Gio.DBusCallFlags.NONE, -1, None,
            )
        except Exception:
            pass

    def _on_method_call(self, conn, sender, path, iface, method, params, invocation):
        if method == "NewConnection":
            _, fd_index, _ = params.unpack()
            fd = invocation.get_message().get_unix_fd_list().get(fd_index)
            state["connected"] = True
            output()
            threading.Thread(target=socket_reader, args=(fd,), daemon=True).start()
        elif method == "RequestDisconnection":
            state.update(connected=False, left=None, right=None, case=None,
                         anc_mode=None)
            output()
        invocation.return_value(None)

# ─── BlueZ helpers ───────────────────────────────────────────────────────────

def check_connected(bus):
    try:
        proxy = Gio.DBusProxy.new_sync(
            bus, Gio.DBusProxyFlags.NONE, None,
            "org.bluez", device_path, "org.bluez.Device1", None,
        )
        val = proxy.get_cached_property("Connected")
        return val.get_boolean() if val else False
    except Exception:
        return False


def connect_profile(bus):
    proxy = Gio.DBusProxy.new_sync(
        bus, Gio.DBusProxyFlags.NONE, None,
        "org.bluez", device_path, "org.bluez.Device1", None,
    )
    for attempt in range(4):
        try:
            proxy.call_sync(
                "ConnectProfile",
                GLib.Variant.new_tuple(GLib.Variant("s", AIRPODS_UUID)),
                Gio.DBusCallFlags.NONE, 5000, None,
            )
            return
        except Exception as e:
            if "InProgress" in str(e) or "busy" in str(e):
                time.sleep(1 + attempt)
                continue
            sys.stderr.write(f"airpods: ConnectProfile: {e}\n")
            return

# ─── ANC menu (rofi / wofi / dmenu fallback) ─────────────────────────────────

def _menu_launcher():
    """Pick the best available menu launcher."""
    for cmd in ("rofi", "wofi", "dmenu"):
        try:
            subprocess.run([cmd, "--version"], capture_output=True)
            return cmd
        except FileNotFoundError:
            continue
    return None


def _show_anc_menu():
    """Show a menu of ANC modes and apply the selected one."""
    if not state["connected"]:
        # If not connected, show a connect option instead
        _show_connect_menu()
        return

    launcher = _menu_launcher()
    if launcher is None:
        sys.stderr.write("airpods: no menu launcher found (install rofi, wofi, or dmenu)\n")
        return

    options = list(ANC_LABELS.values())
    options_str = "\n".join(options)

    try:
        if launcher == "rofi":
            result = subprocess.run(
                ["rofi", "-dmenu", "-p", f"🎧 {device_name} — ANC Mode",
                 "-i", "-no-fixed-num-lines", "-theme-str",
                 'window {width: 300px;} listview {lines: 4;}'],
                input=options_str, capture_output=True, text=True,
            )
        elif launcher == "wofi":
            result = subprocess.run(
                ["wofi", "--dmenu", "--prompt", f"ANC Mode ({device_name})",
                 "--insensitive", "--lines", "4"],
                input=options_str, capture_output=True, text=True,
            )
        else:  # dmenu
            result = subprocess.run(
                ["dmenu", "-p", f"ANC ({device_name})"],
                input=options_str, capture_output=True, text=True,
            )
    except Exception as e:
        sys.stderr.write(f"airpods: menu error: {e}\n")
        return

    chosen = result.stdout.strip()
    if not chosen:
        return

    # Map label back to mode int
    for mode, label in ANC_LABELS.items():
        if label == chosen:
            threading.Thread(target=send_anc, args=(mode,), daemon=True).start()
            break


def _show_connect_menu():
    """When disconnected, show a simple connect/cancel menu."""
    launcher = _menu_launcher()
    if launcher is None:
        # fall back to just trying to connect
        _do_toggle()
        return

    options_str = "Connect\nCancel"
    try:
        if launcher == "rofi":
            result = subprocess.run(
                ["rofi", "-dmenu", "-p", f"🎧 {device_name}"],
                input=options_str, capture_output=True, text=True,
            )
        elif launcher == "wofi":
            result = subprocess.run(
                ["wofi", "--dmenu", "--prompt", device_name],
                input=options_str, capture_output=True, text=True,
            )
        else:
            result = subprocess.run(
                ["dmenu", "-p", device_name],
                input=options_str, capture_output=True, text=True,
            )
    except Exception as e:
        sys.stderr.write(f"airpods: menu error: {e}\n")
        return

    if result.stdout.strip() == "Connect":
        _do_toggle()

# ─── Signal handlers ─────────────────────────────────────────────────────────

def _on_toggle():
    """SIGUSR1 — left-click: toggle connect/disconnect."""
    _do_toggle()
    return True


def _on_menu():
    """SIGUSR2 — right-click: show ANC menu."""
    threading.Thread(target=_show_anc_menu, daemon=True).start()
    return True


def _do_toggle():
    global _connecting_timer

    if state["connecting"]:
        return

    if state["connected"]:
        threading.Thread(target=_do_disconnect, daemon=True).start()
    else:
        state["connecting"] = True
        output()
        _connecting_timer = threading.Timer(CONNECT_TIMEOUT, _on_connect_timeout)
        _connecting_timer.daemon = True
        _connecting_timer.start()
        threading.Thread(target=_do_connect, daemon=True).start()


def _do_connect():
    try:
        subprocess.run(["rfkill", "unblock", "bluetooth"], stderr=subprocess.DEVNULL)
        subprocess.run(
            ["bluetoothctl", "connect", mac],
            timeout=CONNECT_TIMEOUT, capture_output=True,
        )
    except Exception as e:
        sys.stderr.write(f"airpods: connect error: {e}\n")


def _do_disconnect():
    try:
        subprocess.run(
            ["bluetoothctl", "disconnect", mac],
            timeout=10, capture_output=True,
        )
    except Exception as e:
        sys.stderr.write(f"airpods: disconnect error: {e}\n")


def _on_connect_timeout():
    if state["connecting"] and not state["connected"]:
        state["connecting"] = False
        output()
        sys.stderr.write("airpods: connection timed out\n")

# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    global mac, device_name, device_path, _bus, _connecting_timer

    parser = argparse.ArgumentParser(description="AirPods battery monitor for Waybar")
    parser.add_argument(
        "mac", nargs="?", default=os.environ.get("AIRPODS_MAC"),
        help="Bluetooth MAC address (optional — auto-detected if omitted). "
             "Can also be set via AIRPODS_MAC env var.",
    )
    args = parser.parse_args()

    detected_mac, detected_name = pick_airpods(args.mac)

    if not detected_mac:
        if args.mac:
            msg = f"AirPods with MAC {args.mac} not found in paired devices."
        else:
            msg = "No paired AirPods found. Pair them first via bluetoothctl or your BT settings."
        print(json.dumps({
            "text": "?",
            "tooltip": msg,
            "class": "disconnected",
            "alt": "disconnected",
        }), flush=True)
        sys.stderr.write(f"airpods: {msg}\n")
        # Keep running — poll every 10s in case they get paired later
        while True:
            time.sleep(10)
            dm, dn = pick_airpods(args.mac)
            if dm:
                detected_mac, detected_name = dm, dn
                break

    mac         = detected_mac
    device_name = detected_name
    device_path = "/org/bluez/hci0/dev_" + mac.replace(":", "_")

    sys.stderr.write(f"airpods: using device '{device_name}' ({mac})\n")

    _bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

    server = ProfileServer(_bus)
    try:
        server.register()
    except Exception as e:
        print(json.dumps({
            "text": "err",
            "tooltip": f"Profile registration failed: {e}",
            "class": "critical",
        }), flush=True)
        sys.exit(1)

    if check_connected(_bus):
        state["connected"] = True
        output()
        threading.Thread(target=connect_profile, args=(_bus,), daemon=True).start()

    def on_props_changed(conn, sender, path, iface, signal_name, params):
        global _connecting_timer
        if path != device_path:
            return
        iface_name, changed, _ = params.unpack()
        if iface_name != "org.bluez.Device1" or "Connected" not in changed:
            return
        connected = bool(changed["Connected"])
        state["connected"] = connected
        if connected:
            state["connecting"] = False
            if _connecting_timer:
                _connecting_timer.cancel()
            threading.Thread(target=connect_profile, args=(_bus,), daemon=True).start()
        else:
            state.update(left=None, right=None, case=None, anc_mode=None)
        output()

    _bus.signal_subscribe(
        "org.bluez", "org.freedesktop.DBus.Properties", "PropertiesChanged",
        device_path, None, Gio.DBusSignalFlags.NONE, on_props_changed,
    )

    output()

    loop = GLib.MainLoop()
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, _on_toggle)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, _on_menu)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, loop.quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT,  loop.quit)

    try:
        loop.run()
    finally:
        server.unregister()


if __name__ == "__main__":
    main()
