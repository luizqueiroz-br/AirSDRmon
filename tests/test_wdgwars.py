"""Tests for WDGWars record normalization, export JSON, session tracking, and upload service."""

from __future__ import annotations

from unittest.mock import patch

from backend.adsb.decoder import AircraftTracker
from backend.config import ConfigManager
from backend.wdgwars import WDGWarsService, build_wdgwars_records, to_dump1090_fa_json


def test_build_wdgwars_records_preserves_leading_zero_and_drops_invalid() -> None:
    raw = [
        {
            "icao": "0db36a",
            "callsign": "  GLO1234 ",
            "lat": -23.55051234,
            "lon": -46.63331234,
            "alt_ft": 12345.4,
            "speed_kts": 290.2,
            "heading_deg": 181.6,
            "first_seen_utc": "2026-12-18 18:00:00",
        },
        # Missing position -> dropped
        {"icao": "E48C21", "callsign": "NOPOS", "lat": None, "lon": -46.6},
        # Invalid ICAO -> dropped
        {"icao": "1234", "callsign": "BADHEX", "lat": -23.5, "lon": -46.6},
        # Out-of-range lat -> dropped
        {"icao": "E48C22", "callsign": "BADLAT", "lat": 95.0, "lon": -46.6},
    ]

    recs = build_wdgwars_records(raw)
    assert len(recs) == 1
    r = recs[0]
    assert r["icao"] == "0DB36A"
    assert r["callsign"] == "GLO1234"
    assert r["lat"] == -23.550512
    assert r["lon"] == -46.633312
    assert r["alt_ft"] == 12345
    assert r["speed_kt"] == 290
    assert r["heading"] == 182
    assert r["first_seen"] == "2026-12-18 18:00:00"
    assert r["type"] == "ADSB"


def test_to_dump1090_fa_json_shape() -> None:
    recs = build_wdgwars_records(
        [
            {"icao": "0DB36A", "callsign": "", "lat": -23.5, "lon": -46.6, "alt_ft": 10000, "speed_kts": 250, "heading_deg": 90},
            {"icao": "E48C21", "callsign": "AZU4012", "lat": -23.4, "lon": -46.5, "alt_ft": 20000, "speed_kts": 400, "heading_deg": 180},
        ]
    )
    payload = to_dump1090_fa_json(recs)
    assert "now" in payload
    assert payload["messages"] == 2
    assert len(payload["aircraft"]) == 2
    a0, a1 = payload["aircraft"]
    assert a0["hex"] == "0db36a"
    assert "flight" not in a0
    assert a0["alt_baro"] == 10000
    assert a0["gs"] == 250
    assert a0["track"] == 90
    assert a1["flight"] == "AZU4012"


def test_session_persists_across_prune_and_clear() -> None:
    tracker = AircraftTracker(home_lat=-23.55, home_lon=-46.63, stale_timeout_sec=10.0)
    tracker.update_aircraft(
        {"icao": "0DB36A", "callsign": "GLO100", "lat": -23.5, "lon": -46.6, "alt_ft": 15000},
        now=1.0,
    )
    assert tracker.prune(now=100.0) == 1
    assert tracker.get_snapshot(now=100.0)["count"] == 0
    assert len(tracker.get_session_records()) == 1

    tracker.clear_session()
    assert len(tracker.get_session_records()) == 0


def test_wdgwars_service_empty_and_dry_run(tmp_path) -> None:
    cfg = ConfigManager(path=tmp_path / "config.json")
    tracker = AircraftTracker(home_lat=-23.55, home_lon=-46.63)
    svc = WDGWarsService(cfg, tracker)

    empty_res = svc.upload_now(dry_run=True)
    assert empty_res["ok"] is False
    assert empty_res["status"] == "empty"

    tracker.update_aircraft(
        {"icao": "E48C21", "callsign": "TAM3210", "lat": -23.55, "lon": -46.63, "alt_ft": 32000, "speed_kts": 440, "heading_deg": 270}
    )

    with patch("backend.wdgwars.gungnir.transport.send", return_value=0) as mock_send:
        res = svc.upload_now(dry_run=True)
        assert res["ok"] is True
        assert res["status"] == "dry_run"
        assert res["sent_count"] == 1
        assert mock_send.called
        kwargs = mock_send.call_args.kwargs
        assert kwargs["dry_run"] is True
        assert len(kwargs["aircraft"]) == 1
        assert kwargs["aircraft"][0]["icao"] == "E48C21"
