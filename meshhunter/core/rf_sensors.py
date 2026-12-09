"""RF sensor decoding on the RTL-SDR, through rtl_433.

The RF band's "Sensors" mode hands the dongle to rtl_433 (an external
program: https://github.com/merbanan/rtl_433), which decodes ~270 kinds of
ISM-band devices -- weather stations, utility meters, TPMS, doorbells,
security sensors. Decoding doesn't depend on frequency; what matters is
where the dongle is tuned, so Rtl433Worker hops between the centres where
those devices actually transmit, running one rtl_433 process per hop.
(Our own loop rather than rtl_433's -H, since its sample rate is global and
we want to know which frequency is live at any moment.)

The worker reads the dongle itself and pipes the raw samples into rtl_433
(-r cu8:-), so it also sees everything rtl_433 can't decode: BurstDetector
finds anything that rises above the noise floor (LoRa / Meshtastic,
frequency-hopping meters, unknown OOK/FSK gadgets), and bursts that no
decode accounts for are reported as undecoded signals with their frequency,
bandwidth, power and duration (SignalLog, rf_signals.csv). That works
without rtl_433 installed too. Besides the decode hops below it also
sweeps the rest of 902-928 MHz in short scan hops (SCAN_HOPS_33CM), since
the decode hops only cover ~911-918 MHz.

In 902-928 MHz (the default):
  912.6 MHz  Itron ERT meters (SCM, SCM+, IDM, NetIDM), Neptune R900 --
             these hop 910-920 MHz; 912.6 is rtlamr's usual centre
  915.0 MHz  US 915 weather/home sensors: Fine Offset / Ecowitt / Ambient
             Weather, LaCrosse TX141 / IT+ / View, F007TH, pool remotes
  916.6 MHz  Badger ORION water meters (916.45), Honeywell ActivLink (916.8)
Optional extras outside 33 cm (the 915 MHz antenna hears these less well):
  315 MHz US TPMS and keyfobs; 345 MHz Honeywell 5800 / 2Gig security;
  433.92 MHz AcuRite, Oregon, Bresser, LaCrosse 433, ThermoPro...

Not decodable this way: Davis Vantage (FHSS), Z-Wave, LoRaWAN, Meshtastic /
MeshCore, Sensus FlexNet and Landis+Gyr Gridstream -- these show up as
undecoded signals instead.

SensorLog keeps one row per device (model + id + channel) in
rf_sensors.csv, with where it was heard best, and appends every raw decode
to rf_sensors.jsonl.
"""

import csv
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone

try:  # GUI-only dependency; only BurstDetector needs it
    import numpy as np
except ImportError:  # pragma: no cover - terminal-only installs
    np = None

from .paths import RF_CAPTURES_DIR, RF_SENSORS_CSV_PATH, RF_SENSORS_RAW_PATH, RF_SIGNALS_CSV_PATH

# (centre Hz, sample rate, what's there)
HOPS_33CM = [
    (912_600_000, 2_400_000, "utility meters (Itron ERT, Neptune R900)"),
    (915_000_000, 2_400_000, "915 MHz weather/home sensors (Ecowitt, Ambient, LaCrosse)"),
    (916_600_000, 2_400_000, "Badger ORION meters, Honeywell ActivLink"),
]
EXTRA_HOPS = {
    "315": (315_000_000, 1_024_000, "315 MHz: US TPMS, keyfobs, garage remotes"),
    "345": (345_000_000, 1_024_000, "345 MHz: Honeywell 5800 / 2Gig security sensors"),
    "433": (433_920_000, 1_024_000, "433.92 MHz: AcuRite, Oregon, Bresser, LaCrosse 433, ThermoPro"),
}
DEFAULT_DWELL_S = 20
SCAN_DWELL_S = 4  # per scan hop: long enough for busy channels, short enough to keep decoding
BUSY_RETRY_S = 10
BAND_33CM = (902_000_000, 928_000_000)

SCAN_WHAT = "scanning 902–928 MHz for undecoded signals"


def _scan_hops(lo_hz, hi_hz, covered, sample_rate=2_400_000, usable=0.66):
    """Centres that fill the parts of lo_hz..hi_hz the `covered` hops don't
    see (each hop sees the middle `usable` fraction of its sample rate)."""
    seg = sample_rate * usable
    spans = sorted((c - r * usable / 2, c + r * usable / 2) for c, r, _ in covered)
    gaps, at = [], lo_hz
    for a, b in spans:
        if a > at:
            gaps.append((at, min(a, hi_hz)))
        at = max(at, b)
    if at < hi_hz:
        gaps.append((at, hi_hz))
    centres = []
    for a, b in gaps:
        if b <= a:
            continue
        n = math.ceil((b - a) / seg)
        step = (b - a) / n
        centres += [int(round(a + step * (k + 0.5), -3)) for k in range(n)]
    return [(c, sample_rate, SCAN_WHAT) for c in centres]


SCAN_HOPS_33CM = _scan_hops(*BAND_33CM, HOPS_33CM)

INSTALL_HINT = ("rtl_433 isn't installed. Install it (Debian/Ubuntu/Raspberry Pi OS: "
                "sudo apt install rtl-433 · macOS: brew install rtl_433 · Windows: "
                "the release zip from github.com/merbanan/rtl_433), or set rtl_433_path in config.json.")

