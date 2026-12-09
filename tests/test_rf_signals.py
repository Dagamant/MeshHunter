"""Sensors mode's own signal detection (BurstDetector, SignalLog) and the
rtl_433 worker fed from a stand-in dongle. numpy is a GUI-only dependency,
so these skip on terminal-only installs."""

import csv
import json
import os
import sys
import textwrap

import pytest

np = pytest.importorskip("numpy")

from meshhunter.core import rf_sensors as R  # noqa: E402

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


def test_detector_measures_spectrum_shape():
    rng = np.random.default_rng(4)
    lora = _run_detector([_noise(rng) for _ in range(5)] + [_noise(rng) + _chirp(200_000, 125_000)] * 2)
    # 2-FSK, +-40 kHz deviation, random bits at 20 kbps.
    bits = rng.integers(0, 2, CHUNK // 120 + 1)
    dev = np.repeat(np.where(bits == 1, 40_000, -40_000), 120)[:CHUNK]
    fsk_sig = 0.05 * np.exp(2j * np.pi * np.cumsum(-300_000 + dev) / RATE)
    fsk = _run_detector([_noise(rng) for _ in range(5)] + [_noise(rng) + fsk_sig] * 2)
    assert lora[0]["flatness_db"] > -4.5
    assert len(fsk) == 1  # both tones are one signal
    assert fsk[0]["flatness_db"] < -7


def _burst(freq, t, **kw):
    base = {"time": "2026-12-09T01:00:00", "bandwidth_khz": 245.0, "power_db": -30.0, "snr_db": 15.0,
            "duration_ms": 600, "hop_hz": 906_042_000, "start_ts": t, "end_ts": t + 0.6, "clipped": False,
            "flatness_db": -2.0, "freq_mhz": freq}
    return {**base, **kw}


def test_signal_log_groups_by_frequency_and_guesses(tmp_path):
    log = R.SignalLog(tmp_path / "sig.csv")
    row, new = log.add(_burst(906.874, 100.0))
    assert new and row["category"] == "Signal" and row["freq_mhz"] == "906.874"
    assert row["model"].startswith("Meshtastic LongFast")
    row, new = log.add(_burst(906.880, 130.0, power_db=-20.0, time="2026-12-09T01:00:30"))
    assert not new and row["count"] == "2" and row["best_rssi"] == "-20.0"
    assert row["last_seen"] == "2026-12-09T01:00:30"
    assert "245 kHz wide" in row["readings"] and "every ~30 s" in row["readings"]
    assert "likely: Meshtastic LongFast" in row["readings"]
    assert row["guesses"][0].kind == "mesh"
    _, new = log.add(_burst(921.33, 140.0, bandwidth_khz=8, duration_ms=30, flatness_db=None))
    assert new and len(log.rows) == 2
    assert log.rows["signal|921.325"]["model"] == "Unknown signal"
    with (tmp_path / "sig.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 3 and rows[0]["freq_mhz"] == "906.874" and rows[0]["hop_mhz"] == "906.042"
    assert rows[0]["likely"].startswith("Meshtastic LongFast") and rows[2]["likely"] == ""


def test_signal_log_spots_hopping(tmp_path):
    log = R.SignalLog(tmp_path / "sig.csv")
    for i, f in enumerate((911.2, 912.05, 912.7, 913.35, 914.1, 911.6)):
        row, _ = log.add(_burst(f, 10.0 + i, bandwidth_khz=40, duration_ms=10, flatness_db=-9))
    assert row["hop_slots"] >= 4 and "hopping" in row["readings"]
    assert row["guesses"][0].kind == "meter"
    # A burst a different shape doesn't count towards the hop.
    lone, _ = log.add(_burst(913.9, 16.0, bandwidth_khz=250, duration_ms=600))
    assert lone["hop_slots"] == 1


def test_signal_log_sets_an_older_layout_aside(tmp_path):
    path = tmp_path / "sig.csv"
    path.write_text("time,freq_mhz\n2026-01-01T00:00:00,900.000\n", encoding="utf-8")
    R.SignalLog(path).add(_burst(906.875, 1.0, capture="/x/a.cu8"))
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    assert list(rows[0]) == R.SIGNAL_FIELDS and rows[0]["capture"] == "/x/a.cu8"
    old = [p for p in tmp_path.iterdir() if p.name.startswith("sig-")]
    assert len(old) == 1 and "900.000" in old[0].read_text(encoding="utf-8")


def test_capture_store_writes_cu8_and_sigmf(tmp_path):
    store = R.CaptureStore(tmp_path, per_slot=2)
    burst = _burst(906.875, 1_765_244_100.25, power_db=-30.0)
    data = bytes(range(256)) * 10
    path = store.save(burst, data, 906_042_000, 2_400_000, 1_765_244_100.2)
    assert path.read_bytes() == data and path.name.endswith("_906.042M_2400k.cu8")
    assert "sig906.875" in path.name
    meta = json.loads(path.with_suffix(".sigmf-meta").read_text(encoding="utf-8"))
    assert meta["global"]["core:datatype"] == "cu8" and meta["global"]["core:dataset"] == path.name
    assert meta["captures"][0]["core:frequency"] == 906_042_000
    ann = meta["annotations"][0]
    assert ann["core:sample_start"] == 120_000  # 50 ms in
    assert ann["core:freq_lower_edge"] == pytest.approx(906.875e6 - 122_500)
    assert "Meshtastic LongFast" in ann["core:label"]
    # Per-slot cap: two per 25 kHz slot, then nothing.
    assert store.save(burst, data, 906_042_000, 2_400_000, 1_765_244_101.0) is not None
    assert not store.wants(burst) and store.save(burst, data, 906_042_000, 2_400_000, 1.0) is None
    assert store.wants(_burst(915.0, 1.0))


def test_capture_store_caps_disk_use(tmp_path):
    store = R.CaptureStore(tmp_path, max_bytes=25_000, per_slot=99)
    paths = []
    for i in range(5):
        paths.append(store.save(_burst(906.875 + i, 1_765_244_100.0 + i), bytes(10_000), 906e6, 2.4e6, 0.0))
        os.utime(paths[-1], (i, i))  # make the age order explicit
        store._prune()
    left = sorted(p.name for p in tmp_path.glob("*.cu8"))
    assert left == sorted(p.name for p in paths[-2:])
    assert len(list(tmp_path.glob("*.sigmf-meta"))) == 2
    assert R.CaptureStore(tmp_path, max_bytes=0).wants(_burst(906.875, 1.0)) is False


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


def test_worker_without_rtl_433_still_reports_signals(tmp_path):
    errors, signals = [], []
    worker = R.Rtl433Worker(lambda e: None, lambda *a: None, errors.append, on_signal=signals.append, exe="",
                            scan=False, sdr_factory=lambda: FakeSdr(burst=True),
                            captures=R.CaptureStore(tmp_path))
    _one_hop(worker)
    assert errors == [R.INSTALL_HINT]
    assert len(signals) == 1
    sig = signals[0]
    assert abs(sig["freq_mhz"] - 912.9) < 0.01
    assert sig["hop_hz"] == 912_600_000
    assert "_raw" not in sig
    # The raw capture holds the burst: detect it again from the file.
    data = open(sig["capture"], "rb").read()
    assert len(data) >= 2 * 2 * CHUNK
    from meshhunter.core.rtlsdr import cu8_to_iq

    iq = cu8_to_iq(data)
    det = R.BurstDetector(912_600_000, RATE)
    again = [b for k in range(0, len(iq), CHUNK) for b in det.feed(iq[k:k + CHUNK], 1.0 + k / RATE)]
    again += det.finish()
    assert any(abs(b["freq_mhz"] - 912.9) < 0.01 for b in again)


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
                            exe=str(fake), scan=False, sdr_factory=lambda: FakeSdr(burst=True),
                            captures=R.CaptureStore(tmp_path / "caps"))
    _one_hop(worker)
    assert len(events) == 1 and events[0]["freq"] == 912.9
    assert signals == []
    assert not list(tmp_path.glob("caps/*"))  # a decoded burst's raw samples aren't kept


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
