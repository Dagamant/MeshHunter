import csv
import sys
import textwrap

import numpy as np
import pytest

from meshhunter.core import rf_sensors as R


@pytest.mark.parametrize("model,category", [
    ("ERT-SCM", "Meter"),
    ("Neptune-R900", "Meter"),
    ("Schrader", "TPMS"),
    ("Toyota", "TPMS"),
    ("Honeywell-Security", "Security"),
    ("Honeywell-ActivLink", "Doorbell"),
    ("Fineoffset-WH65B", "Weather"),
    ("Acurite-Tower", "Weather"),
    ("LaCrosse-TX141THBv2", "Weather"),
    ("Govee-Water", "Leak"),
    ("Generic-Remote", "Remote"),
    ("Something-Unknown", "Other"),
    ("", "Other"),
    (None, "Other"),
])
def test_classify(model, category):
    assert R.classify(model) == category


def test_hop_plan_order_and_extras():
    assert [h[0] for h in R.hop_plan()] == [912_600_000, 915_000_000, 916_600_000]
    plan = R.hop_plan(["433", "315"])
    assert [h[0] for h in plan][-2:] == [315_000_000, 433_920_000]
    assert len(R.hop_plan(["nope"])) == 3  # unknown extras are ignored


def test_scan_hops_cover_the_whole_band():
    plan = R.hop_plan(["433"], scan=True)
    assert [h[0] for h in plan[:3]] == [912_600_000, 915_000_000, 916_600_000]
    assert plan[-1][0] == 433_920_000
    scan = [h for h in plan if R.is_scan_hop(h)]
    assert scan and not any(R.is_scan_hop(h) for h in R.hop_plan())
    # Every 10 kHz of 902-928 MHz sits in the middle 75% (what BurstDetector
    # looks at) of some 33 cm hop -- Meshtastic's 906.875 included.
    views = [(c - r * 0.375, c + r * 0.375) for c, r, _ in plan if c < 1e9 and c > 900e6]
    for f in range(902_000_000, 928_000_001, 10_000):
        assert any(a <= f <= b for a, b in views), f


def test_device_key():
    assert R.device_key({"model": "Acurite-Tower", "id": 1234, "channel": "A"}) == "Acurite-Tower|1234|A"
    assert R.device_key({}) == "?||"


def test_readings_formatting():
    event = {
        "time": "2026-11-21T00:00:00", "model": "Fineoffset-WH65B", "id": 7,
        "temperature_C": 21.43, "humidity": 56, "battery_ok": 1, "wind_avg_m_s": 3.25,
        "rain_mm": 1234.5, "rssi": -10.0, "extra": {"nested": 1},
    }
    assert R.readings(event) == "21.4°C · 56% · bat ok · wind avg 3.2 m/s · rain 1234 mm"
    assert R.readings({"battery_ok": 0}) == "bat LOW"
    assert R.readings({"consumption_data": 123}) == "consumption data 123"


def test_rtl_433_command():
    cmd = R.rtl_433_command("/usr/bin/rtl_433", 915e6, 2.4e6)
    assert cmd[:7] == ["/usr/bin/rtl_433", "-r", "cu8:-", "-f", "915000000", "-s", "2400000"]
    assert "-T" not in cmd and "json" in cmd


def test_sensor_log_add_save_load(tmp_path):
    csv_path, raw_path = tmp_path / "rf.csv", tmp_path / "rf.jsonl"
    log = R.SensorLog(csv_path, raw_path)
    base = {"model": "Acurite-Tower", "id": 99, "channel": "B", "temperature_C": 20.0, "hop_hz": 915_000_000}
    log.add({**base, "time": "2026-11-21T10:00:00", "rssi": -20.0, "lat": 1.0, "lon": 2.0})
    log.add({**base, "time": "2026-11-21T10:01:00", "rssi": -5.0, "lat": 3.0, "lon": 4.0})
    row = log.add({**base, "time": "2026-11-21T10:02:00", "rssi": -30.0, "lat": 5.0, "lon": 6.0})
    assert row["count"] == "3"
    assert row["category"] == "Weather"
    assert row["first_seen"] == "2026-11-21T10:00:00"
    assert row["last_seen"] == "2026-11-21T10:02:00"
    assert row["best_rssi"] == "-5.0" and row["last_rssi"] == "-30.0"
    # Location is where the signal was strongest, not the latest.
    assert (row["lat"], row["lon"]) == ("3.000000", "4.000000")
    assert row["freq_mhz"] == "915.000"
    assert row["readings"] == "20.0°C"
    log.save()

    with csv_path.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1 and rows[0]["key"] == "Acurite-Tower|99|B"
    assert len(raw_path.read_text(encoding="utf-8").splitlines()) == 3

    reloaded = R.SensorLog(csv_path, raw_path)
    again = reloaded.add({**base, "time": "2026-11-21T11:00:00", "rssi": -50.0})
    assert again["count"] == "4"
    assert again["first_seen"] == "2026-11-21T10:00:00"
    assert again["best_rssi"] == "-5.0"