CATEGORIES = (
    ("Meter", re.compile(r"ERT|SCM|IDM|R900|Neptune|Badger|ORION|Itron|Kamstrup|M-Bus|Meter", re.I)),
    ("TPMS", re.compile(r"TPMS|Schrader|Toyota|Ford|Citroen|Renault|Hyundai|Kia|PMV|Jansite|BMW|Porsche|"
                        r"Abarth|Elantra|Steelmate|TyreGuard|EezTire|Nissan|GM-", re.I)),
    ("Security", re.compile(r"Honeywell(?!-ActivLink)|2Gig|DSC|Interlogix|GE-|Jasco|Vivint|Ademco|"
                            r"Door|Window|Motion|Contact|Smoke|Alarm|Visonic|SimpliSafe", re.I)),
    ("Doorbell", re.compile(r"ActivLink|Doorbell|Chime", re.I)),
    ("Remote", re.compile(r"Remote|Keyfob|KeeLoq|HCS\d|Garage|Gate|Button|Switch|Intertechno|Nexa|Proove", re.I)),
    ("Leak", re.compile(r"Leak|Water-?Sensor|WH55|H5054|Govee-Water", re.I)),
    ("Weather", re.compile(r"Fineoffset|Fine-?Offset|Ecowitt|Ambient|LaCrosse|Acurite|Oregon|Bresser|TFA|"
                           r"Nexus|Rubicson|Cotech|Emax|Misol|Alecto|Ventus|ThermoPro|Inkbird|Govee|"
                           r"Weather|WS\d|WH\d|TX\d|Rain|Wind|Thermo|Hygro|Temp|Soil|Lightning|Pool|Grill", re.I)),
)

# Fields that describe the reception or the device, not a reading.
META_FIELDS = {
    "time", "model", "id", "channel", "subtype", "type", "protocol", "mic", "mod", "freq", "freq1", "freq2",
    "rssi", "snr", "noise", "hop_hz", "lat", "lon", "raw_msg", "message_type", "ert_type", "rbit", "sequence",
    "flags", "test",
}

UNITS = (
    ("_C", "°C"), ("_F", "°F"), ("_kPa", " kPa"), ("_PSI", " psi"), ("_bar", " bar"), ("_hPa", " hPa"),
    ("_inHg", " inHg"), ("_m_s", " m/s"), ("_km_h", " km/h"), ("_mi_h", " mph"), ("_mm", " mm"),
    ("_in", " in"), ("_deg", "°"), ("_lux", " lx"), ("_ppm", " ppm"), ("_V", " V"), ("_m", " m"),
    ("_km", " km"), ("_kWh", " kWh"), ("_W", " W"), ("_ug_m3", " µg/m³"),
)

CSV_FIELDS = ["key", "category", "model", "id", "channel", "first_seen", "last_seen", "count",
              "best_rssi", "last_rssi", "last_snr", "freq_mhz", "lat", "lon", "readings", "last_json"]


def hop_plan(extras=(), scan=False):
    """[(centre Hz, sample rate, description)]: the 33 cm hops, then (with
    scan) the hops that cover the rest of 902-928 MHz, then any chosen
    extras ("315", "345", "433"), in that order."""
    scan_hops = list(SCAN_HOPS_33CM) if scan else []
    return list(HOPS_33CM) + scan_hops + [EXTRA_HOPS[k] for k in ("315", "345", "433") if k in set(extras or ())]


def is_scan_hop(hop):
    return hop[2] == SCAN_WHAT


def classify(model):
    model = model or ""
    for name, pattern in CATEGORIES:
        if pattern.search(model):
            return name
    return "Other"


def device_key(event):
    parts = [str(event.get("model", "?")), str(event.get("id", "")), str(event.get("channel", ""))]
    return "|".join(parts)


def _fmt_value(value):
    if isinstance(value, float):
        return f"{value:.1f}" if abs(value) < 1000 else f"{value:.0f}"
    return str(value)


def readings(event):
    """The event's readings as short text: "21.4°C · 56% · bat ok · ...". """
    out = []
    for key, value in event.items():
        if key in META_FIELDS or value is None or isinstance(value, (dict, list)):
            continue
        if key == "battery_ok":
            out.append("bat ok" if value in (1, True, "1") else "bat LOW")
            continue
        if key == "humidity":
            out.append(f"{_fmt_value(value)}%")
            continue
        match = next(((suffix, unit) for suffix, unit in UNITS if key.endswith(suffix)), None)
        if match is not None:
            name = key[: -len(match[0])]
            label = "" if name in ("temperature", "pressure") else name.replace("_", " ") + " "
            out.append(f"{label}{_fmt_value(value)}{match[1]}")
        else:
            out.append(f"{key.replace('_', ' ')} {_fmt_value(value)}")
    return " · ".join(out)


def rtl_433_path(config=None):
    configured = (config or {}).get("rtl_433_path") or ""
    if configured or shutil.which("rtl_433"):
        return configured or shutil.which("rtl_433")
    # Homebrew's bin isn't on PATH for apps started outside a login shell.
    return next((p for p in ("/opt/homebrew/bin/rtl_433", "/usr/local/bin/rtl_433") if os.access(p, os.X_OK)), "")


