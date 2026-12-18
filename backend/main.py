"""AirSDRmon FastAPI application, REST API, and real-time WebSockets."""

from __future__ import annotations

import asyncio
import logging
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.adsb.decoder import AircraftTracker
from backend.airports import AirportMetarService
from backend.alerts import AlertEngine
from backend.audio.recorder import TransmissionRecorder
from backend.config import PROJECT_ROOT, REGIONAL_PRESETS, VALID_MODES, ConfigManager
from backend.event_log import EventLog
from backend.history import HistoryStore
from backend.sdr_device import SDRController
from backend.wdgwars import WDGWarsService
from backend.weather import WeatherService

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("airsdrmon")

FRONTEND_DIR = PROJECT_ROOT / "frontend"


class ModeRequest(BaseModel):
    mode: str


class AudioTuneRequest(BaseModel):
    freq_mhz: float | None = Field(default=None, ge=118.0, le=137.0)
    label: str | None = Field(default=None, max_length=60)
    gain: float | None = Field(default=None, ge=0.0, le=49.6)
    squelch_db: float | None = Field(default=None, ge=-90.0, le=0.0)
    scanner_enabled: bool | None = None
    auto_record: bool | None = None
    dwell_ms: int | None = Field(default=None, ge=150, le=5000)
    scan_hold_sec: float | None = Field(default=None, ge=0.0, le=30.0)


class WDGKeyTestRequest(BaseModel):
    api_key: str | None = None


class WDGUploadRequest(BaseModel):
    dry_run: bool = False


class FrequencyCreateRequest(BaseModel):
    freq_mhz: float = Field(ge=118.0, le=137.0)
    label: str = Field(min_length=1, max_length=60)
    enabled: bool = True


class FrequencyPatchRequest(BaseModel):
    enabled: bool | None = None
    label: str | None = Field(default=None, max_length=60)


