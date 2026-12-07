"""Soundcore Liberty 4 NC (A3947) protocol, shared by the scq CLI and scq-tray.

The earbuds speak Soundcore's packet protocol over RFCOMM channel 7. On firmware
08.61, while a BLE link is also open, they answer on a BLE GATT characteristic
(service 014ef5da, characteristic 8888) instead of RFCOMM, and they switch
between the two. So we send over RFCOMM and listen on both.
"""

import queue
import socket
import threading
import time

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

RFCOMM_CHANNEL = 7
GATT_SERVICE_UUID = "014ef5da-0000-1000-8000-00805f9b34fb"
GATT_NOTIFY_UUID = "00008888-0000-1000-8000-00805f9b34fb"
DEVICE_NAME_HINT = "Liberty 4 NC"

OUT_HEADER = bytes([0x08, 0xEE, 0x00, 0x00, 0x00])
IN_HEADER = bytes([0x09, 0xFF, 0x00, 0x00, 0x01])

CMD_STATE = (0x01, 0x01)
CMD_SET_SOUND_MODES = (0x06, 0x81)
CMD_SOUND_MODES_CHANGED = (0x06, 0x01)
CMD_VOLUME_LEVEL = (0x20, 0x03)

AMBIENT = {0: "noise-canceling", 1: "transparency", 2: "normal"}
NC_MODE = {0: "manual", 1: "adaptive", 2: "transportation"}
TRANSPARENCY = {0: "full", 1: "vocal"}
TRANSPORT = {0: "plane", 1: "train", 2: "bus", 3: "car"}

# Offsets into the 159-byte body of the 01 01 state packet (firmware 08.61).
OFF_BATTERY_LEFT, OFF_BATTERY_RIGHT = 2, 3
OFF_CHARGING_LEFT, OFF_CHARGING_RIGHT = 4, 5
OFF_FIRMWARE = slice(6, 16)
OFF_SOUND_MODES = slice(126, 133)
OFF_CASE_BATTERY = 139


class ScqError(Exception):
    pass


def build_packet(cmd, body=b""):
    packet = OUT_HEADER + bytes(cmd) + (len(body) + 10).to_bytes(2, "little") + bytes(body)
    return packet + bytes([sum(packet) & 0xFF])


class FrameParser:
    """Splits a byte stream into 09 ff ... frames, dropping garbage and bad checksums."""

    def __init__(self):
        self.buffer = b""

    def feed(self, data):
        self.buffer += data
        frames = []
        while True:
            start = self.buffer.find(IN_HEADER)
            if start < 0:
                self.buffer = self.buffer[-(len(IN_HEADER) - 1):]
                return frames
            self.buffer = self.buffer[start:]
            if len(self.buffer) < 9:
                return frames
            length = int.from_bytes(self.buffer[7:9], "little")
            if length < 10:
                self.buffer = self.buffer[1:]
                continue
            if len(self.buffer) < length:
                return frames
            frame, self.buffer = self.buffer[:length], self.buffer[length:]
            if sum(frame[:-1]) & 0xFF == frame[-1]:
                frames.append(frame)


def bluez_objects(bus):
    manager = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
    return manager.GetManagedObjects()


def find_device(bus, mac=None, connected_only=True):
    """Return (object path, address, name) of the earbuds, or None."""
    for path, ifaces in bluez_objects(bus).items():
        dev = ifaces.get("org.bluez.Device1")
        if not dev:
            continue
        address = str(dev.get("Address", ""))
        name = str(dev.get("Name", ""))
        if mac and address.upper() == mac.upper():
            return str(path), address, name
        if not mac and DEVICE_NAME_HINT.lower() in name.lower() and (dev.get("Connected") or not connected_only):
            return str(path), address, name
    return None