# rtl_433 decoders that are off by default but worth running here, by name
# (decoder numbers differ between rtl_433 versions). Most off-by-default
# decoders are off because they false-trigger or duplicate another one
# (Neptune R900 BCD vs R900, Jeep vs Citroen TPMS); these are off only
# because they need a high sample rate, which we always have, or are
# vehicle remotes with real checksums. The 33 cm defaults already include
# Itron ERT SCM / SCM+ / IDM / NetIDM, Neptune R900 and Badger ORION.
EXTRA_DECODERS = {
    "33cm": (r"^EnOcean",),  # EnOcean ERP1: US 902.875 MHz (and EU 868.3)
    "315": (r"^Honda Car Key", r"^Ford Car Key", r"^Nissan TPMS"),
    "345": (r"^2GIG-KEY2E",),
    "433": (),
}

_DECODER_LINE = re.compile(r"^\s*\[(\d+)\](\*?)\s*(.+?)\s*$")
_capabilities = {}


def rtl_433_capabilities(exe):
    """What this rtl_433 build offers: {"decoders": {num: (name, off_by_default)},
    "autolevel": bool}. Asked once per executable; empty if it can't run."""
    if exe in _capabilities:
        return _capabilities[exe]
    caps = {"decoders": {}, "autolevel": False}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.run([exe, "-R", "help"], capture_output=True, text=True, timeout=10,
                             encoding="utf-8", errors="replace", creationflags=flags)
        for line in (out.stdout + out.stderr).splitlines():
            m = _DECODER_LINE.match(line)
            if m:
                caps["decoders"][int(m.group(1))] = (m.group(3), m.group(2) == "*")
        out = subprocess.run([exe, "-h"], capture_output=True, text=True, timeout=10,
                             encoding="utf-8", errors="replace", creationflags=flags)
        caps["autolevel"] = "autolevel" in out.stdout + out.stderr
    except (OSError, subprocess.SubprocessError):
        pass
    _capabilities[exe] = caps
    return caps


def band_of(freq_hz):
    mhz = freq_hz / 1e6
    if 900 <= mhz <= 930:
        return "33cm"
    return next((k for k, (f, _, _) in EXTRA_HOPS.items() if abs(f / 1e6 - mhz) < 3), "")


def extra_decoders(decoders, freq_hz):
    """[(num, name)] of off-by-default decoders to switch on at this hop."""
    patterns = [re.compile(p) for p in EXTRA_DECODERS.get(band_of(freq_hz), ())]
    return [(num, name) for num, (name, off) in sorted(decoders.items())
            if off and any(p.search(name) for p in patterns)]


def rtl_433_command(exe, freq_hz, sample_rate, caps=None):
    """rtl_433 decoding raw cu8 samples from its stdin (we own the dongle,
    see Rtl433Worker); it runs until stdin closes. caps (from
    rtl_433_capabilities) adds the useful off-by-default decoders for
    this band, keeping the defaults, and automatic level detection, which
    picks up weaker signals than the fixed default."""
    cmd = [exe, "-r", "cu8:-", "-f", str(int(freq_hz)), "-s", str(int(sample_rate)),
           "-F", "json", "-M", "level", "-M", "time:iso:utc", "-M", "protocol"]
    caps = caps or {}
    extra = extra_decoders(caps.get("decoders") or {}, freq_hz)
    if extra:
        # A negative -R first loads the default set; later -R n then add to
        # it (a bare -R n alone would run only decoder n).
        cmd += ["-R", f"-{extra[0][0]}"]
        for num, _ in extra:
            cmd += ["-R", str(num)]
    if caps.get("autolevel"):
        cmd += ["-Y", "autolevel"]
    return cmd


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _runs(mask, max_gap=2, min_len=2):
    """[(first, last)] index runs where mask is True, joining runs split by
    at most max_gap False entries and dropping runs shorter than min_len."""
    idx = np.flatnonzero(mask)
    if not len(idx):
        return []
    out, start, prev = [], idx[0], idx[0]
    for i in idx[1:]:
        if i - prev > max_gap + 1:
            out.append((start, prev))
            start = i
        prev = i
    out.append((start, prev))
    return [(int(a), int(b)) for a, b in out if b - a + 1 >= min_len]


