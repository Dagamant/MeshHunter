"""Finding/selecting a device to connect to: serial ports and BLE scanning."""

import asyncio
import os
import threading

import serial.tools.list_ports
from bleak import BleakScanner

from .constants import BLE_PREFIX, BLE_SCAN_TIMEOUT, SNIFFER_GROUP_ENTRY, SNIFFER_USB_PRODUCT, USB_RADIO_PREFIX


def list_serial_ports():
    return [p.device for p in serial.tools.list_ports.comports()]


def list_usb_radios():
    """Device-list entries for CH341-bridged USB LoRa sticks (MeshToad,
    MeshStick...). Empty if pyusb/libusb isn't available."""
    try:
        from .ch341 import find_devices
        found = find_devices()
    except Exception:  # no pyusb, no libusb backend, USB error...
        return []
    return [f"{USB_RADIO_PREFIX}{serial or 'unknown serial'}" for serial, _ in found]


def list_sniffer_devices():
    """Every connected sniffer radio: XIAO sniffer ports, then USB sticks."""
    return sorted(p for p in list_serial_ports() if is_sniffer_port(p)) + sorted(list_usb_radios())


def list_devices():
    """Everything Connect can open, minus BLE (which needs a slow scan).
    With two or more sniffer radios plugged in, "All LoRa sniffers" comes
    first: it runs them together as one device."""
    devices = list_serial_ports() + list_usb_radios()
    count = len(list_sniffer_devices())
    if count >= 2:
        devices.insert(0, f"{SNIFFER_GROUP_ENTRY} ({count} radios)")
    return devices


def hardware_snapshot():
    """Every pluggable radio/serial device present right now, as the same
    entries list_devices() shows (no "All LoRa sniffers", no BLE). What the
    hotplug watcher compares between polls."""
    return list_serial_ports() + list_usb_radios()


def diff_devices(before, after):
    """(added, removed) between two hardware_snapshot() lists, each in the
    order the devices are listed."""
    old, new = set(before), set(after)
    return [d for d in after if d not in old], [d for d in before if d not in new]


def same_device(a, b):
    """True if two device entries name the same device -- a serial port
    typed as a /dev/serial/by-id/... symlink matches its /dev/ttyX."""
    if a == b:
        return True
    if parse_device_selection(a)[0] != "serial" or parse_device_selection(b)[0] != "serial":
        return False
    return os.path.realpath(a) == os.path.realpath(b)


def is_sniffer_entry(entry):
    """True for a radio that runs as a LoRa sniffer: a CH341 USB stick, or
    a serial port enumerating as MeshHunter sniffer firmware."""
    kind, target = parse_device_selection(entry)
    return kind == "usb_radio" or (kind == "serial" and is_sniffer_port(target))


# What to offer when a device is plugged in while the app runs -- (action,
# button label) pairs, in button order. See hotplug_choices().
HOTPLUG_ADD_TO_SNIFFERS = "add_to_sniffers"
HOTPLUG_CONNECT = "connect"
HOTPLUG_SWITCH = "switch"
HOTPLUG_GPS = "gps"
HOTPLUG_IGNORE = "ignore"


def hotplug_choices(sniffer, connected, connected_is_sniffer):
    """The options for a newly plugged-in device.

    sniffer: the new device is a LoRa sniffer radio (see is_sniffer_entry);
    otherwise it's a plain serial port -- a MeshCore companion, or a GPS.
    connected / connected_is_sniffer: what the app is connected to now.
    """
    choices = []
    if sniffer and connected and connected_is_sniffer:
        choices.append((HOTPLUG_ADD_TO_SNIFFERS, "Add to running sniffers"))
    if connected:
        choices.append((HOTPLUG_SWITCH, "Disconnect and use this"))
    else:
        choices.append((HOTPLUG_CONNECT, "Connect as LoRa sniffer" if sniffer else "Connect as companion"))
    if not sniffer:
        choices.append((HOTPLUG_GPS, "Use as GPS receiver"))
    choices.append((HOTPLUG_IGNORE, "Ignore"))
    return choices