class Earbuds:
    """A control connection to the earbuds.

    With own_loop (the CLI), a GLib main loop runs in a background thread to deliver
    GATT notifications. Without it (scq-tray), the caller's main loop must be running
    and request() must be called from another thread.
    """

    def __init__(self, mac=None, bus=None, own_loop=True):
        if bus is None:
            dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
            bus = dbus.SystemBus()
        self.bus = bus
        found = find_device(bus, mac)
        if not found:
            raise ScqError("earbuds not found or not connected (pass --mac to pick one)")
        self.device_path, self.mac, self.name = found
        self.inbox = queue.Queue()
        self.alive = True
        self._stop = False
        self._gatt_char = None
        self._gatt_match = None
        self._loop = None

        self._subscribe_gatt()
        if own_loop:
            self._loop = GLib.MainLoop()
            threading.Thread(target=self._loop.run, daemon=True).start()

        self.sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        self.sock.settimeout(8)
        try:
            self.sock.connect((self.mac, RFCOMM_CHANNEL))
        except OSError as err:
            self.close()
            raise ScqError(f"could not open control channel to {self.mac}: {err}") from err
        self.sock.settimeout(0.5)
        threading.Thread(target=self._read_rfcomm, daemon=True).start()

    def _subscribe_gatt(self):
        objects = bluez_objects(self.bus)
        services = {
            path for path, ifaces in objects.items()
            if path.startswith(self.device_path + "/")
            and str(ifaces.get("org.bluez.GattService1", {}).get("UUID", "")).lower() == GATT_SERVICE_UUID
        }
        for path, ifaces in objects.items():
            char = ifaces.get("org.bluez.GattCharacteristic1")
            if char and str(char.get("UUID", "")).lower() == GATT_NOTIFY_UUID and str(char.get("Service")) in services:
                parser = FrameParser()
                self._gatt_match = self.bus.add_signal_receiver(
                    lambda iface, changed, _inv: self._on_gatt(parser, changed),
                    dbus_interface="org.freedesktop.DBus.Properties",
                    signal_name="PropertiesChanged",
                    path=path,
                )
                self._gatt_char = dbus.Interface(self.bus.get_object("org.bluez", path), "org.bluez.GattCharacteristic1")
                try:
                    self._gatt_char.StartNotify()
                except dbus.DBusException:
                    pass
                return

    def _on_gatt(self, parser, changed):
        if "Value" in changed:
            for frame in parser.feed(bytes(changed["Value"])):
                self.inbox.put(frame)

    def _read_rfcomm(self):
        parser = FrameParser()
        while not self._stop:
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            for frame in parser.feed(data):
                self.inbox.put(frame)
        self.alive = False

    def request(self, cmd, body=b"", timeout=1.0, retries=3, on_other=None):
        """Send a packet and return the body of the reply with the same command.

        Frames with other commands that arrive meanwhile go to on_other(frame).
        """
        packet = build_packet(cmd, body)
        for _ in range(retries):
            try:
                self.sock.send(packet)
            except OSError as err:
                self.alive = False
                raise ScqError(f"control channel closed: {err}") from err
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    frame = self.inbox.get(timeout=remaining)
                except queue.Empty:
                    break
                if tuple(frame[5:7]) == tuple(cmd):
                    return frame[9:-1]
                if on_other:
                    on_other(frame)
        raise TimeoutError(f"no reply to command {cmd[0]:02x} {cmd[1]:02x}")

    def next_frame(self, timeout):
        """Wait up to timeout seconds for an unrequested frame; None if none came."""
        try:
            return self.inbox.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self):
        self._stop = True
        self.alive = False
        sock = getattr(self, "sock", None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._gatt_match is not None:
            self._gatt_match.remove()
            self._gatt_match = None
        if self._gatt_char is not None:
            try:
                self._gatt_char.StopNotify()
            except dbus.DBusException:
                pass
            self._gatt_char = None
        if self._loop is not None:
            self._loop.quit()


def parse_sound_modes(raw):
    return {
        "ambient": AMBIENT.get(raw[0], f"unknown({raw[0]})"),
        "manual_level": raw[1] >> 4,
        "adaptive_level": raw[1] & 0x0F,
        "transparency": TRANSPARENCY.get(raw[2], f"unknown({raw[2]})"),
        "nc_mode": NC_MODE.get(raw[3], f"unknown({raw[3]})"),
        "wind_noise": raw[4],
        "environment_detection": bool(raw[5]),
        "transport": TRANSPORT.get(raw[6], f"unknown({raw[6]})"),
    }


def read_state(buds, **kwargs):
    body = buds.request(CMD_STATE, **kwargs)
    if len(body) < OFF_CASE_BATTERY + 1:
        raise ScqError(f"unexpected state packet length {len(body)}")
    return body


def parse_state(body):
    """Turn a 01 01 state body into a plain dict."""
    raw_modes = bytes(body[OFF_SOUND_MODES])
    firmware = bytes(body[OFF_FIRMWARE]).decode(errors="replace")
    return {
        "left": body[OFF_BATTERY_LEFT],
        "right": body[OFF_BATTERY_RIGHT],
        "case": body[OFF_CASE_BATTERY],
        "left_charging": bool(body[OFF_CHARGING_LEFT]),
        "right_charging": bool(body[OFF_CHARGING_RIGHT]),
        "firmware_left": firmware[:5],
        "firmware_right": firmware[5:],
        "raw_modes": raw_modes,
        **parse_sound_modes(raw_modes),
    }


def battery_percent(level):
    """Battery level 0-5 as a percentage, or None when the bud is out of the case's reach."""
    return level * 20 if level <= 5 else None


def reverse(mapping, name):
    return {v: k for k, v in mapping.items()}[name]
