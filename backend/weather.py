"""Real-time Brazilian weather, INMET severe-weather alerts, satellite clouds, and rain radar."""

from __future__ import annotations

import json
import logging
import ssl
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

from backend.adsb.decoder import haversine_km_bearing
from backend.config import ConfigManager
from backend.event_log import EventLog

logger = logging.getLogger(__name__)

INMET_ALERTS_URL = "https://apiprevmet3.inmet.gov.br/avisos/ativos"
RAINVIEWER_MAPS_URL = "https://api.rainviewer.com/public/weather-maps.json"
OPENMETEO_URL = "https://api.open-meteo.com/v1/forecast"
GOES_EAST_WMS_URL = "https://gibs.earthdata.nasa.gov/wms/epsg3857/best/wms.cgi"
GOES_EAST_LAYER = "GOES-East_ABI_Band13_Clean_Infrared"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AirSDRmon/1.0"

SEVERITY_COLORS: dict[str, str] = {
    "grande perigo": "#ef4444",
    "perigo": "#f97316",
    "perigo potencial": "#facc15",
}

SEVERITY_RANK: dict[str, int] = {
    "grande perigo": 0,
    "perigo": 1,
    "perigo potencial": 2,
}

# WMO weather codes translated to concise Portuguese labels
WMO_CONDITIONS_PT: dict[int, str] = {
    0: "Céu limpo",
    1: "Predom. limpo",
    2: "Parcialm. nublado",
    3: "Nublado",
    45: "Nevoeiro",
    48: "Nevoeiro gelado",
    51: "Garoa leve",
    53: "Garoa moderada",
    55: "Garoa intensa",
    61: "Chuva leve",
    63: "Chuva moderada",
    65: "Chuva forte",
    71: "Neve leve",
    80: "Pancadas leves",
    81: "Pancadas moder.",
    82: "Pancadas fortes",
    95: "Tempestade",
    96: "Tempestade c/ granizo",
    99: "Tempestade severa",
}


def default_http_get_json(url: str, timeout: float = 12.0) -> Any:
    """Fetch JSON over HTTPS with browser-compatible User-Agent (required by INMET)."""
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def point_in_ring(lon: float, lat: float, ring: list[list[float]]) -> bool:
    """Ray-casting point-in-polygon check for a single linear ring ([lon, lat] vertices)."""
    n = len(ring)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = float(ring[i][0]), float(ring[i][1])
        xj, yj = float(ring[j][0]), float(ring[j][1])
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) + 1e-18) + xi):
            inside = not inside
        j = i
    return inside


def _point_in_polygon_coords(lon: float, lat: float, poly_coords: list[Any]) -> bool:
    if not poly_coords:
        return False
    if not point_in_ring(lon, lat, poly_coords[0]):
        return False
    # Exclude interior holes
    for hole in poly_coords[1:]:
        if point_in_ring(lon, lat, hole):
            return False
    return True


def point_in_geojson(lon: float, lat: float, geom: dict[str, Any] | None) -> bool:
    """Return True if (lon, lat) lies inside a GeoJSON Polygon or MultiPolygon."""
    if not geom or not isinstance(geom, dict):
        return False
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not isinstance(coords, list):
        return False
    if gtype == "Polygon":
        return _point_in_polygon_coords(lon, lat, coords)
    if gtype == "MultiPolygon":
        return any(_point_in_polygon_coords(lon, lat, poly) for poly in coords if isinstance(poly, list))
    return False


def _outer_rings(geom: dict[str, Any] | None) -> list[list[list[float]]]:
    if not geom or not isinstance(geom, dict):
        return []
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not isinstance(coords, list):
        return []
    if gtype == "Polygon" and coords and isinstance(coords[0], list):
        return [coords[0]]
    if gtype == "MultiPolygon":
        return [poly[0] for poly in coords if isinstance(poly, list) and poly and isinstance(poly[0], list)]
    return []