class BurstDetector:
    """Finds transmissions in an IQ stream at one tuning: anything that
    rises threshold_db above a per-bin noise floor, whatever its modulation.

    feed(iq, t) takes a chunk of samples (t = wall-clock time at its end)
    and returns the bursts that ended in it, as dicts: time (ISO UTC start),
    freq_mhz (centre), bandwidth_khz, power_db (dBFS over the burst's
    bandwidth, the same scale as rtl_433's rssi), snr_db, duration_ms (time
    it was actually on), hop_hz, clipped (it runs off the edge of the view,
    so frequency and bandwidth are partial), flatness_db (mean over peak of
    its max-hold spectrum: near 0 for a LoRa chirp, well below for FSK/OOK;
    see core/signal_id). finish() returns whatever is
    still on.

    Each chunk is cut into ~group_s spectra; their max shows short bursts
    at full strength, their min tracks the floor. The floor follows the
    quiet level quickly and a steady carrier very slowly, so birdies and
    the DC spike fade into it instead of being reported forever. The outer
    edge_frac of the view is ignored: the dongle's filter rolls off there.
    """

    def __init__(self, center_hz, sample_rate, fft_size=1024, group_s=0.01, threshold_db=8.0, min_bins=2,
                 edge_frac=0.125, max_burst_s=5.0):
        self.center_hz = center_hz
        self.sample_rate = sample_rate
        self.fft_size = fft_size
        self.bin_hz = sample_rate / fft_size
        self.group = max(1, round(group_s * sample_rate / fft_size))
        self.threshold_db = threshold_db
        self.min_bins = min_bins
        self.k0 = int(fft_size * edge_frac)
        self.k1 = fft_size - self.k0
        self.max_burst_s = max_burst_s
        self.window = np.hanning(fft_size).astype(np.float32)
        self.norm = 10 * np.log10(np.sum(self.window) ** 2)
        self.enbw_db = 10 * np.log10(fft_size * np.sum(self.window ** 2) / np.sum(self.window) ** 2)
        self.floor = None
        self.active = []

    def _spectra(self, iq):
        n = len(iq) // self.fft_size
        if n == 0:
            return None
        iq = iq[: n * self.fft_size]
        blocks = (iq - iq.mean()).reshape(n, self.fft_size) * self.window
        p = np.fft.fftshift(np.abs(np.fft.fft(blocks, axis=1)) ** 2, axes=1)
        group = min(self.group, n)
        groups = n // group
        p = p[: groups * group].reshape(groups, group, self.fft_size).mean(axis=1)
        return 10 * np.log10(p + 1e-12) - self.norm

    def _hz(self, k):
        return self.center_hz + (k - self.fft_size / 2) * self.bin_hz

    def feed(self, iq, t):
        g = self._spectra(iq)
        if g is None:
            return []
        dur = len(iq) / self.sample_rate
        group_s = dur / len(g)
        quiet, peak = g.min(axis=0), g.max(axis=0)
        if self.floor is None:
            self.floor = quiet.copy()
        thr = self.threshold_db
        hot = peak - self.floor > thr
        hot[: self.k0] = False
        hot[self.k1:] = False
        found = []
        # Join pieces up to 25 kHz apart: 2-FSK shows as two peaks with a
        # dip between them, and is one signal.
        for a, b in _runs(hot, max_gap=max(2, round(25_000 / self.bin_hz)), min_len=self.min_bins):
            seg = g[:, a: b + 1]
            loudest = int(np.argmax(seg.max(axis=1)))
            power = 10 * np.log10(np.sum(10 ** (seg[loudest] / 10))) - self.enbw_db
            on = int(((seg - self.floor[a: b + 1]).max(axis=1) > thr).sum())
            held = 10 ** (peak[a: b + 1] / 10)  # max-hold: a chirp fills its band evenly
            found.append({
                "lo": self._hz(a) - self.bin_hz / 2, "hi": self._hz(b) + self.bin_hz / 2, "power": float(power),
                "snr": float((peak[a: b + 1] - self.floor[a: b + 1]).max()), "on_s": on * group_s,
                "clipped": a <= self.k0 or b >= self.k1 - 1,
                "flat": float(10 * np.log10(held.mean() / held.max())),
            })
        # Floor: down fast, up slowly, and very slowly under a signal.
        d = quiet - self.floor
        self.floor += np.where(d < 0, 0.3, np.where(d < thr, 0.05, 0.003)) * d

        matched, finished = [], []
        slack = 2 * self.bin_hz
        for f in found:
            hit = next((a for a in self.active if f["lo"] <= a["hi"] + slack and a["lo"] <= f["hi"] + slack), None)
            if hit is None:
                hit = {"lo": f["lo"], "hi": f["hi"], "power": f["power"], "snr": f["snr"], "on_s": 0.0,
                       "start": t - dur, "last": t, "clipped": False, "flat": f["flat"]}
                self.active.append(hit)
            else:
                if f["power"] > hit["power"]:
                    hit["flat"] = f["flat"]
                hit["lo"], hit["hi"] = min(hit["lo"], f["lo"]), max(hit["hi"], f["hi"])
                hit["power"], hit["snr"] = max(hit["power"], f["power"]), max(hit["snr"], f["snr"])
            hit["on_s"] += f["on_s"]
            hit["clipped"] = hit["clipped"] or f["clipped"]
            hit["last"] = t
            if hit not in matched:
                matched.append(hit)
        for a in list(self.active):
            if a not in matched or a["last"] - a["start"] >= self.max_burst_s:
                self.active.remove(a)
                finished.append(a)
        return [self._event(a) for a in finished]

    def finish(self):
        done, self.active = self.active, []
        return [self._event(a) for a in done]

    def _event(self, a):
        return {
            "time": _iso(a["start"]), "start_ts": a["start"], "end_ts": a["last"],
            "freq_mhz": round((a["lo"] + a["hi"]) / 2e6, 4), "bandwidth_khz": round((a["hi"] - a["lo"]) / 1e3, 1),
            "power_db": round(a["power"], 1), "snr_db": round(a["snr"], 1),
            "duration_ms": round(max(a["on_s"], 0.0) * 1000), "hop_hz": self.center_hz,
            "clipped": a["clipped"], "flatness_db": round(a["flat"], 1),
        }


def _guess_label(burst):
    from .signal_id import identify, slot_stats

    guesses = identify(slot_stats([burst]))
    return f"undecoded; maybe {guesses[0].name}" if guesses else "undecoded"


