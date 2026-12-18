"""Major Brazilian airports database and live NOAA AviationWeather METAR service."""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

from backend.adsb.decoder import haversine_km_bearing
from backend.config import ConfigManager

logger = logging.getLogger(__name__)

METAR_API_URL = "https://aviationweather.gov/api/data/metar"
USER_AGENT = "AirSDRmon/1.0"

# 30 major Brazilian airports with real Tower / APP / ATIS VHF AM frequencies (MHz)
BRAZIL_AIRPORTS: list[dict[str, Any]] = [
    {"icao": "SBGR", "iata": "GRU", "name": "Guarulhos Intl", "lat": -23.4356, "lon": -46.4731, "elev_ft": 2461, "freqs": [{"label": "Torre GRU", "freq_mhz": 132.750}, {"label": "APP-SP", "freq_mhz": 129.400}, {"label": "ATIS GRU", "freq_mhz": 127.750}]},
    {"icao": "SBSP", "iata": "CGH", "name": "Congonhas", "lat": -23.6261, "lon": -46.6564, "elev_ft": 2631, "freqs": [{"label": "Torre CGH", "freq_mhz": 127.150}, {"label": "APP-SP", "freq_mhz": 129.400}, {"label": "ATIS CGH", "freq_mhz": 127.650}]},
    {"icao": "SBKP", "iata": "VCP", "name": "Viracopos", "lat": -23.0074, "lon": -47.1345, "elev_ft": 2170, "freqs": [{"label": "Torre VCP", "freq_mhz": 118.250}, {"label": "ATIS VCP", "freq_mhz": 127.825}]},
    {"icao": "SBMT", "iata": "MAE", "name": "Campo de Marte", "lat": -23.5091, "lon": -46.6378, "elev_ft": 2370, "freqs": [{"label": "Torre Marte", "freq_mhz": 120.700}]},
    {"icao": "SBSJ", "iata": "SJK", "name": "São José dos Campos", "lat": -23.2289, "lon": -45.8711, "elev_ft": 2120, "freqs": [{"label": "Torre SJK", "freq_mhz": 118.500}]},
    {"icao": "SBST", "iata": "SSZ", "name": "Base Aérea Santos", "lat": -23.9281, "lon": -46.2994, "elev_ft": 10, "freqs": [{"label": "Rádio Santos", "freq_mhz": 126.100}]},
    {"icao": "SBJD", "iata": "QDV", "name": "Jundiaí", "lat": -23.1817, "lon": -46.9436, "elev_ft": 2484, "freqs": [{"label": "Torre Jundiaí", "freq_mhz": 118.800}]},
    {"icao": "SBGL", "iata": "GIG", "name": "Galeão Intl", "lat": -22.8099, "lon": -43.2506, "elev_ft": 28, "freqs": [{"label": "Torre GIG", "freq_mhz": 118.200}, {"label": "APP-RJ", "freq_mhz": 129.350}, {"label": "ATIS GIG", "freq_mhz": 127.600}]},
    {"icao": "SBRJ", "iata": "SDU", "name": "Santos Dumont", "lat": -22.9105, "lon": -43.1631, "elev_ft": 11, "freqs": [{"label": "Torre SDU", "freq_mhz": 118.700}, {"label": "APP-RJ", "freq_mhz": 129.350}]},
    {"icao": "SBBR", "iata": "BSB", "name": "Brasília Intl", "lat": -15.8711, "lon": -47.9186, "elev_ft": 3497, "freqs": [{"label": "Torre BSB", "freq_mhz": 118.100}, {"label": "APP-BR", "freq_mhz": 119.200}, {"label": "ATIS BSB", "freq_mhz": 127.800}]},
    {"icao": "SBCF", "iata": "CNF", "name": "Confins Intl", "lat": -19.6244, "lon": -43.9719, "elev_ft": 2715, "freqs": [{"label": "Torre CNF", "freq_mhz": 118.200}, {"label": "APP-BH", "freq_mhz": 119.250}, {"label": "ATIS CNF", "freq_mhz": 127.850}]},
    {"icao": "SBBH", "iata": "PLU", "name": "Pampulha", "lat": -19.8519, "lon": -43.9506, "elev_ft": 2589, "freqs": [{"label": "Torre PLU", "freq_mhz": 118.600}]},
    {"icao": "SBCT", "iata": "CWB", "name": "Afonso Pena Intl", "lat": -25.5285, "lon": -49.1758, "elev_ft": 2988, "freqs": [{"label": "Torre CWB", "freq_mhz": 118.550}, {"label": "APP-CT", "freq_mhz": 120.750}]},
    {"icao": "SBBI", "iata": "BFH", "name": "Bacacheri", "lat": -25.4051, "lon": -49.2336, "elev_ft": 3057, "freqs": [{"label": "Torre BFH", "freq_mhz": 118.700}]},
    {"icao": "SBPA", "iata": "POA", "name": "Salgado Filho Intl", "lat": -29.9944, "lon": -51.1714, "elev_ft": 11, "freqs": [{"label": "Torre POA", "freq_mhz": 118.100}, {"label": "APP-PA", "freq_mhz": 119.100}, {"label": "ATIS POA", "freq_mhz": 127.700}]},
    {"icao": "SBFL", "iata": "FLN", "name": "Hercílio Luz Intl", "lat": -27.6703, "lon": -48.5525, "elev_ft": 16, "freqs": [{"label": "Torre FLN", "freq_mhz": 118.700}, {"label": "APP-FL", "freq_mhz": 119.650}]},
    {"icao": "SBJV", "iata": "JOI", "name": "Joinville", "lat": -26.2244, "lon": -48.7974, "elev_ft": 15, "freqs": [{"label": "Torre JOI", "freq_mhz": 118.300}]},
    {"icao": "SBNF", "iata": "NVT", "name": "Navegantes Intl", "lat": -26.8799, "lon": -48.6514, "elev_ft": 18, "freqs": [{"label": "Torre NVT", "freq_mhz": 118.450}]},
    {"icao": "SBSV", "iata": "SSA", "name": "Salvador Intl", "lat": -12.9086, "lon": -38.3225, "elev_ft": 64, "freqs": [{"label": "Torre SSA", "freq_mhz": 118.300}, {"label": "APP-SV", "freq_mhz": 119.500}]},
    {"icao": "SBRF", "iata": "REC", "name": "Recife Intl", "lat": -8.1265, "lon": -34.9236, "elev_ft": 33, "freqs": [{"label": "Torre REC", "freq_mhz": 118.300}, {"label": "APP-RF", "freq_mhz": 119.700}]},
    {"icao": "SBFZ", "iata": "FOR", "name": "Fortaleza Intl", "lat": -3.7763, "lon": -38.5326, "elev_ft": 82, "freqs": [{"label": "Torre FOR", "freq_mhz": 118.100}, {"label": "APP-FZ", "freq_mhz": 119.300}]},
    {"icao": "SBNT", "iata": "NAT", "name": "Natal Intl", "lat": -5.7681, "lon": -35.3761, "elev_ft": 272, "freqs": [{"label": "Torre NAT", "freq_mhz": 118.200}]},
    {"icao": "SBBE", "iata": "BEL", "name": "Belém Intl", "lat": -1.3793, "lon": -48.4763, "elev_ft": 54, "freqs": [{"label": "Torre BEL", "freq_mhz": 118.100}]},
    {"icao": "SBEG", "iata": "MAO", "name": "Manaus Intl", "lat": -3.0386, "lon": -60.0497, "elev_ft": 264, "freqs": [{"label": "Torre MAO", "freq_mhz": 118.300}]},
    {"icao": "SBGO", "iata": "GYN", "name": "Goiânia", "lat": -16.632, "lon": -49.2207, "elev_ft": 2450, "freqs": [{"label": "Torre GYN", "freq_mhz": 118.700}]},
    {"icao": "SBCY", "iata": "CGB", "name": "Cuiabá Intl", "lat": -15.6529, "lon": -56.1167, "elev_ft": 617, "freqs": [{"label": "Torre CGB", "freq_mhz": 118.100}]},
    {"icao": "SBCG", "iata": "CGR", "name": "Campo Grande Intl", "lat": -20.4687, "lon": -54.6725, "elev_ft": 1833, "freqs": [{"label": "Torre CGR", "freq_mhz": 118.300}]},
    {"icao": "SBFI", "iata": "IGU", "name": "Foz do Iguaçu Intl", "lat": -25.6003, "lon": -54.485, "elev_ft": 786, "freqs": [{"label": "Torre IGU", "freq_mhz": 118.400}]},
    {"icao": "SBVT", "iata": "VIX", "name": "Vitória", "lat": -20.2581, "lon": -40.2864, "elev_ft": 11, "freqs": [{"label": "Torre VIX", "freq_mhz": 118.100}]},
    {"icao": "SBRP", "iata": "RAO", "name": "Ribeirão Preto", "lat": -21.1364, "lon": -47.7767, "elev_ft": 1805, "freqs": [{"label": "Torre RAO", "freq_mhz": 118.300}]},
]