class DeviceWatcher:
    """Polls for radios/serial devices being plugged in or unplugged while
    the app runs, and reports each change through ui_queue as
    ("devices_changed", {"added": [...], "removed": [...]}).

    Polling rather than OS hotplug notifications: pyserial and pyusb have
    no portable notification API, and listing is cheap (sysfs on Linux, no
    USB traffic for already-seen CH341 sticks -- see ch341.find_devices)."""

    def __init__(self, ui_queue, interval=2.0, snapshot=hardware_snapshot):
        self.ui_queue = ui_queue
        self.interval = interval
        self._snapshot = snapshot
        self._stop = threading.Event()
        self._thread = None
        self.devices = []

    def start(self):
        self.devices = self._safe_snapshot() or []
        self._thread = threading.Thread(target=self._run, name="device-watcher", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def poll(self):
        """One check; returns (added, removed). The thread calls this."""
        current = self._safe_snapshot()
        if current is None:
            return [], []
        added, removed = diff_devices(self.devices, current)
        self.devices = current
        if added or removed:
            self.ui_queue.put(("devices_changed", {"added": added, "removed": removed}))
        return added, removed

    def _safe_snapshot(self):
        try:
            return self._snapshot()
        except Exception:  # a USB/serial enumeration hiccup: try again next poll
            return None

    def _run(self):
        while not self._stop.wait(self.interval):
            self.poll()


def is_sniffer_port(port):
    """True if `port` is a MeshHunter sniffer, recognised by the USB product
    string its firmware enumerates with -- no need to open the port and
    probe it (which would reset an ESP32-based companion on the way)."""
    # Resolve symlinks so stable /dev/serial/by-id/... paths work too.
    real = os.path.realpath(port)
    for p in serial.tools.list_ports.comports():
        if p.device == port or os.path.realpath(p.device) == real:
            return SNIFFER_USB_PRODUCT in (p.product or "") or SNIFFER_USB_PRODUCT in (p.description or "")
    return False


def format_ble_entry(name, address):
    return f"{BLE_PREFIX}{name} ({address})"


def parse_device_selection(value):
    """("ble", address) for a "BLE: name (address)" entry, ("usb_radio",
    usb serial or "") for a "USB LoRa: serial" entry, ("sniffer_group", "")
    for "All LoRa sniffers", else ("serial", value)."""
    if value.startswith(BLE_PREFIX) and value.endswith(")") and "(" in value:
        return "ble", value[value.rindex("(") + 1:-1]
    if value.startswith(SNIFFER_GROUP_ENTRY):
        return "sniffer_group", ""
    if value.startswith(USB_RADIO_PREFIX):
        serial = value[len(USB_RADIO_PREFIX):].strip()
        return "usb_radio", "" if serial == "unknown serial" else serial
    return "serial", value


async def scan_ble_devices(timeout=BLE_SCAN_TIMEOUT):
    """MeshCore BLE devices only -- meshcore's own BLEConnection matches on
    the same "local name starts with MeshCore" rule (see ble_cx.py), so
    scanning for anything broader would just fill the list with unrelated
    phones/headphones/etc. that could never be connected to anyway."""
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    devices = []
    for address, (device, adv) in found.items():
        name = adv.local_name or device.name
        if name and name.startswith("MeshCore"):
            devices.append((name, address))
    devices.sort(key=lambda d: d[0])
    return devices


def scan_ble_devices_sync(ui_queue, timeout=BLE_SCAN_TIMEOUT):
    """Thread target: BLE scanning is async and takes seconds, so it runs on
    its own throwaway event loop off the GUI thread, reporting back through
    the same ui_queue every other background operation in this app uses."""
    try:
        devices = asyncio.run(scan_ble_devices(timeout))
    except Exception as exc:
        ui_queue.put(("log", f"-- BLE scan failed: {exc} --"))
        return
    ui_queue.put(("ble_devices", devices))
