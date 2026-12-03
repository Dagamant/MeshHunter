"""Radios plugged in / unplugged while the app runs: device-list diffing,
the add prompt's options, and a running SnifferWorker gaining and losing
radios without reconnecting."""

import json
import queue
import threading
import time

import pytest

from meshhunter.core import devices as D
from meshhunter.core import sniffer_worker as SW
from meshhunter.core.session import worker_uses_device


def test_diff_devices_keeps_list_order():
    before = ["/dev/ttyACM0", "/dev/ttyACM1", "USB LoRa: A1"]
    after = ["/dev/ttyACM1", "USB LoRa: B2", "/dev/ttyACM2"]
    added, removed = D.diff_devices(before, after)
    assert added == ["USB LoRa: B2", "/dev/ttyACM2"]
    assert removed == ["/dev/ttyACM0", "USB LoRa: A1"]
    assert D.diff_devices(after, after) == ([], [])


def actions(choices):
    return [a for a, _ in choices]


def test_hotplug_choices():
    # Nothing connected: connect it (as what it is), or ignore.
    assert actions(D.hotplug_choices(True, False, False)) == ["connect", "ignore"]
    assert actions(D.hotplug_choices(False, False, False)) == ["connect", "gps", "ignore"]
    # Sniffers running: a new sniffer can join them.
    assert actions(D.hotplug_choices(True, True, True)) == ["add_to_sniffers", "switch", "ignore"]
    # A companion connected: a sniffer can only replace it.
    assert actions(D.hotplug_choices(True, True, False)) == ["switch", "ignore"]
    assert actions(D.hotplug_choices(False, True, True)) == ["switch", "gps", "ignore"]
    labels = dict(D.hotplug_choices(False, False, False))
    assert labels["connect"] == "Connect as companion"
    assert dict(D.hotplug_choices(True, False, False))["connect"] == "Connect as LoRa sniffer"


def test_watcher_reports_changes():
    snapshots = [["/dev/ttyACM0"], ["/dev/ttyACM0", "USB LoRa: A1"], ["USB LoRa: A1"], ["USB LoRa: A1"]]
    q = queue.Queue()
    watcher = D.DeviceWatcher(q, snapshot=lambda: snapshots.pop(0))
    watcher.devices = snapshots.pop(0)  # start() without the thread
    assert watcher.poll() == (["USB LoRa: A1"], [])
    assert q.get_nowait() == ("devices_changed", {"added": ["USB LoRa: A1"], "removed": []})
    assert watcher.poll() == ([], ["/dev/ttyACM0"])
    assert q.get_nowait()[1]["removed"] == ["/dev/ttyACM0"]
    assert watcher.poll() == ([], [])
    assert q.empty()


def test_watcher_survives_enumeration_errors():
    q = queue.Queue()

    def boom():
        raise OSError("usb hiccup")

    watcher = D.DeviceWatcher(q, snapshot=boom)
    watcher.devices = ["/dev/ttyACM0"]
    assert watcher.poll() == ([], [])
    assert watcher.devices == ["/dev/ttyACM0"]  # not mistaken for "everything unplugged"
    assert q.empty()


def test_worker_uses_device():
    class Companion:
        port = "/dev/ttyACM0"
        connection_kind = "serial"

    class Ble:
        port = "AA:BB"
        connection_kind = "ble"

    class Sniffers:
        is_sniffer = True
        ports = ["/dev/ttyACM1", "USB LoRa: A1"]

    assert worker_uses_device(Companion(), "/dev/ttyACM0")
    assert not worker_uses_device(Companion(), "/dev/ttyACM1")
    assert not worker_uses_device(Ble(), "AA:BB")
    assert worker_uses_device(Sniffers(), "USB LoRa: A1")
    assert not worker_uses_device(None, "/dev/ttyACM0")


# ---- SnifferWorker gaining / losing radios --------------------------------