def _default_get_json(url: str, timeout: float = 10.0) -> Any:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AirportMetarService:
    """Serves Brazilian airports sorted by distance from antenna with cached live METAR."""

    def __init__(
        self,
        config: ConfigManager,
        http_get_json: Callable[[str], Any] = _default_get_json,
    ) -> None:
        self.config = config
        self._http_get_json = http_get_json
        self._lock = threading.Lock()
        self._metars: dict[str, dict[str, Any]] = {}
        self._updated_at: str | None = None
        self._last_fetch_mono = 0.0
        self._last_error: str | None = None

    def _sorted_airports(self) -> list[dict[str, Any]]:
        cfg = self.config.get()
        hlat = float(cfg["home_lat"])
        hlon = float(cfg["home_lon"])
        out: list[dict[str, Any]] = []
        for ap in BRAZIL_AIRPORTS:
            dist_km, _ = haversine_km_bearing(hlat, hlon, ap["lat"], ap["lon"])
            item = dict(ap)
            item["distance_km"] = round(dist_km, 1)
            out.append(item)
        out.sort(key=lambda a: a["distance_km"])
        return out

    def refresh(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if not force and self._last_fetch_mono > 0 and (now - self._last_fetch_mono) < 600.0:
                return self.get_airports()

        nearest_icaos = [a["icao"] for a in self._sorted_airports()[:15]]
        qs = urllib.parse.urlencode({"ids": ",".join(nearest_icaos), "format": "json"})
        url = f"{METAR_API_URL}?{qs}"
        try:
            raw = self._http_get_json(url)
            parsed: dict[str, dict[str, Any]] = {}
            if isinstance(raw, list):
                for entry in raw:
                    if not isinstance(entry, dict):
                        continue
                    icao = str(entry.get("icaoId") or "").upper().strip()
                    if not icao:
                        continue
                    parsed[icao] = {
                        "raw": str(entry.get("rawOb") or ""),
                        "flt_cat": str(entry.get("fltCat") or ""),
                        "temp_c": entry.get("temp"),
                        "dewp_c": entry.get("dewp"),
                        "wdir": entry.get("wdir"),
                        "wspd_kt": entry.get("wspd"),
                        "qnh_hpa": entry.get("altim"),
                        "report_time": str(entry.get("reportTime") or ""),
                    }
            with self._lock:
                self._metars.update(parsed)
                self._updated_at = datetime.now(timezone.utc).isoformat()
                self._last_fetch_mono = now
                self._last_error = None
        except Exception as exc:
            logger.warning("METAR refresh failed: %s", exc)
            with self._lock:
                self._last_error = str(exc)
        return self.get_airports()

    def get_airports(self) -> dict[str, Any]:
        airports = self._sorted_airports()
        with self._lock:
            for ap in airports:
                ap["metar"] = self._metars.get(ap["icao"])
            return {
                "updated_at": self._updated_at,
                "error": self._last_error,
                "airports": airports,
            }
