import pytest

from meshhunter.core import signal_id as S


def top(stats):
    guesses = S.identify(stats)
    return guesses[0] if guesses else None


def test_lora_airtime_matches_semtech_calculator():
    # SF7 / 125 kHz / CR 4/5, 8-symbol preamble, 20-byte payload: 56.6 ms.
    assert S.lora_airtime_ms(7, 125, 20, 5, 8) == pytest.approx(56.6, abs=0.1)


@pytest.mark.parametrize("stats,expected", [
    ({"freq_mhz": 906.876, "bandwidth_khz": 240, "duration_ms": 600, "flatness_db": -2}, "Meshtastic LongFast"),
    ({"freq_mhz": 910.525, "bandwidth_khz": 60, "duration_ms": 120, "flatness_db": -2.5}, "MeshCore US"),
    ({"freq_mhz": 904.625, "bandwidth_khz": 240, "duration_ms": 500, "flatness_db": -2},
     "Meshtastic, 250 kHz preset on a custom channel"),
    ({"freq_mhz": 904.3, "bandwidth_khz": 120, "duration_ms": 70, "flatness_db": -2, "hop_slots": 4},
     "LoRaWAN uplink, 125 kHz"),
    ({"freq_mhz": 925.1, "bandwidth_khz": 480, "duration_ms": 50}, "LoRaWAN gateway downlink"),
    ({"freq_mhz": 913.4, "bandwidth_khz": 40, "duration_ms": 10, "flatness_db": -9, "hop_slots": 8},
     "Itron ERT / Neptune R900"),
    ({"freq_mhz": 915.02, "bandwidth_khz": 40, "duration_ms": 60, "interval_s": 31}, "915 MHz weather"),
    ({"freq_mhz": 908.42, "bandwidth_khz": 40, "duration_ms": 8}, "Z-Wave (908.42 MHz)"),
    ({"freq_mhz": 920.5, "bandwidth_khz": 1000, "duration_ms": 2}, "Wi-Fi HaLow"),
    ({"freq_mhz": 927.5, "bandwidth_khz": 15, "duration_ms": 5000}, "Narrowband FM voice"),
    ({"freq_mhz": 903.25, "bandwidth_khz": 20, "duration_ms": 300, "hop_slots": 6}, "UHF RFID reader"),
    ({"freq_mhz": 433.92, "bandwidth_khz": 30, "duration_ms": 200}, "433 MHz remote"),
    ({"freq_mhz": 315.0, "bandwidth_khz": 40, "duration_ms": 12}, "315 MHz tire-pressure"),
])
def test_identify_best_guess(stats, expected):
    best = top(stats)
    assert best is not None and best.name.startswith(expected), S.summarize(S.identify(stats))
    assert best.confidence in ("likely", "possible")


def test_meshtastic_default_slot_beats_custom_channel_guess():
    names = [g.name for g in S.identify({"freq_mhz": 906.875, "bandwidth_khz": 250, "duration_ms": 700})]
    assert names[0].startswith("Meshtastic LongFast")
    assert not any("custom channel" in n for n in names)


def test_spectrum_shape_separates_lora_from_fsk():
    lora = {"freq_mhz": 904.3, "bandwidth_khz": 120, "duration_ms": 70}
    assert top({**lora, "flatness_db": -2}).kind == "lorawan"
    # Same frequency, width and length but two FSK peaks: not LoRaWAN.
    fsk = S.identify({**lora, "flatness_db": -10})
    assert not fsk or fsk[0].kind != "lorawan" or fsk[0].score < top({**lora, "flatness_db": -2}).score


def test_hopping_needs_many_channels():
    meter = {"freq_mhz": 913.4, "bandwidth_khz": 40, "duration_ms": 10}
    assert top({**meter, "hop_slots": 8}).kind == "meter"
    alone = S.identify({**meter, "hop_slots": 1})
    assert all(g.name != "Itron ERT / Neptune R900 utility meter" or g.confidence != "likely" for g in alone)


def test_nothing_fits():
    assert S.identify({"freq_mhz": 921.33, "bandwidth_khz": 10, "duration_ms": 30}) == []
    assert S.identify({"freq_mhz": 700.0, "bandwidth_khz": 100, "duration_ms": 50}) == []
    assert S.identify({}) == []
    assert S.summarize([]) == ""


def test_reasons_explain_the_match():
    best = top({"freq_mhz": 906.875, "bandwidth_khz": 245, "duration_ms": 600, "flatness_db": -2})
    text = " ".join(best.reasons)
    assert "right on 906.875 MHz" in text
    assert "245 kHz wide" in text and "flat chirp-like spectrum" in text


def test_slot_stats():
    bursts = [{"freq_mhz": 906.87 + i * 0.001, "bandwidth_khz": 240 + i, "duration_ms": 500, "start_ts": 100 + 30 * i,
               "flatness_db": -2} for i in range(5)]
    st = S.slot_stats(bursts, hop_slots=1)
    assert st["interval_s"] == 30 and st["bandwidth_khz"] == 242 and st["hop_slots"] == 1
    assert st["freq_mhz"] == pytest.approx(906.872)
    assert S.slot_stats([]) == {}
