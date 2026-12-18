"""Tests for persistent SQLite aircraft & route history store."""

from __future__ import annotations

from backend.config import ConfigManager
from backend.history import HistoryStore


def test_history_persistence_and_throttling(tmp_path) -> None:
    db_path = tmp_path / "history.db"
    cfg = ConfigManager(path=tmp_path / "config.json")
    store = HistoryStore(db_path=db_path, config=cfg)

    base_ac = {
        "icao": "E48C21",
        "callsign": "GLO1423",
        "country": "Brasil",
        "airline": "GOL Linhas Aéreas",
        "is_military": False,
        "lat": -23.5500,
        "lon": -46.6300,
        "alt_ft": 18000,
        "speed_kts": 320,
        "squawk": "2410",
        "messages": 5,
    }
    store.record(base_ac, dist_km=12.0)
    # Nearly identical coordinate immediately after -> throttled out
    store.record({**base_ac, "lat": -23.5502, "lon": -46.6301, "messages": 6}, dist_km=11.9)
    # Moved > ~200m -> logged as second route point
    store.record({**base_ac, "lat": -23.5600, "lon": -46.6400, "alt_ft": 20000, "speed_kts": 350, "messages": 10}, dist_km=15.0)
    store.close()

    # Reopen from disk to prove SQLite persistence
    store2 = HistoryStore(db_path=db_path, config=cfg)
    data = store2.list_flights(limit=50, include_routes=True)
    assert data["total_flights"] == 1
    assert data["total_points"] == 2
    fl = data["flights"][0]
    assert fl["icao"] == "E48C21"
    assert fl["callsign"] == "GLO1423"
    assert fl["max_alt_ft"] == 20000
    assert fl["min_alt_ft"] == 18000
    assert fl["max_speed_kts"] == 350
    assert fl["min_dist_km"] == 11.9
    assert fl["max_dist_km"] == 15.0
    assert len(fl["route"]) == 2

    # GeoJSON export
    gj = store2.export_geojson()
    assert gj["type"] == "FeatureCollection"
    assert len(gj["features"]) == 1
    assert gj["features"][0]["geometry"]["type"] == "LineString"
    assert len(gj["features"][0]["geometry"]["coordinates"]) == 2
    store2.close()


def test_history_disable_delete_and_clear(tmp_path) -> None:
    db_path = tmp_path / "history.db"
    cfg = ConfigManager(path=tmp_path / "config.json")
    cfg.update({"history": {"log_enabled": False}})
    store = HistoryStore(db_path=db_path, config=cfg)

    store.record({"icao": "E40100", "callsign": "FAB1", "lat": -23.5, "lon": -46.6}, dist_km=5.0)
    assert store.count_flights() == 0

    cfg.update({"history": {"log_enabled": True}})
    store.record({"icao": "E40100", "callsign": "FAB1", "lat": -23.5, "lon": -46.6}, dist_km=5.0)
    store.record({"icao": "E40200", "callsign": "AZU2", "lat": -23.4, "lon": -46.5}, dist_km=15.0)
    assert store.count_flights() == 2

    assert store.delete_flight("E40100") is True
    assert store.count_flights() == 1
    store.clear()
    assert store.count_flights() == 0
    store.close()