class CaptureStore:
    """Raw IQ of undecoded bursts, for later analysis: each capture is a
    .cu8 file (8-bit unsigned I/Q, what the dongle gives) plus a SigMF
    .sigmf-meta describing it. The file name carries the centre frequency
    and sample rate the way rtl_433 reads them, so `rtl_433 -r <file>`
    replays it (try -A to analyse the pulses); inspectrum, URH and SigMF
    tools open it too.

    Disk use is capped: past max_bytes the oldest captures go. And so a
    busy channel doesn't crowd out the rest, each 25 kHz slot keeps at most
    per_slot captures per session."""

    def __init__(self, directory=RF_CAPTURES_DIR, max_bytes=500 * 2**20, per_slot=3):
        self.directory = directory
        self.max_bytes = max_bytes
        self.per_slot = per_slot
        self._per_slot = {}
        self._lock = threading.Lock()

    def wants(self, burst):
        return self.max_bytes > 0 and self._per_slot.get(signal_key(burst), 0) < self.per_slot

    def save(self, burst, data, center_hz, sample_rate, capture_start_ts):
        """Writes one capture; returns the .cu8 path, or None."""
        if not data or not self.wants(burst):
            return None
        with self._lock:
            key = signal_key(burst)
            self._per_slot[key] = self._per_slot.get(key, 0) + 1
            stamp = datetime.fromtimestamp(burst["start_ts"], timezone.utc).strftime("%Y%m%dT%H%M%S")
            stamp += f"{burst['start_ts'] % 1:.3f}"[1:].replace(".", "_")
            base = f"{stamp}Z_sig{burst['freq_mhz']:.3f}_{center_hz / 1e6:.3f}M_{sample_rate / 1e3:.0f}k"
            path = self.directory / f"{base}.cu8"
            half = burst["bandwidth_khz"] * 500
            meta = {
                "global": {
                    "core:datatype": "cu8", "core:sample_rate": sample_rate, "core:version": "1.0.0",
                    "core:dataset": path.name, "core:recorder": "MeshHunter",
                    "core:description": "Undecoded burst captured by MeshHunter's RTL-SDR Sensors mode",
                },
                "captures": [{"core:sample_start": 0, "core:frequency": center_hz,
                              "core:datetime": datetime.fromtimestamp(capture_start_ts, timezone.utc)
                              .strftime("%Y-%m-%dT%H:%M:%S.%fZ")}],
                "annotations": [{
                    "core:sample_start": max(0, round((burst["start_ts"] - capture_start_ts) * sample_rate)),
                    "core:sample_count": round(max(burst["end_ts"] - burst["start_ts"], 0) * sample_rate),
                    "core:freq_lower_edge": burst["freq_mhz"] * 1e6 - half,
                    "core:freq_upper_edge": burst["freq_mhz"] * 1e6 + half,
                    "core:label": _guess_label(burst),
                    "meshhunter:power_db": burst.get("power_db"), "meshhunter:snr_db": burst.get("snr_db"),
                    "meshhunter:duration_ms": burst.get("duration_ms"),
                    "meshhunter:flatness_db": burst.get("flatness_db"),
                }],
            }
            if burst.get("lat") is not None:
                meta["captures"][0]["core:geolocation"] = {"type": "Point",
                                                           "coordinates": [burst["lon"], burst["lat"]]}
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.with_suffix(".sigmf-meta").write_text(json.dumps(meta, indent=1), encoding="utf-8")
            except OSError:
                return None
            self._prune()
            return path

    def _prune(self):
        try:
            files = sorted(self.directory.glob("*.cu8"), key=lambda p: p.stat().st_mtime)
            total = sum(p.stat().st_size for p in files)
            while files and total > self.max_bytes:
                old = files.pop(0)
                total -= old.stat().st_size
                old.unlink(missing_ok=True)
                old.with_suffix(".sigmf-meta").unlink(missing_ok=True)
        except OSError:
            pass


