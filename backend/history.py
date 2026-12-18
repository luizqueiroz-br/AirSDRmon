"""Persistent SQLite aircraft & route history store."""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import PROJECT_ROOT, ConfigManager

DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "history.db"
MIN_MOVE_DEG = 0.0018  # ~200 m
MIN_INTERVAL_SEC = 5.0


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class HistoryStore:
    """Thread-safe SQLite store recording seen aircraft and their flight route points."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH, config: ConfigManager | None = None) -> None:
        self.db_path = Path(db_path)
        self.config = config
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._last_pt: dict[str, tuple[float, float, float]] = {}  # icao -> (ts, lat, lon)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS flights (
                    icao TEXT PRIMARY KEY,
                    callsign TEXT,
                    country TEXT,
                    airline TEXT,
                    is_military INTEGER DEFAULT 0,
                    first_seen TEXT,
                    last_seen TEXT,
                    max_alt_ft INTEGER,
                    min_alt_ft INTEGER,
                    max_speed_kts INTEGER,
                    min_dist_km REAL,
                    max_dist_km REAL,
                    squawk TEXT,
                    messages INTEGER DEFAULT 0
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS route_points (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    icao TEXT NOT NULL,
                    ts REAL NOT NULL,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    alt_ft INTEGER
                )
                """
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_route_icao_ts ON route_points(icao, ts)")
            self._conn.commit()

    def _is_enabled(self) -> bool:
        if self.config is None:
            return True
        return bool(self.config.get().get("history", {}).get("log_enabled", True))

    def record(self, ac: dict[str, Any], dist_km: float | None = None) -> None:
        """Upsert aircraft metadata and append throttled route coordinates when enabled."""
        if not self._is_enabled():
            return
        icao = str(ac.get("icao") or "").strip().upper()
        if not icao:
            return

        now_iso = _utc_iso()
        now_ts = time.time()
        callsign = str(ac.get("callsign") or "").strip() or None
        country = str(ac.get("country") or "").strip() or None
        airline = str(ac.get("airline") or "").strip() or None
        is_mil = 1 if ac.get("is_military") else 0
        alt = ac.get("alt_ft")
        spd = ac.get("speed_kts")
        sqk = str(ac.get("squawk") or "").strip() or None
        msgs = int(ac.get("messages") or 1)
        lat = ac.get("lat")
        lon = ac.get("lon")

        with self._lock:
            row = self._conn.execute("SELECT * FROM flights WHERE icao = ?", (icao,)).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO flights (
                        icao, callsign, country, airline, is_military,
                        first_seen, last_seen, max_alt_ft, min_alt_ft,
                        max_speed_kts, min_dist_km, max_dist_km, squawk, messages
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        icao,
                        callsign,
                        country,
                        airline,
                        is_mil,
                        now_iso,
                        now_iso,
                        alt,
                        alt,
                        spd,
                        dist_km,
                        dist_km,
                        sqk,
                        msgs,
                    ),
                )
            else:
                new_cs = callsign or row["callsign"]
                new_country = country or row["country"]
                new_airline = airline or row["airline"]
                new_mil = max(int(row["is_military"] or 0), is_mil)
                new_sqk = sqk or row["squawk"]

                max_alt = row["max_alt_ft"]
                min_alt = row["min_alt_ft"]
                if alt is not None:
                    max_alt = alt if max_alt is None else max(max_alt, alt)
                    min_alt = alt if min_alt is None else min(min_alt, alt)

                max_spd = row["max_speed_kts"]
                if spd is not None:
                    max_spd = spd if max_spd is None else max(max_spd, spd)

                min_d = row["min_dist_km"]
                max_d = row["max_dist_km"]
                if dist_km is not None:
                    min_d = dist_km if min_d is None else min(min_d, dist_km)
                    max_d = dist_km if max_d is None else max(max_d, dist_km)

                new_msgs = max(int(row["messages"] or 0) + 1, msgs)

                self._conn.execute(
                    """
                    UPDATE flights SET
                        callsign = ?, country = ?, airline = ?, is_military = ?,
                        last_seen = ?, max_alt_ft = ?, min_alt_ft = ?,
                        max_speed_kts = ?, min_dist_km = ?, max_dist_km = ?,
                        squawk = ?, messages = ?
                    WHERE icao = ?
                    """,
                    (
                        new_cs,
                        new_country,
                        new_airline,
                        new_mil,
                        now_iso,
                        max_alt,
                        min_alt,
                        max_spd,
                        min_d,
                        max_d,
                        new_sqk,
                        new_msgs,
                        icao,
                    ),
                )

            if lat is not None and lon is not None:
                lat_f = float(lat)
                lon_f = float(lon)
                prev = self._last_pt.get(icao)
                should_add = (
                    prev is None
                    or abs(lat_f - prev[1]) >= MIN_MOVE_DEG
                    or abs(lon_f - prev[2]) >= MIN_MOVE_DEG
                    or (now_ts - prev[0]) >= MIN_INTERVAL_SEC
                )
                if should_add:
                    self._conn.execute(
                        "INSERT INTO route_points (icao, ts, lat, lon, alt_ft) VALUES (?, ?, ?, ?, ?)",
                        (icao, now_ts, round(lat_f, 5), round(lon_f, 5), alt),
                    )
                    self._last_pt[icao] = (now_ts, lat_f, lon_f)

            self._conn.commit()

    def count_flights(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM flights").fetchone()
            return int(row[0]) if row else 0

    def list_flights(self, limit: int = 100, include_routes: bool = True) -> dict[str, Any]:
        lim = max(1, min(1000, int(limit)))
        with self._lock:
            total_flights = int(self._conn.execute("SELECT COUNT(*) FROM flights").fetchone()[0])
            total_points = int(self._conn.execute("SELECT COUNT(*) FROM route_points").fetchone()[0])
            rows = self._conn.execute(
                "SELECT * FROM flights ORDER BY last_seen DESC LIMIT ?",
                (lim,),
            ).fetchall()

            flights: list[dict[str, Any]] = []
            for r in rows:
                icao = r["icao"]
                route: list[list[float | int | None]] = []
                if include_routes:
                    pts = self._conn.execute(
                        "SELECT lat, lon, alt_ft FROM route_points WHERE icao = ? ORDER BY ts ASC, id ASC",
                        (icao,),
                    ).fetchall()
                    route = [[p["lat"], p["lon"], p["alt_ft"]] for p in pts]
                    pts_count = len(route)
                else:
                    pts_count = int(
                        self._conn.execute("SELECT COUNT(*) FROM route_points WHERE icao = ?", (icao,)).fetchone()[0]
                    )

                flights.append(
                    {
                        "icao": icao,
                        "callsign": r["callsign"] or "",
                        "country": r["country"] or "",
                        "airline": r["airline"] or "",
                        "is_military": bool(r["is_military"]),
                        "first_seen": r["first_seen"],
                        "last_seen": r["last_seen"],
                        "max_alt_ft": r["max_alt_ft"],
                        "min_alt_ft": r["min_alt_ft"],
                        "max_speed_kts": r["max_speed_kts"],
                        "min_dist_km": round(r["min_dist_km"], 1) if r["min_dist_km"] is not None else None,
                        "max_dist_km": round(r["max_dist_km"], 1) if r["max_dist_km"] is not None else None,
                        "squawk": r["squawk"] or "",
                        "messages": int(r["messages"] or 0),
                        "points_count": pts_count,
                        "route": route,
                    }
                )

            return {
                "total_flights": total_flights,
                "total_points": total_points,
                "flights": flights,
            }

    def export_geojson(self, limit: int = 500) -> dict[str, Any]:
        data = self.list_flights(limit=limit, include_routes=True)
        features: list[dict[str, Any]] = []
        for fl in data["flights"]:
            route = fl.get("route") or []
            props = {k: v for k, v in fl.items() if k != "route"}
            if len(route) >= 2:
                geom: dict[str, Any] = {
                    "type": "LineString",
                    "coordinates": [[p[1], p[0], p[2] or 0] for p in route],
                }
            elif len(route) == 1:
                p = route[0]
                geom = {"type": "Point", "coordinates": [p[1], p[0], p[2] or 0]}
            else:
                continue
            features.append({"type": "Feature", "properties": props, "geometry": geom})
        return {"type": "FeatureCollection", "features": features}

    def delete_flight(self, icao: str) -> bool:
        clean = icao.strip().upper()
        with self._lock:
            self._conn.execute("DELETE FROM route_points WHERE icao = ?", (clean,))
            cur = self._conn.execute("DELETE FROM flights WHERE icao = ?", (clean,))
            self._last_pt.pop(clean, None)
            self._conn.commit()
            return cur.rowcount > 0

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM route_points")
            self._conn.execute("DELETE FROM flights")
            self._last_pt.clear()
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
