"""Tests for INMET alert parsing, GeoJSON geometry math, RainViewer, Open-Meteo, and WeatherService."""

from __future__ import annotations

import json

from backend.config import ConfigManager
from backend.event_log import EventLog
from backend.weather import (
    INMET_ALERTS_URL,
    RAINVIEWER_MAPS_URL,
    WeatherService,
    distance_to_geojson_km,
    parse_inmet_alerts,
    point_in_geojson,
)

POLY_SP = {
    "type": "Polygon",
    "coordinates": [[
        [-47.0, -24.0],
        [-46.0, -24.0],
        [-46.0, -23.0],
        [-47.0, -23.0],
        [-47.0, -24.0],
    ]],
}

POLY_FAR = {
    "type": "Polygon",
    "coordinates": [[
        [-60.0, -5.0],
        [-58.0, -5.0],
        [-58.0, -3.0],
        [-60.0, -3.0],
        [-60.0, -5.0],
    ]],
}

MULTI_POLY = {
    "type": "MultiPolygon",
    "coordinates": [POLY_FAR["coordinates"], POLY_SP["coordinates"]],
}


def test_point_in_geojson_and_distance() -> None:
    assert point_in_geojson(-46.6333, -23.5505, POLY_SP) is True
    assert point_in_geojson(-45.0, -23.5505, POLY_SP) is False
    assert point_in_geojson(-46.6333, -23.5505, MULTI_POLY) is True

    assert distance_to_geojson_km(-23.5505, -46.6333, POLY_SP) == 0.0
    d_far = distance_to_geojson_km(-23.5505, -46.6333, POLY_FAR)
    assert d_far is not None and d_far > 1500.0
    assert distance_to_geojson_km(-23.5505, -46.6333, None) is None


def test_parse_inmet_alerts_dedup_sort_and_color_fallback() -> None:
    raw = {
        "hoje": [
            {
                "id": "100",
                "descricao": "Chuvas Intensas Norte",
                "severidade": "Grande Perigo",
                "aviso_cor": "",
                "poligono": json.dumps(POLY_FAR),
                "estados": ["AM"],
                "inicio": "18/12/2026 10:00",
                "fim": "18/12/2026 23:59",
                "riscos": "Alagamentos\nQueda de árvores",
                "instrucoes": ["Evite sair"],
            },
            {
                "id": "200",
                "descricao": "Tempestade SP",
                "severidade": "Perigo",
                "aviso_cor": "#ff6600",
                "poligono": json.dumps(POLY_SP),
                "estados": "SP",
                "inicio": "18/12/2026 12:00",
                "fim": "18/12/2026 23:59",
                "riscos": ["Descargas elétricas"],
                "instrucoes": "Desligue aparelhos",
            },
            # Duplicate id should be dropped
            {"id": "200", "descricao": "Duplicado"},
        ],
        "futuro": [
            {
                "id": "300",
                "descricao": "Baixa Umidade",
                "severidade": "Perigo Potencial",
                "poligono": "not-json",
                "estados": "GO",
            }
        ],
    }

    alerts = parse_inmet_alerts(raw, home_lat=-23.5505, home_lon=-46.6333, include_future=True)
    assert len(alerts) == 3
    # Alert affecting home comes first
    assert alerts[0]["id"] == "200"
    assert alerts[0]["affects_home"] is True
    assert alerts[0]["distance_km"] == 0.0
    assert alerts[0]["color"] == "#ff6600"
    # Far alert falls back to Grande Perigo color
    assert alerts[1]["id"] == "100"
    assert alerts[1]["color"] == "#ef4444"
    assert alerts[1]["riscos"] == ["Alagamentos", "Queda de árvores"]
    # Invalid polygon handled gracefully
    assert alerts[2]["id"] == "300"
    assert alerts[2]["geometry"] is None
    assert alerts[2]["color"] == "#facc15"


def test_weather_service_refresh_filter_and_event_log(tmp_path) -> None:
    cfg = ConfigManager(path=tmp_path / "config.json")
    cfg.update({"home_lat": -23.5505, "home_lon": -46.6333})
    log = EventLog(maxlen=50)

    def fake_get(url: str):
        if url == INMET_ALERTS_URL:
            return {
                "hoje": [
                    {
                        "id": "A1",
                        "descricao": "Tempestade Regional",
                        "severidade": "Perigo",
                        "poligono": json.dumps(POLY_SP),
                        "estados": "SP",
                    },
                    {
                        "id": "A2",
                        "descricao": "Chuva Distante",
                        "severidade": "Perigo Potencial",
                        "poligono": json.dumps(POLY_FAR),
                        "estados": "AM",
                    },
                ],
                "futuro": [],
            }
        if url == RAINVIEWER_MAPS_URL:
            return {
                "host": "https://tilecache.rainviewer.com",
                "radar": {"past": [{"time": 1700000000, "path": "/v2/radar/abc"}]},
            }
        return {
            "current": {
                "temperature_2m": 24.3,
                "relative_humidity_2m": 72,
                "cloud_cover": 65,
                "precipitation": 1.2,
                "wind_speed_10m": 18.52,
                "wind_direction_10m": 145,
                "surface_pressure": 1013.2,
                "weather_code": 61,
            }
        }

    svc = WeatherService(cfg, event_log=log, http_get_json=fake_get)
    bundle = svc.refresh(force=True)

    assert bundle["errors"] == {}
    assert bundle["inmet"]["total_alerts"] == 2
    assert bundle["inmet"]["regional_alerts"] == 1
    assert bundle["inmet"]["home_alerts"] == 1
    assert bundle["radar"]["latest_tile_url"] == "https://tilecache.rainviewer.com/v2/radar/abc/256/{z}/{x}/{y}/2/1_1.png"
    assert bundle["local"]["wind_kt"] == 10
    assert bundle["local"]["condition_pt"] == "Chuva leve"

    # Regional alert logged to console event log
    met_logs = [e for e in log.recent(10) if e["category"] == "met"]
    assert len(met_logs) == 1
    assert "Tempestade Regional" in met_logs[0]["message"]

    # Regional filter hides far alert
    cfg.update({"weather": {"inmet_regional_only": True, "inmet_radius_km": 250}})
    filtered = svc.get_bundle()
    assert len(filtered["inmet"]["alerts"]) == 1
    assert filtered["inmet"]["alerts"][0]["id"] == "A1"
