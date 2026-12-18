"""ADS-B DF17/DF18 message decoder (pyModeS v3) and regional aircraft tracker."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import pyModeS as pms

from backend.aircraft_db import lookup_aircraft_info

EARTH_RADIUS_KM = 6371.0
MAX_RANGE_SANITY_KM = 350.0
GLOBAL_CPR_MAX_AGE_SEC = 10.0
POLAR_SECTORS = 72  # 5 degrees per sector


def _project_bearing_km(lat: float, lon: float, bearing_deg: float, dist_km: float) -> tuple[float, float]:
    ang = dist_km / EARTH_RADIUS_KM
    brg = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    lat2 = math.asin(math.sin(lat1) * math.cos(ang) + math.cos(lat1) * math.sin(ang) * math.cos(brg))
    lon2 = lon1 + math.atan2(
        math.sin(brg) * math.sin(ang) * math.cos(lat1),
        math.cos(ang) - math.sin(lat1) * math.sin(lat2),
    )
    return round(math.degrees(lat2), 5), round(math.degrees(lon2), 5)


def haversine_km_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    """Return (distance_km, initial_bearing_deg) from point 1 to point 2."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)

    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    dist_km = EARTH_RADIUS_KM * c

    y = math.sin(dlam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    bearing = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return dist_km, bearing


class ADSBDecoder:
    """Decodes Mode-S DF17/DF18 hex messages with global & local CPR position resolution."""

    def __init__(self, home_lat: float = -23.5505, home_lon: float = -46.6333) -> None:
        self._lock = threading.Lock()
        self.home_lat = float(home_lat)
        self.home_lon = float(home_lon)
        # Per-ICAO latest even/odd airborne position frames: {icao: {0: (hex, ts), 1: (hex, ts)}}
        self._cpr_cache: dict[str, dict[int, tuple[str, float]]] = {}

    def set_home(self, home_lat: float, home_lon: float) -> None:
        with self._lock:
            self.home_lat = float(home_lat)
            self.home_lon = float(home_lon)

    def decode(self, hex_msg: str, signal_db: float | None = None, timestamp: float | None = None) -> dict[str, Any] | None:
        """Decode a 28-char DF17/DF18 or 14-char DF4/DF5 hex message into an aircraft update dict."""
        clean = hex_msg.strip().upper()
        if len(clean) not in (14, 28):
            return None

        now = time.monotonic() if timestamp is None else float(timestamp)
        with self._lock:
            home_lat, home_lon = self.home_lat, self.home_lon

        # Short 56-bit Mode-S frames (DF4 altitude / DF5 squawk)
        if len(clean) == 14:
            try:
                decoded = pms.decode(clean)
            except Exception:
                return None
            if not decoded or decoded.get("df") not in (4, 5):
                return None
            icao = decoded.get("icao")
            if not icao:
                return None
            update: dict[str, Any] = {"icao": str(icao).upper()}
            if signal_db is not None:
                update["signal_db"] = round(float(signal_db), 1)
            if decoded.get("squawk"):
                update["squawk"] = str(decoded["squawk"])
            if decoded.get("altitude") is not None:
                try:
                    update["alt_ft"] = int(decoded["altitude"])
                except (TypeError, ValueError):
                    pass
            return update

        try:
            decoded = pms.decode(clean, reference=(home_lat, home_lon))
        except Exception:
            return None

        if not decoded:
            return None

        df = decoded.get("df")
        if df not in (17, 18):
            return None
        if decoded.get("crc_valid") is False:
            return None

        icao = decoded.get("icao")
        if not icao:
            return None

        update: dict[str, Any] = {"icao": str(icao).upper()}
        if signal_db is not None:
            update["signal_db"] = round(float(signal_db), 1)

        tc = decoded.get("typecode")

        # Callsign / Identification (TC 1-4)
        callsign = decoded.get("callsign")
        if callsign:
            cs = str(callsign).strip()
            if cs:
                update["callsign"] = cs

        if decoded.get("category") is not None:
            update["category"] = decoded.get("category")

        # Altitude (TC 9-18 barometric, TC 20-22 GNSS)
        alt = decoded.get("altitude")
        if alt is not None:
            try:
                update["alt_ft"] = int(alt)
            except (TypeError, ValueError):
                pass

        # Velocity (TC 19)
        gs = decoded.get("groundspeed")
        if gs is not None:
            try:
                update["speed_kts"] = int(round(float(gs)))
            except (TypeError, ValueError):
                pass

        track = decoded.get("track")
        if track is not None:
            try:
                update["heading_deg"] = round(float(track) % 360.0, 1)
            except (TypeError, ValueError):
                pass

        vr = decoded.get("vertical_rate")
        if vr is not None:
            try:
                update["vrate_fpm"] = int(round(float(vr)))
            except (TypeError, ValueError):
                pass

        squawk = decoded.get("squawk")
        if squawk:
            update["squawk"] = str(squawk)

        # CPR position (TC 9-18 airborne, TC 20-22 GNSS airborne)
        if tc is not None and 9 <= tc <= 22 and tc != 19 and decoded.get("cpr_format") in (0, 1):
            cpr_fmt = int(decoded["cpr_format"])
            other_fmt = 1 - cpr_fmt
            lat: float | None = None
            lon: float | None = None

            with self._lock:
                slot = self._cpr_cache.setdefault(update["icao"], {})
                slot[cpr_fmt] = (clean, now)
                other = slot.get(other_fmt)

            # Prefer global CPR when matching even/odd frame is recent
            if other is not None and abs(now - other[1]) <= GLOBAL_CPR_MAX_AGE_SEC:
                other_hex, other_ts = other
                try:
                    pair = pms.decode([other_hex, clean], timestamps=[other_ts, now])
                    if pair and len(pair) == 2:
                        p = pair[1]
                        if p.get("latitude") is not None and p.get("longitude") is not None:
                            lat = float(p["latitude"])
                            lon = float(p["longitude"])
                except Exception:
                    lat = None
                    lon = None

            # Fallback to local single-frame CPR using receiver coordinates
            if lat is None or lon is None:
                ref_lat = decoded.get("latitude")
                ref_lon = decoded.get("longitude")
                if ref_lat is not None and ref_lon is not None:
                    lat = float(ref_lat)
                    lon = float(ref_lon)

            if lat is not None and lon is not None:
                dist_km, _ = haversine_km_bearing(home_lat, home_lon, lat, lon)
                if dist_km <= MAX_RANGE_SANITY_KM:
                    update["lat"] = round(lat, 5)
                    update["lon"] = round(lon, 5)

        return update


@dataclass
class _TrackedAircraft:
    icao: str
    callsign: str | None = None
    lat: float | None = None
    lon: float | None = None
    alt_ft: int | None = None
    speed_kts: int | None = None
    heading_deg: float | None = None
    vrate_fpm: int | None = None
    squawk: str | None = None
    signal_db: float | None = None
    category: int | None = None
    first_seen: float = field(default_factory=time.monotonic)
    first_seen_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    last_seen: float = field(default_factory=time.monotonic)
    messages: int = 0
    trail: deque[list[float]] = field(default_factory=lambda: deque(maxlen=60))


class AircraftTracker:
    """Thread-safe regional aircraft state store with trails and telemetry metrics."""

    def __init__(
        self,
        home_lat: float = -23.5505,
        home_lon: float = -46.6333,
        stale_timeout_sec: float = 120.0,
        hold_on_audio_sec: float = 300.0,
        on_aircraft_update: Callable[[dict[str, Any], float | None], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.home_lat = float(home_lat)
        self.home_lon = float(home_lon)
        self.stale_timeout_sec = float(stale_timeout_sec)
        self.hold_on_audio_sec = float(hold_on_audio_sec)
        self._on_aircraft_update = on_aircraft_update
        self._preserve_on_standby = False
        self._aircraft: dict[str, _TrackedAircraft] = {}
        self._session_aircraft: dict[str, dict[str, Any]] = {}
        self._msg_times: deque[float] = deque()
        self._total_messages = 0
        self._max_range_km = 0.0
        self._polar_max_km: list[float] = [0.0] * POLAR_SECTORS

    def set_home(self, home_lat: float, home_lon: float) -> None:
        with self._lock:
            self.home_lat = float(home_lat)
            self.home_lon = float(home_lon)

    def update_timeouts(self, stale_timeout_sec: float | None = None, hold_on_audio_sec: float | None = None) -> None:
        with self._lock:
            if stale_timeout_sec is not None:
                self.stale_timeout_sec = max(10.0, float(stale_timeout_sec))
            if hold_on_audio_sec is not None:
                self.hold_on_audio_sec = max(10.0, float(hold_on_audio_sec))

    def get_session_records(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._session_aircraft.values()]

    def clear_session(self) -> None:
        with self._lock:
            self._session_aircraft.clear()

    def reset_polar(self) -> None:
        with self._lock:
            self._polar_max_km = [0.0] * POLAR_SECTORS

    def known_icaos(self) -> set[str]:
        with self._lock:
            return set(self._aircraft.keys())

    def set_preserve_on_standby(self, preserve: bool) -> None:
        with self._lock:
            self._preserve_on_standby = bool(preserve)

    def clear(self) -> None:
        with self._lock:
            self._aircraft.clear()
            self._msg_times.clear()
            self._max_range_km = 0.0

    def record_raw_message(self, count: int = 1, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            for _ in range(count):
                self._msg_times.append(ts)
            self._total_messages += count
            self._trim_msg_times_unlocked(ts)

    def _trim_msg_times_unlocked(self, now: float) -> None:
        cutoff = now - 10.0
        while self._msg_times and self._msg_times[0] < cutoff:
            self._msg_times.popleft()

    def update_aircraft(self, data: dict[str, Any], msg_count_inc: int = 1, now: float | None = None) -> None:
        icao = str(data.get("icao", "")).upper().strip()
        if not icao:
            return
        ts = time.monotonic() if now is None else float(now)

        with self._lock:
            ac = self._aircraft.get(icao)
            if ac is None:
                ac = _TrackedAircraft(icao=icao, first_seen=ts, last_seen=ts)
                self._aircraft[icao] = ac

            ac.last_seen = ts
            ac.messages += msg_count_inc

            for key in ("callsign", "alt_ft", "speed_kts", "heading_deg", "vrate_fpm", "squawk", "signal_db", "category"):
                if data.get(key) is not None:
                    setattr(ac, key, data[key])

            lat = data.get("lat")
            lon = data.get("lon")
            if lat is not None and lon is not None:
                lat_f = float(lat)
                lon_f = float(lon)
                ac.lat = lat_f
                ac.lon = lon_f
                dist_km, brg_deg = haversine_km_bearing(self.home_lat, self.home_lon, lat_f, lon_f)
                if dist_km <= MAX_RANGE_SANITY_KM:
                    if dist_km > self._max_range_km:
                        self._max_range_km = dist_km
                    sector = int(brg_deg // (360.0 / POLAR_SECTORS)) % POLAR_SECTORS
                    if dist_km > self._polar_max_km[sector]:
                        self._polar_max_km[sector] = round(dist_km, 1)
                alt_val = float(ac.alt_ft) if ac.alt_ft is not None else 0.0
                if not ac.trail or abs(ac.trail[-1][0] - lat_f) > 0.0004 or abs(ac.trail[-1][1] - lon_f) > 0.0004:
                    ac.trail.append([round(lat_f, 5), round(lon_f, 5), alt_val])
                # Persist positioned aircraft for WDGWars upload even after radar prune()
                self._session_aircraft[icao] = {
                    "icao": ac.icao,
                    "callsign": ac.callsign or "",
                    "lat": ac.lat,
                    "lon": ac.lon,
                    "alt_ft": ac.alt_ft,
                    "speed_kts": ac.speed_kts,
                    "heading_deg": ac.heading_deg,
                    "first_seen_utc": ac.first_seen_utc,
                }

            for _ in range(msg_count_inc):
                self._msg_times.append(ts)
            self._total_messages += msg_count_inc
            self._trim_msg_times_unlocked(ts)

            cb = self._on_aircraft_update
            cb_payload: dict[str, Any] | None = None
            cb_dist: float | None = None
            if cb is not None:
                info = lookup_aircraft_info(ac.icao, ac.callsign)
                if ac.lat is not None and ac.lon is not None:
                    cb_dist, _ = haversine_km_bearing(self.home_lat, self.home_lon, ac.lat, ac.lon)
                    cb_dist = round(cb_dist, 1)
                cb_payload = {
                    "icao": ac.icao,
                    "callsign": ac.callsign,
                    "country": info["country"],
                    "airline": info["airline"],
                    "is_military": info["is_military"],
                    "lat": ac.lat,
                    "lon": ac.lon,
                    "alt_ft": ac.alt_ft,
                    "speed_kts": ac.speed_kts,
                    "squawk": ac.squawk,
                    "messages": ac.messages,
                }

        if cb is not None and cb_payload is not None:
            try:
                cb(cb_payload, cb_dist)
            except Exception:
                pass

    def prune(self, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            timeout = self.hold_on_audio_sec if self._preserve_on_standby else self.stale_timeout_sec
            expired = [icao for icao, ac in self._aircraft.items() if (ts - ac.last_seen) > timeout]
            for icao in expired:
                del self._aircraft[icao]
            self._trim_msg_times_unlocked(ts)
            return len(expired)

    def get_snapshot(self, now: float | None = None) -> dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._trim_msg_times_unlocked(ts)
            home_lat = self.home_lat
            home_lon = self.home_lon
            msg_rate = round(len(self._msg_times) / 10.0, 1)

            items: list[dict[str, Any]] = []
            for ac in self._aircraft.values():
                dist_km: float | None = None
                bearing_deg: float | None = None
                if ac.lat is not None and ac.lon is not None:
                    d, b = haversine_km_bearing(home_lat, home_lon, ac.lat, ac.lon)
                    dist_km = round(d, 1)
                    bearing_deg = round(b, 1)
                info = lookup_aircraft_info(ac.icao, ac.callsign)
                items.append(
                    {
                        "icao": ac.icao,
                        "callsign": ac.callsign,
                        "country": info["country"],
                        "airline": info["airline"],
                        "is_military": info["is_military"],
                        "lat": ac.lat,
                        "lon": ac.lon,
                        "alt_ft": ac.alt_ft,
                        "speed_kts": ac.speed_kts,
                        "heading_deg": ac.heading_deg,
                        "vrate_fpm": ac.vrate_fpm,
                        "squawk": ac.squawk,
                        "signal_db": ac.signal_db,
                        "distance_km": dist_km,
                        "bearing_deg": bearing_deg,
                        "messages": ac.messages,
                        "age_sec": int(max(0.0, ts - ac.last_seen)),
                        "trail": list(ac.trail),
                    }
                )

            polar_pts: list[list[float]] = []
            if any(d > 0.0 for d in self._polar_max_km):
                step_deg = 360.0 / POLAR_SECTORS
                for idx, d_km in enumerate(self._polar_max_km):
                    brg = (idx + 0.5) * step_deg
                    plat, plon = _project_bearing_km(home_lat, home_lon, brg, max(d_km, 0.5))
                    polar_pts.append([plat, plon, round(d_km, 1)])

            items.sort(key=lambda a: (a["distance_km"] is None, a["distance_km"] if a["distance_km"] is not None else 9999.0))
            return {
                "count": len(items),
                "messages_per_sec": msg_rate,
                "total_messages": self._total_messages,
                "max_range_km": round(self._max_range_km, 1),
                "home_lat": home_lat,
                "home_lon": home_lon,
                "preserve_on_standby": self._preserve_on_standby,
                "polar_range": polar_pts,
                "aircraft": items,
            }
