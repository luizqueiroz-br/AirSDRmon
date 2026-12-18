"""Smart real-time aircraft alert engine (Emergency Squawk, Proximity, Military)."""

from __future__ import annotations

import threading
import time
from typing import Any

from backend.config import ConfigManager
from backend.event_log import EventLog

EMERGENCY_SQUAWKS: dict[str, str] = {
    "7700": "EMERGÊNCIA 7700",
    "7600": "FALHA DE RÁDIO 7600",
    "7500": "SEQUESTRO / INTERF. 7500",
}


class AlertEngine:
    """Evaluates live aircraft against emergency, proximity, and military rules."""

    def __init__(self, config: ConfigManager, event_log: EventLog | None = None) -> None:
        self.config = config
        self._event_log = event_log
        self._lock = threading.Lock()
        self._cooldown_ts: dict[tuple[str, str], float] = {}
        self.cooldown_sec = 300.0  # Log each (icao, alert_type) at most once every 5 min

    def _should_log(self, icao: str, alert_type: str, now: float) -> bool:
        key = (icao, alert_type)
        with self._lock:
            last = self._cooldown_ts.get(key)
            if last is not None and (now - last) < self.cooldown_sec:
                return False
            self._cooldown_ts[key] = now
            # Occasional cleanup
            if len(self._cooldown_ts) > 500:
                cutoff = now - self.cooldown_sec * 2
                self._cooldown_ts = {k: v for k, v in self._cooldown_ts.items() if v >= cutoff}
            return True

    def evaluate(self, aircraft_list: list[dict[str, Any]], now: float | None = None) -> list[dict[str, Any]]:
        ts = time.monotonic() if now is None else float(now)
        cfg = self.config.get().get("alerts", {})
        emerg_on = bool(cfg.get("emergency_enabled", True))
        prox_on = bool(cfg.get("proximity_enabled", True))
        prox_km = float(cfg.get("proximity_km", 15.0))
        prox_alt = float(cfg.get("proximity_max_alt_ft", 5000))
        mil_on = bool(cfg.get("military_enabled", True))

        active: list[dict[str, Any]] = []
        for ac in aircraft_list:
            if (ac.get("age_sec") or 0) > 30:
                continue
            icao = str(ac.get("icao") or "")
            cs = str(ac.get("callsign") or icao)
            sq = str(ac.get("squawk") or "").strip()
            dist = ac.get("distance_km")
            alt = ac.get("alt_ft")

            # 1. Emergency Squawk
            if emerg_on and sq in EMERGENCY_SQUAWKS:
                title = EMERGENCY_SQUAWKS[sq]
                detail = f"{cs} ({icao}) transmitindo squawk {sq}"
                if alt is not None:
                    detail += f" • {alt} ft"
                active.append(
                    {
                        "id": f"{icao}_emergency",
                        "type": "emergency",
                        "severity": "critical",
                        "icao": icao,
                        "callsign": cs,
                        "title": title,
                        "detail": detail,
                    }
                )
                if self._event_log and self._should_log(icao, "emergency", ts):
                    self._event_log.add("adsb", f"ALERTA CRÍTICO: {title} — {detail}", "error")

            # 2. Proximity / Low Altitude
            if prox_on and dist is not None and dist <= prox_km and (alt is None or alt <= prox_alt):
                alt_txt = f"{alt} ft" if alt is not None else "alt N/D"
                detail = f"{cs} a {dist:.1f} km • {alt_txt}"
                active.append(
                    {
                        "id": f"{icao}_proximity",
                        "type": "proximity",
                        "severity": "warn",
                        "icao": icao,
                        "callsign": cs,
                        "title": "PROXIMIDADE",
                        "detail": detail,
                    }
                )
                if self._event_log and self._should_log(icao, "proximity", ts):
                    self._event_log.add("adsb", f"PROXIMIDADE: {detail}", "warn")

            # 3. Military / Government
            if mil_on and ac.get("is_military"):
                airline = ac.get("airline") or "Militar / GOV"
                detail = f"{cs} ({icao}) • {airline}"
                active.append(
                    {
                        "id": f"{icao}_military",
                        "type": "military",
                        "severity": "info",
                        "icao": icao,
                        "callsign": cs,
                        "title": "MILITAR / GOV",
                        "detail": detail,
                    }
                )
                if self._event_log and self._should_log(icao, "military", ts):
                    self._event_log.add("adsb", f"MILITAR: {detail}", "warn")

        rank = {"critical": 0, "warn": 1, "info": 2}
        active.sort(key=lambda x: rank.get(x["severity"], 9))
        return active