def distance_to_geojson_km(home_lat: float, home_lon: float, geom: dict[str, Any] | None) -> float | None:
    """Return 0.0 if (home_lat, home_lon) is inside geom, else min Haversine distance to outer vertices."""
    rings = _outer_rings(geom)
    if not rings:
        return None
    if point_in_geojson(home_lon, home_lat, geom):
        return 0.0
    best: float | None = None
    for ring in rings:
        step = max(1, len(ring) // 80)
        for pt in ring[::step]:
            if len(pt) < 2:
                continue
            try:
                v_lon, v_lat = float(pt[0]), float(pt[1])
            except (TypeError, ValueError):
                continue
            d, _ = haversine_km_bearing(home_lat, home_lon, v_lat, v_lon)
            if best is None or d < best:
                best = d
    return round(best, 1) if best is not None else None


def _normalize_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [s.strip() for s in val.replace("\r", "").split("\n") if s.strip()]
    return []


def _parse_geometry(raw_poly: Any) -> dict[str, Any] | None:
    if isinstance(raw_poly, dict) and raw_poly.get("type") in ("Polygon", "MultiPolygon"):
        return raw_poly
    if isinstance(raw_poly, str) and raw_poly.strip():
        try:
            parsed = json.loads(raw_poly)
            if isinstance(parsed, dict) and parsed.get("type") in ("Polygon", "MultiPolygon"):
                return parsed
        except Exception:
            return None
    return None


def _normalize_color(raw_color: Any, severity: str) -> str:
    if isinstance(raw_color, str) and raw_color.strip().startswith("#") and len(raw_color.strip()) in (4, 7):
        return raw_color.strip()
    return SEVERITY_COLORS.get(severity.strip().lower(), "#facc15")


def parse_inmet_alerts(
    raw_json: Any,
    home_lat: float,
    home_lon: float,
    include_future: bool = True,
) -> list[dict[str, Any]]:
    """Parse INMET /avisos/ativos JSON into normalized, distance-sorted alert dicts."""
    if not isinstance(raw_json, dict):
        return []

    scopes = ("hoje", "futuro") if include_future else ("hoje",)
    seen_ids: set[str] = set()
    alerts: list[dict[str, Any]] = []

    for scope in scopes:
        items = raw_json.get(scope)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("id") or item.get("id_aviso") or "")
            if aid and aid in seen_ids:
                continue
            if aid:
                seen_ids.add(aid)

            severity = str(item.get("severidade") or "Aviso").strip()
            geom = _parse_geometry(item.get("poligono"))
            dist_km = distance_to_geojson_km(home_lat, home_lon, geom)
            affects_home = dist_km == 0.0

            estados = item.get("estados")
            if isinstance(estados, list):
                estados_str = ", ".join(str(e) for e in estados if e)
            else:
                estados_str = str(estados or "").strip()

            inicio = str(item.get("inicio") or f"{str(item.get('data_inicio') or '')[:10]} {item.get('hora_inicio') or ''}").strip()
            fim = str(item.get("fim") or f"{str(item.get('data_fim') or '')[:10]} {item.get('hora_fim') or ''}").strip()

            alerts.append(
                {
                    "id": aid or f"{scope}_{len(alerts)}",
                    "scope": scope,
                    "descricao": str(item.get("descricao") or "Aviso meteorológico").strip(),
                    "severidade": severity,
                    "color": _normalize_color(item.get("aviso_cor"), severity),
                    "inicio": inicio,
                    "fim": fim,
                    "estados": estados_str,
                    "riscos": _normalize_str_list(item.get("riscos")),
                    "instrucoes": _normalize_str_list(item.get("instrucoes")),
                    "geometry": geom,
                    "distance_km": dist_km,
                    "affects_home": affects_home,
                }
            )

    alerts.sort(
        key=lambda a: (
            not a["affects_home"],
            a["distance_km"] if a["distance_km"] is not None else 99999.0,
            SEVERITY_RANK.get(a["severidade"].lower(), 9),
        )
    )
    return alerts


def parse_rainviewer(raw_json: Any) -> dict[str, Any]:
    """Extract past precipitation radar tile frames from RainViewer weather-maps.json."""
    if not isinstance(raw_json, dict):
        return {"host": "", "frames": [], "latest_tile_url": None}
    host = str(raw_json.get("host") or "https://tilecache.rainviewer.com").rstrip("/")
    radar = raw_json.get("radar") if isinstance(raw_json.get("radar"), dict) else {}
    past = radar.get("past") if isinstance(radar.get("past"), list) else []
    frames: list[dict[str, Any]] = []
    for f in past:
        if not isinstance(f, dict) or not f.get("path"):
            continue
        path = str(f["path"])
        tile_url = f"{host}{path}/256/{{z}}/{{x}}/{{y}}/2/1_1.png"
        frames.append(
            {
                "time": f.get("time"),
                "path": path,
                "tile_url": tile_url,
            }
        )
    latest_url = frames[-1]["tile_url"] if frames else None
    return {
        "host": host,
        "frames": frames,
        "latest_tile_url": latest_url,
    }


