"""Best guesses at what an undecoded signal is.

Sensors mode (core/rf_sensors.py) lists bursts that rtl_433 couldn't
decode, with what BurstDetector measured: frequency, bandwidth, how long
each burst was on, and how flat its spectrum is. SignalLog adds what the
session shows: how often a slot repeats, and whether similar bursts turn
up on many nearby frequencies (frequency hopping). identify() scores
those against the known signatures below and returns the likely
transmitters, best first, each with the reasons it fits.

These are guesses from the outside of a signal, not decodes. A frequency
on a known channel grid, the right bandwidth and a plausible burst
length together are a strong hint; any one alone is weak. Signatures are
US 902-928 MHz unless noted, plus the 315 / 345 / 433 MHz extras.
Add signatures freely: see SIGNATURES and Signature's fields.
"""

import math
from dataclasses import dataclass, field
from statistics import median

from .sniffer_profiles import BUILTIN_PROFILES, MESHCORE, MESHTASTIC

# A burst "looks like LoRa" when its max-hold spectrum is this flat (mean
# over the band vs. its peak, dB): a chirp sweeps the whole channel evenly,
# while FSK / OOK piles its power into one or two narrow peaks.
FLAT_DB = -4.5
PEAKY_DB = -7.0
# Flatness means nothing for a signal only a few FFT bins wide.
FLAT_MIN_KHZ = 40

LIKELY = 0.75
POSSIBLE = 0.5


@dataclass(frozen=True)
class Signature:
    name: str
    kind: str  # "mesh", "lorawan", "meter", "sensor", "iot", "rfid", "voice", "wifi", "remote", "generic"
    # Where it transmits: (lo, hi) MHz ranges, and optionally a channel grid
    # inside them (first centre MHz, spacing MHz, count) that a match must sit on.
    ranges: tuple
    grid: tuple = None
    grid_tol_khz: float = 15
    # Expected measurement ranges. Bandwidth is as BurstDetector sees it
    # (it reads a little narrow on weak signals); duration is per burst.
    bw_khz: tuple = (1, 2000)
    dur_ms: tuple = (1, 10_000)
    interval_s: tuple = None  # typical repeat interval on one frequency
    hops: bool = None  # True: frequency hopping; False: stays on one frequency
    lora: bool = None  # True: chirp (flat spectrum); False: FSK/OOK/narrow
    # How specific a match is. An exact channel of a known network beats
    # "something in the ISM band".
    weight: float = 1.0
    note: str = ""
    extra_reasons: tuple = field(default=())


@dataclass
class Guess:
    name: str
    kind: str
    score: float
    reasons: list

    @property
    def confidence(self):
        return "likely" if self.score >= LIKELY else "possible" if self.score >= POSSIBLE else "unlikely"


def lora_airtime_ms(sf, bw_khz, payload_bytes, cr=5, preamble=16):
    """Time on air of one LoRa packet (Semtech AN1200.13), explicit header,
    CRC on. cr is 5..8 for 4/5..4/8."""
    sym = (2 ** sf) / bw_khz
    de = 1 if sym > 16 else 0
    n = 8 + max(math.ceil((8 * payload_bytes - 4 * sf + 28 + 16) / (4 * (sf - 2 * de))) * cr, 0)
    return (preamble + 4.25 + n) * sym


def _lora_dur(sf, bw_khz, preamble=16, cr=5):
    """Burst length range for LoRa packets of 10-237 bytes."""
    return (0.8 * lora_airtime_ms(sf, bw_khz, 10, cr, preamble), 1.1 * lora_airtime_ms(sf, bw_khz, 237, cr, preamble))


