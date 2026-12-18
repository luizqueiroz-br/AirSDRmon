"""WDGWars (wdgwars.pl) ADS-B upload integration using official gungnir v0.6.2 transport."""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

import gungnir

from backend.adsb.decoder import AircraftTracker
from backend.config import ConfigManager
from backend.event_log import EventLog

logger = logging.getLogger(__name__)

ICAO_RE = re.compile(r"^[0-9A-F]{6}$")
HOLDS_TOOL = "airsdrmon"
HOLDS_SLOT = "adsb"
# gungnir identifies the ADS-B feeder wire protocol
GUNGNIR_TOOL_NAME = "muninn"
GUNGNIR_TOOL_VERSION = "2.7.0"


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def build_wdgwars_records(raw_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize aircraft records into the exact WDGWars/Muninn ADS-B schema.

    Preserves leading zeros on 6-character Mode-S ICAO hex codes and drops
    any record without valid lat/lon coordinates or valid 24-bit hex ICAO.
    """
    out: list[dict[str, Any]] = []
    for r in raw_records:
        lat = r.get("lat")
        lon = r.get("lon")
        if lat is None or lon is None:
            continue
        try:
            lat_f = float(lat)
            lon_f = float(lon)
        except (TypeError, ValueError):
            continue
        if not (-90.0 <= lat_f <= 90.0) or not (-180.0 <= lon_f <= 180.0):
            continue

        icao = str(r.get("icao") or "").strip().upper()
        if not ICAO_RE.match(icao):
            continue

        def _int_or_zero(val: Any) -> int:
            if val is None:
                return 0
            try:
                return int(round(float(val)))
            except (TypeError, ValueError):
                return 0

        out.append(
            {
                "icao": icao,
                "callsign": str(r.get("callsign") or "").strip(),
                "lat": round(lat_f, 6),
                "lon": round(lon_f, 6),
                "alt_ft": _int_or_zero(r.get("alt_ft")),
                "speed_kt": _int_or_zero(r.get("speed_kts") if "speed_kts" in r else r.get("speed_kt")),
                "heading": _int_or_zero(r.get("heading_deg") if "heading_deg" in r else r.get("heading")),
                "first_seen": str(r.get("first_seen_utc") or r.get("first_seen") or _utc_now_str()),
                "type": "ADSB",
            }
        )
    return out


def to_dump1090_fa_json(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert normalized WDGWars records into dump1090-fa / .wdgwars.json format."""
    aircraft: list[dict[str, Any]] = []
    for r in records:
        item: dict[str, Any] = {
            "hex": r["icao"].lower(),
            "lat": r["lat"],
            "lon": r["lon"],
            "alt_baro": r.get("alt_ft", 0),
            "gs": r.get("speed_kt", 0),
            "track": r.get("heading", 0),
            "seen": 0,
            "seen_pos": 0,
            "messages": 1,
        }
        cs = (r.get("callsign") or "").strip()
        if cs:
            item["flight"] = cs
        aircraft.append(item)
    return {
        "now": time.time(),
        "messages": len(aircraft),
        "aircraft": aircraft,
    }


class _LogCapture(logging.Handler):
    """Temporary handler to capture gungnir log messages cleanly for the GUI."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(record.getMessage())
        except Exception:
            pass


def _capture_gungnir_logs(fn):
    gungnir_logger = logging.getLogger("gungnir")
    prev_level = gungnir_logger.level
    handler = _LogCapture()
    gungnir_logger.addHandler(handler)
    if prev_level == logging.NOTSET or prev_level > logging.INFO:
        gungnir_logger.setLevel(logging.INFO)
    try:
        rc = fn()
        return rc, handler.lines
    finally:
        gungnir_logger.removeHandler(handler)
        gungnir_logger.setLevel(prev_level)


def _scrub(text: str, key: str) -> str:
    if not key:
        return text
    try:
        return gungnir.keys.scrub(text, key)
    except Exception:
        return text.replace(key, "***")


class WDGWarsService:
    """Manages WDGWars key testing, HMAC-signed uploads, holds, and session exports."""

    def __init__(self, config: ConfigManager, tracker: AircraftTracker, event_log: EventLog | None = None) -> None:
        self.config = config
        self.tracker = tracker
        self._event_log = event_log
        self._lock = threading.Lock()
        self._upload_lock = threading.Lock()
        self._last_upload_at: str | None = None
        self._last_ok: bool | None = None
        self._last_message: str = "Nenhum envio realizado nesta sessão."
        self._last_sent_count: int = 0
        self._total_uploaded: int = 0
        self._uploading: bool = False

    def get_status(self) -> dict[str, Any]:
        cfg = self.config.get().get("wdgwars", {})
        api_key = str(cfg.get("api_key") or "").strip()
        session_count = len(self.tracker.get_session_records())
        with self._lock:
            return {
                "has_api_key": bool(api_key),
                "api_url": str(cfg.get("api_url") or gungnir.DEFAULT_API_URL),
                "auto_upload": bool(cfg.get("auto_upload", False)),
                "interval_minutes": int(cfg.get("interval_minutes", 5)),
                "skip_unchanged": bool(cfg.get("skip_unchanged", True)),
                "session_aircraft_count": session_count,
                "uploading": self._uploading,
                "last_upload_at": self._last_upload_at,
                "last_ok": self._last_ok,
                "last_message": self._last_message,
                "last_sent_count": self._last_sent_count,
                "total_uploaded": self._total_uploaded,
            }

    def get_summary(self) -> dict[str, Any]:
        cfg = self.config.get().get("wdgwars", {})
        with self._lock:
            return {
                "session_count": len(self.tracker.get_session_records()),
                "has_api_key": bool(str(cfg.get("api_key") or "").strip()),
                "auto_upload": bool(cfg.get("auto_upload", False)),
                "last_upload_at": self._last_upload_at,
                "last_ok": self._last_ok,
                "uploading": self._uploading,
            }

    def export_dump1090_json(self) -> dict[str, Any]:
        records = build_wdgwars_records(self.tracker.get_session_records())
        return to_dump1090_fa_json(records)

    def test_api_key(self, api_key: str | None = None) -> dict[str, Any]:
        cfg = self.config.get().get("wdgwars", {})
        key = str(api_key if api_key is not None else cfg.get("api_key", "")).strip()
        if not key:
            return {"ok": False, "message": "Informe a API Key do WDGWars antes de testar."}

        try:
            rc, lines = _capture_gungnir_logs(
                lambda: gungnir.transport.whoami(
                    GUNGNIR_TOOL_NAME,
                    GUNGNIR_TOOL_VERSION,
                    gungnir.ME_API_URL,
                    key,
                )
            )
            msg = _scrub(" | ".join(lines) if lines else ("Chave válida!" if rc == 0 else "Chave rejeitada."), key)
            if self._event_log:
                self._event_log.add("wdg", f"Teste API Key: {msg}", "ok" if rc == 0 else "error")
            return {"ok": rc == 0, "message": msg}
        except Exception as exc:
            return {"ok": False, "message": _scrub(f"Falha ao testar chave: {exc}", key)}

    def reset_holds(self) -> dict[str, Any]:
        if not hasattr(gungnir, "holds"):
            return {"ok": True, "removed": 0, "message": "Sem cache de envios para limpar."}
        try:
            removed = gungnir.holds.reset(HOLDS_TOOL)
            msg = f"Histórico de envios resetado ({len(removed)} arquivo(s) removido(s))."
            if self._event_log:
                self._event_log.add("wdg", msg, "info")
            return {
                "ok": True,
                "removed": len(removed),
                "message": msg,
            }
        except Exception as exc:
            return {"ok": False, "removed": 0, "message": f"Erro ao resetar histórico: {exc}"}

    def upload_now(self, dry_run: bool = False) -> dict[str, Any]:
        if not self._upload_lock.acquire(blocking=False):
            return {"ok": False, "status": "busy", "message": "Já existe um envio em andamento."}

        try:
            with self._lock:
                self._uploading = True

            cfg = self.config.get().get("wdgwars", {})
            api_key = str(cfg.get("api_key") or "").strip()
            api_url = str(cfg.get("api_url") or gungnir.DEFAULT_API_URL).strip() or gungnir.DEFAULT_API_URL
            skip_unchanged = bool(cfg.get("skip_unchanged", True))

            if not api_key and not dry_run:
                return self._record_result(
                    ok=False,
                    status="no_key",
                    message="Configure sua API Key do WDGWars na aba WDGWars antes de enviar.",
                    sent_count=0,
                    update_ts=False,
                )

            records = build_wdgwars_records(self.tracker.get_session_records())
            if not records:
                return self._record_result(
                    ok=False,
                    status="empty",
                    message="Nenhuma aeronave real com posição captada ainda nesta sessão.",
                    sent_count=0,
                    update_ts=False,
                )

            now = time.time()
            to_send = records
            gated = skip_unchanged and hasattr(gungnir, "holds") and not dry_run and bool(api_key)
            scope = ""
            if gated:
                scope = gungnir.holds.scoped(HOLDS_TOOL, api_key)
                state = gungnir.holds.prune(gungnir.holds.load(scope), now)
                to_send = gungnir.holds.unheld(records, HOLDS_SLOT, state, now)
                if not to_send:
                    return self._record_result(
                        ok=True,
                        status="skipped",
                        message=f"Nada novo para enviar ({len(records)} aeronave(s) já enviada(s) recentemente).",
                        sent_count=0,
                        update_ts=True,
                    )

            rc, lines = _capture_gungnir_logs(
                lambda: gungnir.transport.send(
                    GUNGNIR_TOOL_NAME,
                    GUNGNIR_TOOL_VERSION,
                    api_url,
                    api_key or "DRY_RUN_KEY",
                    aircraft=to_send,
                    batch_size=500,
                    dry_run=dry_run,
                )
            )
            log_text = _scrub(" | ".join(lines), api_key)

            if rc == 0:
                if gated:
                    gungnir.holds.record_sent(scope, to_send, HOLDS_SLOT, now, gungnir.holds.ACCEPTED_TTL)
                prefix = "Dry-run concluído" if dry_run else "Envio concluído"
                msg = f"{prefix}: {len(to_send)} aeronave(s)." + (f" ({log_text})" if log_text else "")
                return self._record_result(
                    ok=True,
                    status="dry_run" if dry_run else "ok",
                    message=msg,
                    sent_count=len(to_send),
                    update_ts=not dry_run,
                    add_total=0 if dry_run else len(to_send),
                )

            msg = f"Falha no envio: {log_text or 'erro retornado pelo servidor.'}"
            return self._record_result(ok=False, status="error", message=msg, sent_count=0, update_ts=True)
        except Exception as exc:
            cfg = self.config.get().get("wdgwars", {})
            key = str(cfg.get("api_key") or "")
            return self._record_result(
                ok=False,
                status="error",
                message=_scrub(f"Erro no envio: {exc}", key),
                sent_count=0,
                update_ts=True,
            )
        finally:
            with self._lock:
                self._uploading = False
            self._upload_lock.release()

    def _record_result(
        self,
        *,
        ok: bool,
        status: str,
        message: str,
        sent_count: int,
        update_ts: bool,
        add_total: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            if update_ts:
                self._last_upload_at = datetime.now(timezone.utc).isoformat()
            self._last_ok = ok
            self._last_message = message
            self._last_sent_count = sent_count
            self._total_uploaded += add_total
        if self._event_log:
            lvl = "ok" if ok and status in ("ok", "dry_run") else ("info" if ok else "warn")
            self._event_log.add("wdg", message, lvl)
        return {
            "ok": ok,
            "status": status,
            "message": message,
            "sent_count": sent_count,
        }
