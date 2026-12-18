"""Tests for aircraft DB enrichment, DF5 squawk decoding, smart alerts, polar coverage, and airports/METAR."""

from __future__ import annotations

import numpy as np

from backend.adsb.decoder import ADSBDecoder, AircraftTracker
from backend.adsb.demodulator import ADSBDemodulator, LONG_MSG_SAMPLES
from backend.aircraft_db import lookup_aircraft_info
from backend.airports import AirportMetarService
from backend.alerts import AlertEngine
from backend.config import ConfigManager
from backend.event_log import EventLog


def _encode_short_iq(hex_14: str, lead_samples: int = 80, tail_samples: int = 200) -> bytes:
    """Synthesize clean uint8 IQ bytes containing a 56-bit Mode-S DF4/DF5 frame."""
    raw = bytes.fromhex(hex_14)
    assert len(raw) == 7
    bits = np.unpackbits(np.frombuffer(raw, dtype=np.uint8))
    preamble = np.array([1, 0, 1, 0, 0, 0, 0, 1, 0, 1, 0, 0, 0, 0, 0, 0], dtype=np.float32)
    body = np.empty(len(bits) * 2, dtype=np.float32)
    body[0::2] = bits.astype(np.float32)
    body[1::2] = (1 - bits).astype(np.float32)
    # Pad tail so total length >= FULL_FRAME_SAMPLES
    env = np.concatenate([
        np.zeros(lead_samples, dtype=np.float32),
        preamble,
        body,
        np.zeros(max(tail_samples, LONG_MSG_SAMPLES), dtype=np.float32),
    ])
    iq = np.empty(len(env) * 2, dtype=np.uint8)
    iq[0::2] = np.clip(np.round(env * 0.7 * 127.5 + 127.5), 0, 255).astype(np.uint8)
    iq[1::2] = 128
    return iq.tobytes()


def test_lookup_aircraft_info() -> None:
    gol = lookup_aircraft_info("E48C21", "GLO1423")
    assert gol["country"] == "Brasil"
    assert gol["airline"] == "GOL Linhas Aéreas"
    assert gol["is_military"] is False

    ga = lookup_aircraft_info("E40519", "PT-XBR")
    assert ga["country"] == "Brasil"
    assert ga["airline"] == "Aviação Geral (BR)"

    fab = lookup_aircraft_info("E40100", "FAB2101")
    assert fab["country"] == "Brasil"
    assert fab["is_military"] is True

    us = lookup_aircraft_info("A12345", "AAL950")
    assert us["country"] == "EUA"
    assert us["airline"] == "American Airlines"


def test_df5_squawk_demod_and_decode_gated_by_known_icaos() -> None:
    df5_hex = "280017A8F82132"  # ICAO 141660, Squawk 6370
    iq = _encode_short_iq(df5_hex)

    demod = ADSBDemodulator()
    # Unknown ICAO -> ignored (zero false positives)
    assert demod.process_bytes(iq, known_icaos={"ABCDEF"}) == []

    # Known ICAO -> recovered cleanly
    demod.reset()
    frames = demod.process_bytes(iq, known_icaos={"141660"})
    assert len(frames) == 1
    assert frames[0][0] == df5_hex

    dec = ADSBDecoder()
    upd = dec.decode(df5_hex)
    assert upd is not None
    assert upd["icao"] == "141660"
    assert upd["squawk"] == "6370"


def test_alert_engine_rules_and_cooldown(tmp_path) -> None:
    cfg = ConfigManager(path=tmp_path / "config.json")
    log = EventLog(maxlen=50)
    eng = AlertEngine(cfg, event_log=log)

    aircraft = [
        {"icao": "E48C21", "callsign": "GLO770", "squawk": "7700", "alt_ft": 18000, "distance_km": 40.0, "age_sec": 2, "is_military": False},
        {"icao": "E40519", "callsign": "PT-XBR", "squawk": "1200", "alt_ft": 2500, "distance_km": 8.0, "age_sec": 1, "is_military": False},
        {"icao": "E40100", "callsign": "FAB2101", "airline": "Força Aérea Brasileira", "squawk": "2000", "alt_ft": 22000, "distance_km": 80.0, "age_sec": 3, "is_military": True},
        {"icao": "E49999", "callsign": "OLD1", "squawk": "7700", "alt_ft": 1000, "distance_km": 5.0, "age_sec": 90, "is_military": False},
    ]

    alerts = eng.evaluate(aircraft, now=100.0)
    types = {a["type"] for a in alerts}
    assert types == {"emergency", "proximity", "military"}
    assert alerts[0]["severity"] == "critical"
    assert len(log.recent(10)) == 3

    # Cooldown prevents duplicate console spam within 5 min
    eng.evaluate(aircraft, now=120.0)
    assert len(log.recent(10)) == 3


def test_polar_range_tracking_and_reset() -> None:
    tracker = AircraftTracker(home_lat=-23.5505, home_lon=-46.6333)
    tracker.update_aircraft({"icao": "E48C21", "lat": -23.0, "lon": -46.6333, "alt_ft": 20000})
    snap = tracker.get_snapshot()
    assert len(snap["polar_range"]) == 72
    assert any(p[2] > 50.0 for p in snap["polar_range"])

    tracker.reset_polar()
    assert tracker.get_snapshot()["polar_range"] == []


def test_airport_metar_service_mocked(tmp_path) -> None:
    cfg = ConfigManager(path=tmp_path / "config.json")
    cfg.update({"home_lat": -23.5505, "home_lon": -46.6333})

    def fake_get(_url: str):
        return [
            {
                "icaoId": "SBSP",
                "rawOb": "METAR SBSP 182200Z 14008KT 9999 SCT030 22/17 Q1016",
                "fltCat": "VFR",
                "temp": 22,
                "dewp": 17,
                "wdir": 140,
                "wspd": 8,
                "altim": 1016,
                "reportTime": "2026-12-18T22:00:00Z",
            }
        ]

    svc = AirportMetarService(cfg, http_get_json=fake_get)
    res = svc.refresh(force=True)
    assert len(res["airports"]) >= 25
    sbsp = next(a for a in res["airports"] if a["icao"] == "SBSP")
    assert sbsp["metar"]["flt_cat"] == "VFR"
    assert sbsp["distance_km"] < 20.0
    assert len(sbsp["freqs"]) >= 1