def _mesh_signatures():
    out = []
    for p in BUILTIN_PROFILES:
        if p.family not in (MESHCORE, MESHTASTIC):
            continue
        preamble = 16 if p.family == MESHTASTIC else 8
        out.append(Signature(
            name=f"{p.name} (default {p.freq:g} MHz)", kind="mesh", ranges=((p.freq - 0.01, p.freq + 0.01),),
            grid=(p.freq, 1, 1), grid_tol_khz=max(15, p.bw * 0.12),
            bw_khz=(p.bw * 0.6, p.bw * 1.25), dur_ms=_lora_dur(p.sf, p.bw, preamble, p.cr),
            hops=False, lora=True, weight=1.0,
            note=f"LoRa BW{p.bw:g} SF{p.sf}",
        ))
    # Meshtastic with a custom channel name lands on another slot of the
    # same grid (902 MHz + bw/2 + n * bw).
    for bw, sfs in ((250, (7, 11)), (125, (11, 12)), (500, (7, 7))):
        count = int(26_000 / bw)
        lo = _lora_dur(sfs[0], bw, 16)[0]
        hi = _lora_dur(sfs[1], bw, 16)[1]
        out.append(Signature(
            name=f"Meshtastic, {bw} kHz preset on a custom channel", kind="mesh", ranges=((902.0, 928.0),),
            grid=(902.0 + bw / 2000, bw / 1000, count), grid_tol_khz=max(15, bw * 0.12),
            bw_khz=(bw * 0.6, bw * 1.25), dur_ms=(lo, hi), hops=False, lora=True, weight=0.8,
            note="LoRa on the Meshtastic US channel grid",
        ))
    return out


SIGNATURES = _mesh_signatures() + [
    # ---- LoRaWAN US915 (Helium, IoT sensors). Uplinks pick a channel at
    # random per packet, so a device shows up on several of them.
    Signature("LoRaWAN uplink, 125 kHz (Helium / IoT sensor)", "lorawan", ((902.2, 915.0),),
              grid=(902.3, 0.2, 64), grid_tol_khz=12, bw_khz=(70, 160), dur_ms=(25, 420),
              interval_s=(10, 3600), lora=True, weight=0.95,
              note="channels 902.3 + 0.2n MHz; Helium uses 903.9-905.3"),
    Signature("LoRaWAN uplink, 500 kHz", "lorawan", ((902.7, 915.0),), grid=(903.0, 1.6, 8), grid_tol_khz=25,
              bw_khz=(300, 620), dur_ms=(5, 420), lora=True, weight=0.8, note="rare: data rate DR4 only"),
    Signature("LoRaWAN gateway downlink", "lorawan", ((923.0, 927.8),), grid=(923.3, 0.6, 8), grid_tol_khz=25,
              bw_khz=(300, 620), dur_ms=(5, 420), lora=True, weight=0.95, note="gateway replies, 500 kHz"),
    # ---- Z-Wave (home automation).
    Signature("Z-Wave (908.42 MHz)", "iot", ((908.35, 908.5),), bw_khz=(15, 150), dur_ms=(1, 60), hops=False,
              lora=False, weight=1.0, note="9.6 / 40 kbps FSK"),
    Signature("Z-Wave (916 MHz)", "iot", ((915.93, 916.07),), bw_khz=(30, 250), dur_ms=(1, 40), hops=False,
              lora=False, weight=1.0, note="100 kbps GFSK"),
    Signature("Z-Wave Long Range", "iot", ((911.85, 912.15), (919.85, 920.15)), bw_khz=(100, 450),
              dur_ms=(1, 60), hops=False, weight=0.9, note="912 / 920 MHz, 100 kbps O-QPSK"),
    # ---- Sensors rtl_433 usually decodes (a burst too weak or cut short
    # to decode still lands here).
    Signature("915 MHz weather / home sensor (Ecowitt, Ambient, LaCrosse)", "sensor", ((914.6, 915.4),),
              bw_khz=(5, 160), dur_ms=(3, 200), interval_s=(10, 75), hops=False, lora=False, weight=0.9,
              note="FSK, repeats every 16-60 s"),
    Signature("Honeywell ActivLink doorbell / sensor", "sensor", ((916.7, 916.9),), bw_khz=(5, 160),
              dur_ms=(3, 200), hops=False, lora=False, weight=0.9),
    Signature("Badger ORION water meter", "meter", ((916.35, 916.55),), bw_khz=(5, 160), dur_ms=(3, 100),
              lora=False, weight=0.85),
    # ---- Utility meters and other frequency hoppers.
    Signature("Itron ERT / Neptune R900 utility meter", "meter", ((909.5, 920.5),), bw_khz=(5, 160),
              dur_ms=(1, 60), hops=True, lora=False, weight=0.8,
              note="short FSK/OOK bursts hopping across 910-920 MHz"),
    Signature("Smart-meter mesh (Itron OpenWay / Landis+Gyr Gridstream)", "meter", ((902.0, 928.0),),
              bw_khz=(40, 450), dur_ms=(3, 250), hops=True, lora=False, weight=0.7,
              note="FHSS mesh: frequent bursts all over the band"),
    Signature("Davis Vantage weather station", "sensor", ((902.0, 928.0),), bw_khz=(5, 100), dur_ms=(2, 15),
              hops=True, lora=False, weight=0.6, note="hops 51 channels, one packet every 2.5 s"),
    Signature("UHF RFID reader (toll tags, inventory)", "rfid", ((902.5, 927.5),), grid=(902.75, 0.5, 50),
              grid_tol_khz=60, bw_khz=(3, 350), dur_ms=(60, 420), hops=True, weight=0.7,
              note="carrier hopping 500 kHz channels, up to 400 ms each"),
    Signature("Wi-Fi HaLow (802.11ah)", "wifi", ((902.0, 928.0),), bw_khz=(800, 2200), dur_ms=(0.2, 30),
              weight=0.8, note="1 / 2 MHz OFDM channels"),
    Signature("Sigfox (US)", "iot", ((902.1, 902.3),), bw_khz=(1, 8), dur_ms=(150, 2500), hops=False,
              lora=False, weight=0.85, note="ultra-narrowband uplink at 902.2 MHz"),
    Signature("Narrowband FM voice (33 cm ham, analog cordless phone, baby monitor)", "voice", ((902.0, 928.0),),
              bw_khz=(5, 30), dur_ms=(800, 60_000), hops=False, lora=False, weight=0.7,
              note="continuous carrier for seconds at a time"),
    # ---- Generic fallbacks.
    Signature("LoRa device (unknown network)", "generic", ((902.0, 928.0), (433.05, 434.8)), bw_khz=(55, 560),
              dur_ms=(5, 6000), lora=True, weight=0.6),
    Signature("Frequency-hopping device", "generic", ((902.0, 928.0),), hops=True, weight=0.55),
    # ---- Outside 33 cm (Bands ▾ extras).
    Signature("433 MHz remote / weather sensor (OOK/FSK)", "remote", ((433.0, 434.85),), bw_khz=(3, 250),
              dur_ms=(3, 1500), lora=False, weight=0.85),
    Signature("315 MHz tire-pressure sensor", "remote", ((314.7, 315.3),), bw_khz=(3, 150), dur_ms=(3, 40),
              lora=False, weight=0.85),
    Signature("315 MHz key fob / garage remote", "remote", ((314.7, 315.3),), bw_khz=(3, 250), dur_ms=(20, 1500),
              lora=False, weight=0.8),
    Signature("345 MHz security sensor (Honeywell 5800, 2Gig)", "remote", ((344.7, 345.3),), bw_khz=(3, 200),
              dur_ms=(3, 400), lora=False, weight=0.9),
]