def parse_openmeteo(raw_json: Any) -> dict[str, Any] | None:
    """Parse Open-Meteo current block into aviation-friendly local conditions."""
    if not isinstance(raw_json, dict):
        return None
    cur = raw_json.get("current")
    if not isinstance(cur, dict):
        return None
    try:
        code = int(cur.get("weather_code", -1))
    except (TypeError, ValueError):
        code = -1
    wind_kmh = float(cur.get("wind_speed_10m") or 0.0)
    return {
        "temp_c": round(float(cur.get("temperature_2m") or 0.0), 1),
        "humidity_pct": int(round(float(cur.get("relative_humidity_2m") or 0.0))),
        "cloud_cover_pct": int(round(float(cur.get("cloud_cover") or 0.0))),
        "precip_mm": round(float(cur.get("precipitation") or 0.0), 2),
        "wind_kmh": round(wind_kmh, 1),
        "wind_kt": int(round(wind_kmh / 1.852)),
        "wind_dir_deg": int(round(float(cur.get("wind_direction_10m") or 0.0))) % 360,
        "qnh_hpa": round(float(cur.get("surface_pressure") or 0.0), 1),
        "weather_code": code,
        "condition_pt": WMO_CONDITIONS_PT.get(code, "Observado"),
    }


class WeatherService:
    """Caches INMET warnings, RainViewer rain radar frames, GOES-East WMS info, and local weather."""

    def __init__(
        self,
        config: ConfigManager,
        event_log: EventLog | None = None,
        http_get_json: Callable[[str], Any] = default_http_get_json,
    ) -> None:
        self.config = config
        self._event_log = event_log
        self._http_get_json = http_get_json
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()

        self._alerts_all: list[dict[str, Any]] = []
        self._radar: dict[str, Any] = {"host": "", "frames": [], "latest_tile_url": None}
        self._local: dict[str, Any] | None = None
        self._updated_at: str | None = None
        self._errors: dict[str, str] = {}
        self._logged_alert_ids: set[str] = set()

    def _openmeteo_url(self, lat: float, lon: float) -> str:
        qs = urllib.parse.urlencode(
            {
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "current": "temperature_2m,relative_humidity_2m,cloud_cover,precipitation,weather_code,wind_speed_10m,wind_direction_10m,surface_pressure",
            }
        )
        return f"{OPENMETEO_URL}?{qs}"

    def recompute_home(self, home_lat: float, home_lon: float) -> None:
        """Recalculate alert distances immediately when antenna location changes."""
        with self._lock:
            for a in self._alerts_all:
                d = distance_to_geojson_km(home_lat, home_lon, a.get("geometry"))
                a["distance_km"] = d
                a["affects_home"] = d == 0.0
            self._alerts_all.sort(
                key=lambda a: (
                    not a["affects_home"],
                    a["distance_km"] if a["distance_km"] is not None else 99999.0,
                    SEVERITY_RANK.get(a["severidade"].lower(), 9),
                )
            )

    def refresh(self, force: bool = False) -> dict[str, Any]:
        """Fetch INMET alerts, RainViewer frames, and Open-Meteo current conditions independently."""
        cfg = self.config.get()
        wx_cfg = cfg.get("weather", {})
        if not force and not wx_cfg.get("enabled", True):
            return self.get_bundle()

        if not self._refresh_lock.acquire(blocking=False):
            return self.get_bundle()

        try:
            home_lat = float(cfg["home_lat"])
            home_lon = float(cfg["home_lon"])
            radius_km = float(wx_cfg.get("inmet_radius_km", 250))
            new_errors: dict[str, str] = {}

            # 1. INMET Active Severe Weather Alerts
            new_alerts: list[dict[str, Any]] | None = None
            try:
                raw_inmet = self._http_get_json(INMET_ALERTS_URL)
                new_alerts = parse_inmet_alerts(raw_inmet, home_lat, home_lon, include_future=True)
            except Exception as exc:
                new_errors["inmet"] = str(exc)
                logger.warning("INMET alerts fetch failed: %s", exc)

            # 2. RainViewer Live Precipitation Radar
            new_radar: dict[str, Any] | None = None
            try:
                raw_rv = self._http_get_json(RAINVIEWER_MAPS_URL)
                new_radar = parse_rainviewer(raw_rv)
            except Exception as exc:
                new_errors["radar"] = str(exc)
                logger.warning("RainViewer fetch failed: %s", exc)

            # 3. Local Aviation Surface Weather (Open-Meteo)
            new_local: dict[str, Any] | None = None
            try:
                raw_om = self._http_get_json(self._openmeteo_url(home_lat, home_lon))
                new_local = parse_openmeteo(raw_om)
            except Exception as exc:
                new_errors["local"] = str(exc)
                logger.warning("Open-Meteo fetch failed: %s", exc)

            to_log: list[dict[str, Any]] = []
            with self._lock:
                if new_alerts is not None:
                    self._alerts_all = new_alerts
                    for a in new_alerts:
                        if a["scope"] == "hoje" and a["distance_km"] is not None and a["distance_km"] <= radius_km:
                            if a["id"] not in self._logged_alert_ids:
                                self._logged_alert_ids.add(a["id"])
                                to_log.append(a)
                if new_radar is not None:
                    self._radar = new_radar
                if new_local is not None:
                    self._local = new_local
                self._errors = new_errors
                if new_alerts is not None or new_radar is not None or new_local is not None:
                    self._updated_at = datetime.now(timezone.utc).isoformat()

            if self._event_log:
                for a in to_log:
                    dist_txt = "na área da antena" if a["affects_home"] else f"a {a['distance_km']:.0f} km"
                    lvl = "error" if a["severidade"].lower() == "grande perigo" else "warn"
                    self._event_log.add(
                        "met",
                        f"INMET ({a['severidade']}): {a['descricao']} — {dist_txt}",
                        lvl,
                    )
                if new_errors and not to_log and (new_alerts is None and new_radar is None and new_local is None):
                    self._event_log.add("met", f"Falha ao atualizar clima: {new_errors}", "warn")

            return self.get_bundle()
        finally:
            self._refresh_lock.release()

    def _filtered_alerts_unlocked(self, wx_cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int, int]:
        include_future = bool(wx_cfg.get("inmet_include_future", True))
        regional_only = bool(wx_cfg.get("inmet_regional_only", False))
        radius_km = float(wx_cfg.get("inmet_radius_km", 250))

        base = [a for a in self._alerts_all if include_future or a["scope"] == "hoje"]
        total = len(base)
        home_count = sum(1 for a in base if a["affects_home"])
        regional_count = sum(1 for a in base if a["distance_km"] is not None and a["distance_km"] <= radius_km)

        if regional_only:
            shown = [a for a in base if a["distance_km"] is not None and a["distance_km"] <= radius_km]
        else:
            shown = base
        return shown, total, regional_count, home_count

    def get_bundle(self) -> dict[str, Any]:
        wx_cfg = self.config.get().get("weather", {})
        with self._lock:
            alerts, total, regional, home_cnt = self._filtered_alerts_unlocked(wx_cfg)
            return {
                "updated_at": self._updated_at,
                "errors": dict(self._errors),
                "local": dict(self._local) if self._local else None,
                "radar": {
                    "host": self._radar.get("host", ""),
                    "frames": list(self._radar.get("frames", [])),
                    "latest_tile_url": self._radar.get("latest_tile_url"),
                },
                "clouds_wms": {
                    "url": GOES_EAST_WMS_URL,
                    "layer": GOES_EAST_LAYER,
                },
                "inmet": {
                    "total_alerts": total,
                    "regional_alerts": regional,
                    "home_alerts": home_cnt,
                    "alerts": [dict(a) for a in alerts],
                },
            }

    def get_summary(self) -> dict[str, Any]:
        wx_cfg = self.config.get().get("weather", {})
        radius_km = float(wx_cfg.get("inmet_radius_km", 250))
        with self._lock:
            _, total, regional, home_cnt = self._filtered_alerts_unlocked(wx_cfg)
            top = next(
                (
                    {
                        "descricao": a["descricao"],
                        "severidade": a["severidade"],
                        "color": a["color"],
                        "distance_km": a["distance_km"],
                    }
                    for a in self._alerts_all
                    if a["distance_km"] is not None and a["distance_km"] <= radius_km
                ),
                None,
            )
            return {
                "updated_at": self._updated_at,
                "local": dict(self._local) if self._local else None,
                "latest_radar_tile_url": self._radar.get("latest_tile_url"),
                "total_alerts": total,
                "regional_alerts": regional,
                "home_alerts": home_cnt,
                "top_regional_alert": top,
            }