def test_sensor_log_freq_from_event(tmp_path):
    log = R.SensorLog(tmp_path / "a.csv", tmp_path / "a.jsonl")
    row = log.add({"model": "ERT-SCM", "id": 1, "freq": 912.38})
    assert row["freq_mhz"] == "912.380"
    assert row["best_rssi"] == "" and row["last_rssi"] == ""


RATE = 2_400_000
CHUNK = 131_072


def _noise(rng, n=CHUNK, amp=0.02):
    return (rng.normal(size=n) + 1j * rng.normal(size=n)) * amp


def _tone(offset_hz, n=CHUNK, amp=0.05, on=(0, CHUNK)):
    t = np.arange(n) / RATE
    s = np.zeros(n, complex)
    s[on[0]:on[1]] = amp * np.exp(2j * np.pi * offset_hz * t[on[0]:on[1]])
    return s


def _chirp(offset_hz, bw_hz, n=CHUNK, amp=0.05):
    t = np.arange(n) / RATE
    inst = offset_hz - bw_hz / 2 + bw_hz * ((t % 0.001) / 0.001)
    return amp * np.exp(2j * np.pi * np.cumsum(inst) / RATE)


def _run_detector(chunks, center=906_000_000):
    det = R.BurstDetector(center, RATE)
    out, t = [], 1000.0
    for iq in chunks:
        t += len(iq) / RATE
        out += det.feed(iq, t)
    return out + det.finish()


def test_detector_quiet_band_reports_nothing():
    rng = np.random.default_rng(0)
    assert _run_detector([_noise(rng) for _ in range(30)]) == []


def test_detector_finds_lora_like_burst():
    rng = np.random.default_rng(1)
    chunks = [_noise(rng) for _ in range(10)]
    chunks += [_noise(rng) + _chirp(300_000, 125_000) for _ in range(3)]
    chunks += [_noise(rng) for _ in range(5)]
    bursts = _run_detector(chunks)
    assert len(bursts) == 1
    b = bursts[0]
    assert abs(b["freq_mhz"] - 906.3) < 0.01
    assert 110 <= b["bandwidth_khz"] <= 145
    assert abs(b["power_db"] - 20 * np.log10(0.05)) < 2  # -26 dBFS
    assert b["snr_db"] > 10
    assert 100 <= b["duration_ms"] <= 200
    assert not b["clipped"] and b["hop_hz"] == 906_000_000


def test_detector_separates_two_signals_and_ignores_a_steady_carrier():
    rng = np.random.default_rng(2)
    steady = _tone(-600_000, amp=0.03)
    chunks = [_noise(rng) + steady for _ in range(400)]  # long enough to fade into the floor
    chunks += [_noise(rng) + steady + _tone(-200_000, on=(10_000, 40_000)) + _tone(500_000, on=(60_000, 90_000))]
    chunks += [_noise(rng) + steady for _ in range(3)]
    det = R.BurstDetector(906_000_000, RATE)
    t, late = 0.0, []
    for i, iq in enumerate(chunks):
        t += CHUNK / RATE
        got = det.feed(iq, t)
        if i >= 400:
            late += got
    late += det.finish()
    assert sorted(round(b["freq_mhz"], 2) for b in late) == [905.8, 906.5]


def test_detector_flags_signals_at_the_edge():
    rng = np.random.default_rng(3)
    chunks = [_noise(rng) for _ in range(5)] + [_noise(rng) + _chirp(950_000, 250_000)] + [_noise(rng)]
    bursts = _run_detector(chunks)
    assert bursts and all(b["clipped"] for b in bursts)