def _fit(x, lo, hi):
    """1 inside lo..hi, falling to 0 at 3x outside it (log scale)."""
    if x is None:
        return None
    x = max(x, 1e-6)
    if lo <= x <= hi:
        return 1.0
    edge = lo if x < lo else hi
    return max(0.0, 1 - abs(math.log(x / edge)) / math.log(3))


def _freq_score(sig, f):
    """(score, reason) for a frequency in MHz, or (0, None) if it's out of range."""
    if not any(lo <= f <= hi for lo, hi in sig.ranges):
        return 0.0, None
    if sig.grid is None:
        return 1.0, None
    first, step, count = sig.grid
    n = min(max(round((f - first) / step), 0), count - 1)
    centre = first + n * step
    off_khz = abs(f - centre) * 1000
    tol = sig.grid_tol_khz
    score = 1.0 if off_khz <= tol else max(0.0, 1 - (off_khz - tol) / (2 * tol))
    if score == 0:
        return 0.0, None
    mhz = f"{centre:.4f}".rstrip("0").rstrip(".")
    return score, f"on the {mhz} MHz channel" if count > 1 else f"right on {mhz} MHz"


def identify(stats, limit=3, floor=POSSIBLE):
    """Likely transmitters for one signal, best first: a list of Guess.

    stats: freq_mhz, bandwidth_khz and duration_ms (typical values for the
    slot), and optionally interval_s (median gap between its bursts),
    hop_slots (how many nearby frequencies carried similar bursts at the
    same time) and flatness_db (see FLAT_DB)."""
    f = stats.get("freq_mhz")
    if f is None:
        return []
    bw, dur = stats.get("bandwidth_khz"), stats.get("duration_ms")
    interval = stats.get("interval_s")
    hop_slots = stats.get("hop_slots") or 0
    flat = stats.get("flatness_db")
    hopping = hop_slots >= 4
    chirpy = None
    if flat is not None and bw is not None and bw >= FLAT_MIN_KHZ:
        chirpy = True if flat >= FLAT_DB else False if flat <= PEAKY_DB else None

    guesses = []
    for sig in SIGNATURES:
        fs, freason = _freq_score(sig, f)
        if fs == 0:
            continue
        parts = [(fs, 3.0)]
        reasons = [freason] if freason else []
        b = _fit(bw, *sig.bw_khz)
        if b is not None:
            parts.append((b, 2.0))
            if b == 1 and sig.bw_khz != (1, 2000):
                reasons.append(f"{bw:.0f} kHz wide")
        d = _fit(dur, *sig.dur_ms)
        if d is not None:
            parts.append((d, 1.5))
            if d == 1 and sig.dur_ms != (1, 10_000):
                reasons.append(f"{dur:.0f} ms bursts")
        if sig.interval_s and interval:
            i = _fit(interval, *sig.interval_s)
            parts.append((i, 1.0))
            if i == 1:
                reasons.append(f"repeats every ~{interval:.0f} s")
        if sig.hops is not None:
            if sig.hops:
                parts.append((1.0 if hopping else 0.45 if hop_slots >= 2 else 0.0, 2.0))
                if hopping:
                    reasons.append(f"hopping ({hop_slots} channels)")
            else:
                parts.append((0.5 if hopping else 1.0, 0.5))
        if sig.lora is not None and chirpy is not None:
            parts.append((1.0 if sig.lora == chirpy else 0.0, 1.5))
            if sig.lora == chirpy:
                reasons.append("flat chirp-like spectrum" if chirpy else "narrow FSK/OOK-like spectrum")
        score = sig.weight * sum(s * w for s, w in parts) / sum(w for _, w in parts)
        # Bandwidth and burst length are what tell signals apart, so a clear
        # miss on either sinks the guess however well the rest fits.
        for fit in (b, d):
            if fit is not None:
                score *= math.sqrt(fit)
        if score >= floor:
            guesses.append(Guess(sig.name, sig.kind, round(score, 2), reasons + ([sig.note] if sig.note else [])))
    guesses.sort(key=lambda g: -g.score)
    # A default Meshtastic slot also sits on the custom-channel grid: when
    # the default matches, the custom-channel guess adds nothing.
    default_mesh = any(g.kind == "mesh" and "custom channel" not in g.name for g in guesses)
    out = [g for g in guesses if not (default_mesh and "custom channel" in g.name)]
    return out[:limit]


def summarize(guesses):
    """'Meshtastic LongFast (likely) · LoRaWAN uplink (possible)' or ''."""
    return " · ".join(f"{g.name} ({g.confidence})" for g in guesses)


def slot_stats(bursts, hop_slots=0):
    """Typical values for one frequency slot from its recent bursts (dicts
    as BurstDetector returns them)."""
    if not bursts:
        return {}
    starts = sorted(b["start_ts"] for b in bursts if b.get("start_ts") is not None)
    gaps = [b - a for a, b in zip(starts, starts[1:]) if 0.2 < b - a < 600]
    flats = [b["flatness_db"] for b in bursts if b.get("flatness_db") is not None]
    return {
        "freq_mhz": median(b["freq_mhz"] for b in bursts),
        "bandwidth_khz": median(b["bandwidth_khz"] for b in bursts),
        "duration_ms": median(b["duration_ms"] for b in bursts),
        "interval_s": median(gaps) if gaps else None,
        "flatness_db": median(flats) if flats else None,
        "hop_slots": hop_slots,
    }