class AudioHub:
    """Broadcasts binary PCM chunks from background worker thread to WebSocket audio clients."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queues: set[asyncio.Queue[bytes]] = set()
        self._telemetry_clients: set[WebSocket] = set()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe_audio(self) -> asyncio.Queue[bytes]:
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=24)
        self._queues.add(q)
        return q

    def unsubscribe_audio(self, q: asyncio.Queue[bytes]) -> None:
        self._queues.discard(q)

    def publish_pcm(self, pcm: bytes) -> None:
        loop = self._loop
        if not loop or not self._queues or loop.is_closed():
            return

        def _enqueue() -> None:
            for q in list(self._queues):
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(pcm)
                except asyncio.QueueFull:
                    pass

        try:
            loop.call_soon_threadsafe(_enqueue)
        except RuntimeError:
            pass

    def register_telemetry(self, ws: WebSocket) -> None:
        self._telemetry_clients.add(ws)

    def unregister_telemetry(self, ws: WebSocket) -> None:
        self._telemetry_clients.discard(ws)

    def publish_event(self, payload: dict[str, Any]) -> None:
        loop = self._loop
        if not loop or not self._telemetry_clients or loop.is_closed():
            return

        async def _send_all() -> None:
            for ws in list(self._telemetry_clients):
                try:
                    await ws.send_json(payload)
                except Exception:
                    self._telemetry_clients.discard(ws)

        try:
            asyncio.run_coroutine_threadsafe(_send_all(), loop)
        except RuntimeError:
            pass


config_mgr = ConfigManager()
_cfg0 = config_mgr.get()
history_store = HistoryStore(config=config_mgr)
tracker = AircraftTracker(
    home_lat=_cfg0["home_lat"],
    home_lon=_cfg0["home_lon"],
    stale_timeout_sec=_cfg0["adsb"]["stale_timeout_sec"],
    hold_on_audio_sec=_cfg0["adsb"]["hold_on_audio_sec"],
    on_aircraft_update=history_store.record,
)
recorder = TransmissionRecorder()
event_log = EventLog(maxlen=300)
wdg_service = WDGWarsService(config_mgr, tracker, event_log=event_log)
weather_service = WeatherService(config_mgr, event_log=event_log)
airport_service = AirportMetarService(config_mgr)
alert_engine = AlertEngine(config_mgr, event_log=event_log)
hub = AudioHub()

controller = SDRController(
    config=config_mgr,
    tracker=tracker,
    recorder=recorder,
    on_pcm=hub.publish_pcm,
    on_recording=lambda entry: hub.publish_event({"type": "recording_saved", "recording": entry}),
    event_log=event_log,
)


async def _telemetry_loop() -> None:
    last_sent_log_id = event_log.latest_id()
    while True:
        await asyncio.sleep(0.25)
        if not hub._telemetry_clients:
            last_sent_log_id = event_log.latest_id()
            continue
        status = controller.get_status()
        new_logs = event_log.since(last_sent_log_id, limit=40)
        if new_logs:
            last_sent_log_id = new_logs[-1]["id"]
        snap = tracker.get_snapshot()
        payload = {
            "type": "telemetry",
            "mode": status["mode"],
            "transition_error": status["transition_error"],
            "hardware": status["hardware"],
            "adsb": status["adsb"],
            "audio": status["audio"],
            "aircraft": snap,
            "alerts": alert_engine.evaluate(snap["aircraft"]),
            "history_count": history_store.count_flights(),
            "wdgwars": wdg_service.get_summary(),
            "weather": weather_service.get_summary(),
            "logs": new_logs,
        }
        for ws in list(hub._telemetry_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                hub.unregister_telemetry(ws)


async def _wdgwars_auto_upload_loop() -> None:
    import time as _t

    last_run = _t.monotonic()
    while True:
        await asyncio.sleep(5.0)
        cfg = config_mgr.get().get("wdgwars", {})
        if not cfg.get("auto_upload", False):
            last_run = _t.monotonic()
            continue
        if not str(cfg.get("api_key") or "").strip():
            continue
        interval_sec = max(60.0, float(cfg.get("interval_minutes", 5)) * 60.0)
        if (_t.monotonic() - last_run) >= interval_sec:
            last_run = _t.monotonic()
            res = await asyncio.to_thread(wdg_service.upload_now, False)
            logger.info("WDGWars auto-upload: %s", res.get("message"))


async def _weather_refresh_loop() -> None:
    import time as _t

    # Short initial delay so TestClient startup/teardown never blocks on network
    await asyncio.sleep(0.6)
    last_run = 0.0
    while True:
        cfg = config_mgr.get().get("weather", {})
        if cfg.get("enabled", True):
            interval_sec = max(60.0, float(cfg.get("refresh_minutes", 10)) * 60.0)
            if last_run == 0.0 or (_t.monotonic() - last_run) >= interval_sec:
                last_run = _t.monotonic()
                await asyncio.to_thread(weather_service.refresh, False)
                await asyncio.to_thread(airport_service.refresh, False)
        await asyncio.sleep(5.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    loop = asyncio.get_running_loop()
    hub.bind_loop(loop)
    controller.start_initial()
    task = asyncio.create_task(_telemetry_loop())
    wdg_task = asyncio.create_task(_wdgwars_auto_upload_loop())
    wx_task = asyncio.create_task(_weather_refresh_loop())
    logger.info("AirSDRmon started in mode '%s'", controller.mode)
    try:
        yield
    finally:
        task.cancel()
        wdg_task.cancel()
        wx_task.cancel()
        for t in (task, wdg_task, wx_task):
            try:
                await t
            except asyncio.CancelledError:
                pass
        controller.stop_all()
        history_store.close()
        logger.info("AirSDRmon stopped cleanly")


app = FastAPI(title="AirSDRmon", version="1.0.0", lifespan=lifespan)

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend não encontrado.")
    return FileResponse(str(index_path))


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    status = controller.get_status()
    snap = tracker.get_snapshot()
    status["aircraft_count"] = snap["count"]
    status["history_count"] = history_store.count_flights()
    status["alerts"] = alert_engine.evaluate(snap["aircraft"])
    status["wdgwars"] = wdg_service.get_summary()
    status["weather"] = weather_service.get_summary()
    return status


@app.get("/api/config")
async def api_get_config() -> dict[str, Any]:
    return config_mgr.get()


@app.post("/api/config")
async def api_update_config(patch: dict[str, Any]) -> dict[str, Any]:
    # Prevent arbitrary mode mutations without going through /api/mode
    patch.pop("mode", None)
    updated = config_mgr.update(patch)
    controller.apply_home_location(updated["home_lat"], updated["home_lon"])
    weather_service.recompute_home(updated["home_lat"], updated["home_lon"])
    adsb_cfg = updated.get("adsb", {})
    if "adsb" in patch and isinstance(patch["adsb"], dict):
        if "gain" in patch["adsb"]:
            controller.apply_adsb_gain(float(adsb_cfg["gain"]))
        tracker.update_timeouts(
            stale_timeout_sec=adsb_cfg.get("stale_timeout_sec"),
            hold_on_audio_sec=adsb_cfg.get("hold_on_audio_sec"),
        )
    if "audio" in patch and isinstance(patch["audio"], dict):
        audio_patch = {
            k: v
            for k, v in patch["audio"].items()
            if k in ("freq_mhz", "label", "gain", "squelch_db", "scanner_enabled", "auto_record", "dwell_ms", "scan_hold_sec")
        }
        if audio_patch:
            controller.apply_audio_settings(**audio_patch)
    return updated


@app.post("/api/mode")
async def api_set_mode(req: ModeRequest) -> dict[str, Any]:
    mode = req.mode.strip().lower()
    if mode not in VALID_MODES:
        raise HTTPException(status_code=400, detail=f"Modo inválido. Use: {', '.join(VALID_MODES)}")
    return await controller.switch_mode(mode)


@app.get("/api/aircraft")
async def api_aircraft() -> dict[str, Any]:
    return tracker.get_snapshot()


@app.post("/api/audio/tune")
async def api_audio_tune(req: AudioTuneRequest) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    for key in ("freq_mhz", "label", "gain", "squelch_db", "scanner_enabled", "auto_record", "dwell_ms", "scan_hold_sec"):
        val = getattr(req, key)
        if val is not None:
            patch[key] = val
    if patch:
        config_mgr.update({"audio": patch})
        controller.apply_audio_settings(**patch)
    return controller.get_audio_state()


@app.get("/api/frequencies")
async def api_list_frequencies() -> dict[str, Any]:
    return {"frequencies": config_mgr.get().get("frequencies", [])}


@app.post("/api/frequencies")
async def api_add_frequency(req: FrequencyCreateRequest) -> dict[str, Any]:
    return config_mgr.add_frequency(req.freq_mhz, req.label, req.enabled)


@app.patch("/api/frequencies/{freq_id}")
async def api_patch_frequency(freq_id: str, req: FrequencyPatchRequest) -> dict[str, Any]:
    updated = config_mgr.update_frequency(freq_id, enabled=req.enabled, label=req.label)
    if not updated:
        raise HTTPException(status_code=404, detail="Frequência não encontrada.")
    return updated


@app.delete("/api/frequencies/{freq_id}")
async def api_delete_frequency(freq_id: str) -> dict[str, Any]:
    ok = config_mgr.delete_frequency(freq_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Frequência não encontrada.")
    return {"deleted": True, "id": freq_id}


@app.get("/api/presets")
async def api_list_presets() -> dict[str, Any]:
    return {
        "presets": {
            k: {"name": v["name"], "count": len(v["frequencies"]), "frequencies": v["frequencies"]}
            for k, v in REGIONAL_PRESETS.items()
        }
    }


@app.post("/api/presets/{region}")
async def api_apply_preset(region: str) -> dict[str, Any]:
    updated = config_mgr.apply_preset(region)
    if not updated:
        raise HTTPException(status_code=404, detail=f"Preset regional '{region}' não encontrado.")
    controller.apply_audio_settings(
        freq_mhz=updated["audio"]["freq_mhz"],
        label=updated["audio"]["label"],
    )
    return {"region": region.upper(), "config": updated}


@app.get("/api/recordings")
async def api_list_recordings() -> dict[str, Any]:
    return {"recordings": recorder.list_recordings()}


@app.get("/api/recordings/{filename}")
async def api_get_recording(filename: str) -> FileResponse:
    path = recorder.get_recording_path(filename)
    if not path:
        raise HTTPException(status_code=404, detail="Gravação não encontrada.")
    return FileResponse(str(path), media_type="audio/wav", filename=path.name)


@app.delete("/api/recordings/{filename}")
async def api_delete_recording(filename: str) -> dict[str, Any]:
    ok = recorder.delete_recording(filename)
    if not ok:
        raise HTTPException(status_code=404, detail="Gravação não encontrada.")
    return {"deleted": True, "filename": filename}


@app.post("/api/hardware/rescan")
async def api_rescan_hardware() -> dict[str, Any]:
    return controller.rescan_hardware()


@app.get("/api/wdgwars/status")
async def api_wdgwars_status() -> dict[str, Any]:
    return wdg_service.get_status()


@app.post("/api/wdgwars/test-key")
async def api_wdgwars_test_key(req: WDGKeyTestRequest) -> dict[str, Any]:
    return await asyncio.to_thread(wdg_service.test_api_key, req.api_key)


@app.post("/api/wdgwars/upload")
async def api_wdgwars_upload(req: WDGUploadRequest) -> dict[str, Any]:
    return await asyncio.to_thread(wdg_service.upload_now, req.dry_run)


@app.post("/api/wdgwars/reset-holds")
async def api_wdgwars_reset_holds() -> dict[str, Any]:
    return await asyncio.to_thread(wdg_service.reset_holds)


@app.post("/api/wdgwars/clear-session")
async def api_wdgwars_clear_session() -> dict[str, Any]:
    tracker.clear_session()
    return {"cleared": True, "session_aircraft_count": 0}


@app.get("/api/wdgwars/export")
async def api_wdgwars_export() -> Response:
    payload = wdg_service.export_dump1090_json()
    return Response(
        content=json.dumps(payload, indent=2, ensure_ascii=False),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="airsdrmon.wdgwars.json"'},
    )


@app.get("/api/weather")
async def api_weather() -> dict[str, Any]:
    return weather_service.get_bundle()


@app.post("/api/weather/refresh")
async def api_weather_refresh() -> dict[str, Any]:
    return await asyncio.to_thread(weather_service.refresh, True)


@app.get("/api/airports")
async def api_airports() -> dict[str, Any]:
    return airport_service.get_airports()


@app.post("/api/airports/refresh")
async def api_airports_refresh() -> dict[str, Any]:
    return await asyncio.to_thread(airport_service.refresh, True)


@app.post("/api/adsb/reset-polar")
async def api_reset_polar() -> dict[str, Any]:
    tracker.reset_polar()
    return {"reset": True}


@app.get("/api/history")
async def api_history() -> dict[str, Any]:
    lim = int(config_mgr.get().get("history", {}).get("max_flights_display", 100))
    return history_store.list_flights(limit=lim, include_routes=True)


@app.get("/api/history/export")
async def api_history_export() -> Response:
    geojson = history_store.export_geojson(limit=500)
    return Response(
        content=json.dumps(geojson, indent=2, ensure_ascii=False),
        media_type="application/geo+json",
        headers={"Content-Disposition": 'attachment; filename="airsdrmon_rotas.geojson"'},
    )


@app.delete("/api/history/{icao}")
async def api_history_delete(icao: str) -> dict[str, Any]:
    ok = history_store.delete_flight(icao)
    if not ok:
        raise HTTPException(status_code=404, detail="Aeronave não encontrada no histórico.")
    return {"deleted": True, "icao": icao.upper()}


@app.post("/api/history/clear")
async def api_history_clear() -> dict[str, Any]:
    history_store.clear()
    return {"cleared": True}


@app.get("/api/logs")
async def api_get_logs() -> dict[str, Any]:
    return {"logs": event_log.recent(150)}


@app.post("/api/logs/clear")
async def api_clear_logs() -> dict[str, Any]:
    event_log.clear()
    return {"cleared": True}


@app.websocket("/ws/telemetry")
async def ws_telemetry(ws: WebSocket) -> None:
    await ws.accept()
    hub.register_telemetry(ws)
    try:
        # Send immediate snapshot on connect
        status = controller.get_status()
        snap = tracker.get_snapshot()
        await ws.send_json(
            {
                "type": "telemetry",
                "mode": status["mode"],
                "transition_error": status["transition_error"],
                "hardware": status["hardware"],
                "adsb": status["adsb"],
                "audio": status["audio"],
                "aircraft": snap,
                "alerts": alert_engine.evaluate(snap["aircraft"]),
                "wdgwars": wdg_service.get_summary(),
                "weather": weather_service.get_summary(),
                "logs": event_log.recent(80),
            }
        )
        while True:
            await ws.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.unregister_telemetry(ws)


@app.websocket("/ws/audio")
async def ws_audio(ws: WebSocket) -> None:
    await ws.accept()
    q = hub.subscribe_audio()
    try:
        while True:
            pcm = await q.get()
            await ws.send_bytes(pcm)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.unsubscribe_audio(q)