class Rtl433Worker(threading.Thread):
    """Hops the RTL-SDR across hop_plan(extras, scan), dwell_s per decode
    hop and SCAN_DWELL_S per scan hop. It reads the dongle itself: every
    chunk goes both to an rtl_433 process for decoding (if installed) and
    to a BurstDetector, and bursts no decode accounts for are reported as
    undecoded signals.

    Callbacks run on worker threads: on_event(dict) per decode (with
    hop_hz, time and the GPS fix added), on_signal(dict) per undecoded
    burst (see BurstDetector, plus the GPS fix), on_hop(freq_hz,
    sample_rate, dwell_s, description) as each hop starts, on_error(text)
    for problems (it keeps retrying; without rtl_433 it reports
    INSTALL_HINT once and carries on detecting).

    With a CaptureStore, an undecoded burst's raw samples are saved too
    (the chunks it spans, up to CAPTURE_MAX_S) and its path is in the
    burst's "capture"."""

    CHUNK_SAMPLES = 131_072  # ~55 ms at 2.4 MS/s per read
    SETTLE_SAMPLES = 32_768  # dropped after each retune while the PLL settles
    HOLD_S = 1.5  # a burst waits this long for rtl_433 to claim it before it's "undecoded"
    CLAIM_MHZ = 0.15  # a decode claims bursts this close to its reported frequency
    CAPTURE_MAX_S = 2.0  # longest raw capture of one burst (the dongle gives ~4.8 MB/s)

    def __init__(self, on_event, on_hop, on_error, *, on_signal=None, extras=(), scan=True,
                 dwell_s=DEFAULT_DWELL_S, gain_db=None, gps_state=None, exe=None, sdr_factory=None,
                 captures=None):
        super().__init__(daemon=True, name="rtl_433")
        self.on_event, self.on_hop, self.on_error = on_event, on_hop, on_error
        self.on_signal = on_signal or (lambda s: None)
        self.extras = list(extras)  # read at each hop, so changes apply at the next one
        self.scan = scan  # likewise
        self.dwell_s = max(5, int(dwell_s or DEFAULT_DWELL_S))
        self.gain_db = gain_db
        self.gps_state = gps_state
        self.exe = exe if exe is not None else rtl_433_path()
        self._sdr_factory = sdr_factory
        self.captures = captures  # CaptureStore, or None not to keep raw samples
        self._stop = threading.Event()
        self._proc = None
        self._lock = threading.Lock()
        self._rate = None
        self._pending = []  # bursts waiting out HOLD_S
        self._decodes = []  # (monotonic-free wall time, freq MHz or None) of recent decodes

    def stop(self):
        self._stop.set()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()

    def join(self, timeout=None):
        super().join(timeout)
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.kill()

    def _open_sdr(self):
        if self._sdr_factory is not None:
            return self._sdr_factory()
        from .rtlsdr import RtlSdr

        return RtlSdr()

    def run(self):
        if not self.exe:
            self.on_error(INSTALL_HINT)
        sdr = None
        index = 0
        try:
            while not self._stop.is_set():
                if sdr is None:
                    try:
                        sdr = self._open_sdr()
                    except Exception as exc:
                        self.on_error(f"RTL-SDR busy ({exc}); retrying in {BUSY_RETRY_S} s")
                        self._stop.wait(BUSY_RETRY_S)
                        continue
                    self._rate = None
                plan = hop_plan(self.extras, self.scan)
                hop = plan[index % len(plan)]
                index += 1
                freq, rate, what = hop
                if len(plan) == 1:
                    dwell = max(self.dwell_s, 300)  # a single hop just stays put
                else:
                    dwell = SCAN_DWELL_S if is_scan_hop(hop) else self.dwell_s
                self.on_hop(freq, rate, dwell, what)
                try:
                    self._run_hop(sdr, freq, rate, dwell)
                except Exception as exc:
                    try:
                        sdr.close()
                    except Exception:
                        pass
                    sdr = None
                    self.on_error(f"RTL-SDR dropped out ({exc}); retrying in {BUSY_RETRY_S} s")
                    self._stop.wait(BUSY_RETRY_S)
        finally:
            if sdr is not None:
                sdr.close()

    def _start_decoder(self, freq, rate):
        if not self.exe:
            return None
        try:
            # UTF-8 explicitly: Windows would otherwise decode with the ANSI
            # code page. No console window for it there either.
            cmd = rtl_433_command(self.exe, freq, rate, rtl_433_capabilities(self.exe))
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    encoding="utf-8", errors="replace", bufsize=1,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            self.on_error(f"couldn't start rtl_433: {exc}")
            return None
        with self._lock:
            self._proc = proc
        return proc

    def _read_decodes(self, proc, freq, rate):
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or "model" not in event:
                continue
            now = time.time()
            event["hop_hz"] = freq
            # Fed from a pipe, rtl_433's own clock is the sample position.
            event["time"] = _iso(now)
            mhz = event.get("freq")
            if not isinstance(mhz, (int, float)) or abs(mhz * 1e6 - freq) > rate / 2:
                event.pop("freq", None)
                mhz = None
            fix = getattr(self.gps_state, "fix", None)
            if fix:
                event["lat"], event["lon"] = fix
            with self._lock:
                self._decodes.append((now, mhz))
            self.on_event(event)

    def _run_hop(self, sdr, freq, rate, dwell):
        from .rtlsdr import cu8_to_iq

        if rate != self._rate:
            sdr.configure(freq, rate, self.gain_db)
            self._rate = rate
        else:
            sdr.tune(freq)
        sdr.read_bytes(self.SETTLE_SAMPLES)
        detector = BurstDetector(freq, rate)
        # With the 33 cm scan on, neighbouring hops overlap: a burst cut off
        # at the edge of this view is seen whole by the next one.
        overlapped = self.scan and BAND_33CM[0] <= freq <= BAND_33CM[1]

        def keep(burst):
            return not (overlapped and burst["clipped"])

        proc = self._start_decoder(freq, rate)
        reader = None
        if proc is not None:
            reader = threading.Thread(target=self._read_decodes, args=(proc, freq, rate), daemon=True)
            reader.start()
        end = time.monotonic() + dwell
        ring = deque()  # (start ts, end ts, bytes): recent chunks, for raw captures
        keep_s = self.CAPTURE_MAX_S + 0.5

        def grab(bursts):
            """Attach the raw chunks each burst spans (only while captures
            are wanted for it; dropped again if a decode claims it)."""
            for b in bursts:
                if self.captures is None or not self.captures.wants(b):
                    continue
                lo = max(b["start_ts"], b["end_ts"] - self.CAPTURE_MAX_S) - 1e-3
                parts = [(t0, d) for t0, t1, d in ring if t1 > lo and t0 < b["end_ts"] + 1e-3]
                if parts:
                    b["_raw"] = (parts[0][0], b"".join(d for _, d in parts), freq, rate)
            return bursts

        try:
            while not self._stop.is_set() and time.monotonic() < end:
                data = sdr.read_bytes(self.CHUNK_SAMPLES)
                now = time.time()
                if proc is not None:
                    try:
                        proc.stdin.buffer.write(data)
                    except (OSError, ValueError):
                        proc = None  # rtl_433 died; keep detecting
                if self.captures is not None:
                    ring.append((now - len(data) / 2 / rate, now, data))
                    while ring and ring[0][1] < now - keep_s:
                        ring.popleft()
                bursts = grab([b for b in detector.feed(cu8_to_iq(data), now) if keep(b)])
                with self._lock:
                    self._pending += bursts
                self._flush(time.time() - self.HOLD_S)
        finally:
            finished = grab([b for b in detector.finish() if keep(b)])
            with self._lock:
                self._pending += finished
                running = self._proc
            if running is not None:
                try:
                    running.stdin.close()
                except (OSError, ValueError):
                    pass
                try:
                    running.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    running.kill()
                if reader is not None:
                    reader.join(timeout=2)
                with self._lock:
                    self._proc = None
            self._flush(None)

    def _flush(self, before):
        """Report pending bursts that ended before `before` (all if None),
        dropping the ones a decode accounts for."""
        with self._lock:
            ready = [b for b in self._pending if before is None or b["end_ts"] < before]
            if not ready:
                return
            self._pending = [b for b in self._pending if b not in ready]
            cutoff = time.time() - 10
            self._decodes = [d for d in self._decodes if d[0] >= cutoff]
            decodes = list(self._decodes)
        fix = getattr(self.gps_state, "fix", None)
        for burst in ready:
            claimed = any(burst["start_ts"] - 1.0 <= t <= burst["end_ts"] + self.HOLD_S
                          and (mhz is None or abs(mhz - burst["freq_mhz"]) <= self.CLAIM_MHZ)
                          for t, mhz in decodes)
            raw = burst.pop("_raw", None)
            if claimed:
                continue
            if fix:
                burst["lat"], burst["lon"] = fix
            if raw is not None and self.captures is not None:
                start, data, center, rate = raw
                path = self.captures.save(burst, data, center, rate, start)
                if path is not None:
                    burst["capture"] = str(path)
            self.on_signal(burst)