def test_signal_log_groups_by_frequency(tmp_path):
    log = R.SignalLog(tmp_path / "sig.csv")
    base = {"time": "2026-12-09T01:00:00", "bandwidth_khz": 125.0, "power_db": -30.0, "snr_db": 15.0,
            "duration_ms": 80, "hop_hz": 906_042_000, "start_ts": 1.0, "end_ts": 2.0, "clipped": False}
    row, new = log.add({**base, "freq_mhz": 906.874})
    assert new and row["category"] == "Signal" and row["freq_mhz"] == "906.874"
    row, new = log.add({**base, "freq_mhz": 906.880, "power_db": -20.0, "time": "2026-12-09T01:00:05"})
    assert not new and row["count"] == "2" and row["best_rssi"] == "-20.0"
    assert row["last_seen"] == "2026-12-09T01:00:05"
    assert "125 kHz wide" in row["readings"] and "not decoded" in row["readings"]
    _, new = log.add({**base, "freq_mhz": 915.2})
    assert new and len(log.rows) == 2
    with (tmp_path / "sig.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 3 and rows[0]["freq_mhz"] == "906.874" and rows[0]["hop_mhz"] == "906.042"


class FakeSdr:
    """Stands in for rtlsdr.RtlSdr: noise, plus a tone at +300 kHz in
    chunks 3-4 when burst=True."""

    def __init__(self, burst=False):
        self.rng = np.random.default_rng(5)
        self.burst = burst
        self.reads = 0
        self.closed = False
        self.tuned = []

    def configure(self, center_hz, sample_rate, gain_db=None):
        self.tuned.append(center_hz)

    def tune(self, center_hz):
        self.tuned.append(center_hz)

    def read_bytes(self, n):
        x = _noise(self.rng, n)
        if self.burst and n == CHUNK and self.reads in (3, 4):
            x = x + _tone(300_000, n)
        if n == CHUNK:
            self.reads += 1
        raw = np.empty(2 * n, np.float32)
        raw[0::2], raw[1::2] = x.real, x.imag
        return np.clip(raw * 127.5 + 127.5, 0, 255).astype(np.uint8).tobytes()

    def close(self):
        self.closed = True


def _one_hop(worker, dwell=0.4):
    worker.dwell_s = dwell
    original = worker._run_hop

    def run_once(*args):
        try:
            original(*args)
        finally:
            worker._stop.set()

    worker._run_hop = run_once
    worker.run()


@pytest.mark.skipif(sys.platform == "win32", reason="fake rtl_433 is a POSIX script")
def test_worker_parses_rtl_433_output(tmp_path):
    """Run the worker against a stand-in rtl_433 that prints JSON lines."""
    fake = tmp_path / "rtl_433"
    fake.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, sys
        print("rtl_433 version x")
        print("not json {{")
        print("{{broken")
        print(json.dumps({{"no_model": 1}}))
        print(json.dumps({{"model": "Acurite-Tower", "id": 5, "temperature_C": 3.5, "time": "@0.5s", "freq": 433.9}}))
        sys.stdout.flush()
        n = len(sys.stdin.buffer.read())
        open({str(tmp_path / "got")!r}, "w").write(str(n))
        """))
    fake.chmod(0o755)

    class Gps:
        fix = (40.5, -80.25)

    events, hops, errors, signals = [], [], [], []
    sdr = FakeSdr()
    worker = R.Rtl433Worker(events.append, lambda *a: hops.append(a), errors.append, on_signal=signals.append,
                            exe=str(fake), gps_state=Gps(), sdr_factory=lambda: sdr)
    _one_hop(worker)  # one hop is enough
    assert errors == [] and signals == []
    assert hops[0][0] == 912_600_000 and sdr.tuned[0] == 912_600_000
    assert len(events) == 1
    ev = events[0]
    assert ev["model"] == "Acurite-Tower" and ev["hop_hz"] == 912_600_000
    assert (ev["lat"], ev["lon"]) == (40.5, -80.25)
    assert ev["time"][:2] == "20"  # wall-clock, not rtl_433's sample position
    assert "freq" not in ev  # outside this hop's view, so not trusted
    # rtl_433 got the samples through its stdin.
    assert int((tmp_path / "got").read_text()) >= CHUNK * 2
    assert sdr.closed


def test_worker_without_rtl_433_still_reports_signals():
    errors, signals = [], []
    worker = R.Rtl433Worker(lambda e: None, lambda *a: None, errors.append, on_signal=signals.append, exe="",
                            scan=False, sdr_factory=lambda: FakeSdr(burst=True))
    _one_hop(worker)
    assert errors == [R.INSTALL_HINT]
    assert len(signals) == 1
    assert abs(signals[0]["freq_mhz"] - 912.9) < 0.01
    assert signals[0]["hop_hz"] == 912_600_000


@pytest.mark.skipif(sys.platform == "win32", reason="fake rtl_433 is a POSIX script")
def test_worker_drops_bursts_rtl_433_decoded(tmp_path):
    fake = tmp_path / "rtl_433"
    fake.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, sys
        sys.stdin.buffer.read()
        print(json.dumps({{"model": "Acurite-Tower", "id": 5, "freq": 912.9}}))
        """))
    fake.chmod(0o755)
    events, signals = [], []
    worker = R.Rtl433Worker(events.append, lambda *a: None, lambda e: None, on_signal=signals.append,
                            exe=str(fake), scan=False, sdr_factory=lambda: FakeSdr(burst=True))
    _one_hop(worker)
    assert len(events) == 1 and events[0]["freq"] == 912.9
    assert signals == []


def test_worker_retries_when_the_dongle_is_busy(monkeypatch):
    monkeypatch.setattr(R, "BUSY_RETRY_S", 0)
    errors = []
    calls = []

    def factory():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("rtlsdr_open failed (-6)")
        return FakeSdr()

    worker = R.Rtl433Worker(lambda e: None, lambda *a: None, errors.append, exe="", scan=False,
                            sdr_factory=factory)
    _one_hop(worker, dwell=0.1)
    assert len(calls) == 2
    assert any("busy" in e for e in errors)