class FakeRadioPort:
    """Just enough sniffer firmware: answers HELLO and GO, then idles."""

    def __init__(self, port):
        self.port = port
        self.out = queue.Queue()
        self.closed = False

    def write(self, data):
        for line in data.decode().splitlines():
            cmd = line.split(" ")[0]
            if cmd == "HELLO":
                self.out.put({"ev": "hello", "fw": "test", "ver": 1, "radio": 0, "running": False})
            elif cmd == "GO":
                self.out.put({"ev": "ok", "cmd": "GO"})

    def flush(self):
        pass

    def readline(self):
        if self.closed:
            raise OSError("closed")
        try:
            return (json.dumps(self.out.get(timeout=0.05)) + "\n").encode()
        except queue.Empty:
            return b""

    def close(self):
        self.closed = True


class Collect:
    def __init__(self):
        self.items = []
        self.lock = threading.Lock()

    def put(self, item):
        with self.lock:
            self.items.append(item)

    def latest(self, kind):
        with self.lock:
            found = [p for k, p in self.items if k == kind]
        return found[-1] if found else None

    def logs(self):
        with self.lock:
            return [p for k, p in self.items if k == "log"]


def wait_for(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def fake_radios(monkeypatch, tmp_path):
    opened = {}

    def open_port(port):
        opened[port] = FakeRadioPort(port)
        return opened[port]

    monkeypatch.setattr(SW, "open_radio_port", open_port)
    monkeypatch.setattr(SW.SnifferWorker, "_load_tables", lambda self: None)
    monkeypatch.setattr(SW.SnifferWorker, "_open_raw_log", lambda self: None)
    return opened


def radio_states(ui):
    return {r["port"]: r["state"] for r in ui.latest("sniffer_radios") or []}


def test_sniffer_worker_adds_and_removes_radios(fake_radios):
    ui = Collect()
    worker = SW.SnifferWorker(["/dev/ttyACM0", "/dev/ttyACM1"], ui, {})
    worker.start()
    try:
        assert wait_for(lambda: radio_states(ui) == {"/dev/ttyACM0": "listening", "/dev/ttyACM1": "listening"})

        worker.add_radio("/dev/ttyACM2")
        assert wait_for(lambda: radio_states(ui).get("/dev/ttyACM2") == "listening")
        assert worker.ports == ["/dev/ttyACM0", "/dev/ttyACM1", "/dev/ttyACM2"]
        worker.add_radio("/dev/ttyACM2")  # already there: no second link
        time.sleep(0.2)
        assert len(worker.links) == 3

        worker.remove_radio("/dev/ttyACM1")
        assert wait_for(lambda: set(radio_states(ui)) == {"/dev/ttyACM0", "/dev/ttyACM2"})
        assert wait_for(lambda: fake_radios["/dev/ttyACM1"].closed)
        assert worker.is_alive()
        # Its profiles went to the radios left.
        assert {p["radio"] for p in ui.latest("sniffer_profiles")} <= {"ttyACM0", "ttyACM2"}
        assert any("Removed radio ttyACM1" in line for line in ui.logs())

        worker.remove_radio("/dev/ttyACM0")
        worker.remove_radio("/dev/ttyACM2")
        assert wait_for(lambda: not worker.is_alive())
        assert ui.latest("status") == "Disconnected"
    finally:
        worker.stop()


def test_single_sniffer_becomes_multi(fake_radios):
    ui = Collect()
    worker = SW.SnifferWorker("/dev/ttyACM0", ui, {})
    assert not worker.multi
    worker.start()
    try:
        assert wait_for(lambda: radio_states(ui).get("/dev/ttyACM0") == "listening")
        worker.add_radio("USB LoRa: A1B2")
        assert wait_for(lambda: radio_states(ui).get("USB LoRa: A1B2") == "listening")
        assert worker.multi
        assert radio_states(ui)["/dev/ttyACM0"] == "listening"
    finally:
        worker.stop()
    assert wait_for(lambda: not worker.is_alive())