class SensorLog:
    """One row per device: what it is, when and how well it was heard, its
    latest readings and where the signal was strongest. Persists to
    rf_sensors.csv (rewritten at most every SAVE_EVERY_S) and appends
    every raw decode to rf_sensors.jsonl."""

    SAVE_EVERY_S = 10

    def __init__(self, csv_path=RF_SENSORS_CSV_PATH, raw_path=RF_SENSORS_RAW_PATH):
        self.csv_path = csv_path
        self.raw_path = raw_path
        self.rows = {}
        self.session_keys = set()  # devices heard this session
        self._dirty = False
        self._saved_at = 0.0
        self.load()

    def load(self):
        self.rows = {}
        try:
            with self.csv_path.open(newline="", encoding="utf-8", errors="replace") as f:
                for row in csv.DictReader(f):
                    if row.get("key"):
                        self.rows[row["key"]] = row
        except (OSError, csv.Error):
            pass

    def add(self, event):
        """Record one decode; returns its (updated) row."""
        key = device_key(event)
        now = event.get("time") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        rssi = event.get("rssi")
        freq = event.get("freq") or (event.get("hop_hz") or 0) / 1e6
        row = self.rows.get(key)
        if row is None:
            row = {f: "" for f in CSV_FIELDS}
            row.update(key=key, model=str(event.get("model", "")), id=str(event.get("id", "")),
                       channel=str(event.get("channel", "")), first_seen=now, count="0")
            self.rows[key] = row
        row["category"] = classify(row["model"])
        row["last_seen"] = now
        row["count"] = str(int(row.get("count") or 0) + 1)
        row["last_rssi"] = "" if rssi is None else f"{rssi:.1f}"
        row["last_snr"] = "" if event.get("snr") is None else f"{event['snr']:.1f}"
        row["freq_mhz"] = f"{freq:.3f}" if freq else row.get("freq_mhz", "")
        text = readings(event)
        if text:
            row["readings"] = text
        row["last_json"] = json.dumps(event, separators=(",", ":"))
        best = row.get("best_rssi")
        if rssi is not None and (best in ("", None) or rssi > float(best)):
            row["best_rssi"] = f"{rssi:.1f}"
            if event.get("lat") is not None:
                row["lat"], row["lon"] = f"{event['lat']:.6f}", f"{event['lon']:.6f}"
        elif not row.get("lat") and event.get("lat") is not None:
            row["lat"], row["lon"] = f"{event['lat']:.6f}", f"{event['lon']:.6f}"
        self.session_keys.add(key)
        self._dirty = True
        self._append_raw(event)
        if time.monotonic() - self._saved_at >= self.SAVE_EVERY_S:
            self.save()
        return row

    def _append_raw(self, event):
        try:
            self.raw_path.parent.mkdir(parents=True, exist_ok=True)
            with self.raw_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, separators=(",", ":")) + "\n")
        except OSError:
            pass

    def save(self):
        self._saved_at = time.monotonic()
        if not self._dirty:
            return
        try:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.csv_path.with_suffix(".csv.tmp")
            with tmp.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
                writer.writeheader()
                for row in sorted(self.rows.values(), key=lambda r: r.get("last_seen", ""), reverse=True):
                    writer.writerow(row)
            tmp.replace(self.csv_path)
            self._dirty = False
        except OSError:
            pass


SIGNAL_FIELDS = ["time", "freq_mhz", "bandwidth_khz", "power_db", "snr_db", "duration_ms", "flatness_db",
                 "hop_mhz", "likely", "lat", "lon", "capture"]


def signal_key(burst, grid_mhz=0.025):
    """Bursts within the same 25 kHz slot share a table row."""
    return f"signal|{round(burst['freq_mhz'] / grid_mhz) * grid_mhz:.3f}"


def _similar(a, b):
    """Could two bursts on different frequencies be the same hopping device?"""
    def ratio(x, y):
        return max(x, y) / max(min(x, y), 1e-6)

    return (abs(a["freq_mhz"] - b["freq_mhz"]) <= 15 and ratio(a["bandwidth_khz"], b["bandwidth_khz"]) <= 1.6
            and ratio(max(a["duration_ms"], 5), max(b["duration_ms"], 5)) <= 2.5)


class SignalLog:
    """Undecoded bursts: appends every one to rf_signals.csv and keeps one
    row per frequency slot for this session, shaped like a SensorLog row
    (category "Signal") so the Sensors table can show it alongside the
    decoded devices. Each row carries best guesses at what's transmitting
    (core/signal_id), from the slot's typical bandwidth, burst length,
    repeat interval and spectrum shape, and whether similar bursts are
    hopping across nearby frequencies."""

    KEEP_PER_SLOT = 30
    HOP_WINDOW_S = 60

    def __init__(self, csv_path=RF_SIGNALS_CSV_PATH):
        self.csv_path = csv_path
        self.rows = {}
        self._bursts = {}  # key -> recent bursts in that slot
        self._recent = []  # (key, burst) across all slots, last HOP_WINDOW_S
        self._fields = None

    def _hop_slots(self, key, burst):
        now = burst.get("end_ts") or burst.get("start_ts")
        if now is not None:
            self._recent = [(k, b) for k, b in self._recent
                            if b.get("end_ts") is None or now - b["end_ts"] <= self.HOP_WINDOW_S]
        self._recent.append((key, burst))
        return len({k for k, b in self._recent if _similar(b, burst)})

    def add(self, burst):
        """Record one burst; returns (row, is_new)."""
        from .signal_id import identify, slot_stats, summarize

        key = signal_key(burst)
        row = self.rows.get(key)
        is_new = row is None
        if is_new:
            row = {f: "" for f in CSV_FIELDS}
            row.update(key=key, category="Signal", model="Undecoded signal", first_seen=burst["time"], count="0",
                       hop_slots=0)
            self.rows[key] = row
        recent = self._bursts.setdefault(key, [])
        recent.append(burst)
        del recent[: -self.KEEP_PER_SLOT]
        row["hop_slots"] = max(row["hop_slots"], self._hop_slots(key, burst))
        stats = slot_stats(recent, row["hop_slots"])
        guesses = identify(stats)
        row["guesses"] = guesses
        row["likely"] = summarize(guesses)
        top = guesses[0] if guesses else None
        row["model"] = f"{top.name}?" if top is not None else "Unknown signal"
        row["last_seen"] = burst["time"]
        row["count"] = str(int(row["count"]) + 1)
        row["freq_mhz"] = f"{stats['freq_mhz']:.3f}"
        row["last_rssi"] = f"{burst['power_db']:.1f}"
        row["last_snr"] = f"{burst['snr_db']:.1f}"
        best = row.get("best_rssi")
        if best in ("", None) or burst["power_db"] > float(best):
            row["best_rssi"] = f"{burst['power_db']:.1f}"
            if burst.get("lat") is not None:
                row["lat"], row["lon"] = f"{burst['lat']:.6f}", f"{burst['lon']:.6f}"
        edge = " (at edge of view)" if burst.get("clipped") else ""
        parts = [f"{stats['bandwidth_khz']:.0f} kHz wide{edge}", f"{stats['duration_ms']:.0f} ms"]
        if stats.get("interval_s"):
            parts.append(f"every ~{stats['interval_s']:.0f} s")
        if row["hop_slots"] >= 4:
            parts.append(f"hopping ({row['hop_slots']} ch)")
        if top is not None:
            parts.append(f"{top.confidence}: {top.name}")
            if len(guesses) > 1:
                parts.append("or " + ", ".join(g.name for g in guesses[1:]))
        else:
            parts.append("not decoded")
        row["readings"] = " · ".join(parts)
        if burst.get("capture"):
            row["capture"] = burst["capture"]
            row["captures"] = row.get("captures", 0) + 1
        row["last_json"] = json.dumps({k: v for k, v in burst.items() if not k.endswith("_ts") and k != "clipped"},
                                      separators=(",", ":"))
        self._append({**burst, "likely": top.name if top is not None else ""})
        return row, is_new

    def _append(self, burst):
        try:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            if self._fields is None:
                self._fields = SIGNAL_FIELDS
                # An older file with other columns is set aside, not mixed in.
                try:
                    with self.csv_path.open(newline="", encoding="utf-8", errors="replace") as f:
                        header = next(csv.reader(f), None)
                    if header != SIGNAL_FIELDS:
                        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                        self.csv_path.replace(self.csv_path.with_name(f"{self.csv_path.stem}-{stamp}.csv"))
                except OSError:
                    pass
            new_file = not self.csv_path.exists()
            with self.csv_path.open("a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=SIGNAL_FIELDS, extrasaction="ignore")
                if new_file:
                    writer.writeheader()
                writer.writerow({**burst, "hop_mhz": f"{burst.get('hop_hz', 0) / 1e6:.3f}"})
        except OSError:
            pass
