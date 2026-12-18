"""Integration tests for AirSDRmon FastAPI REST endpoints and WebSockets (real-hardware mode only)."""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from backend.main import app, config_mgr, hub


def test_api_rest_and_websockets() -> None:
    original_cfg = config_mgr.get()
    try:
        with TestClient(app) as client:
            # Index HTML has no simulator button
            r = client.get("/")
            assert r.status_code == 200
            assert "AirSDRmon" in r.text
            assert 'data-mode="simulator"' not in r.text

            # Status
            st = client.get("/api/status")
            assert st.status_code == 200
            body = st.json()
            assert body["mode"] == "adsb"
            assert "hardware" in body
            assert body["hardware"]["dll_loaded"] is True

            # Aircraft snapshot has zero simulated flights
            ac = client.get("/api/aircraft")
            assert ac.status_code == 200
            assert ac.json()["count"] == 0
            assert ac.json()["aircraft"] == []

            # Static Three.js + radar FX assets served cleanly
            assert client.get("/static/vendor/three/three.min.js").status_code == 200
            assert client.get("/static/radar-fx.js").status_code == 200

            # Config get/update (including WDGWars, radar FX, weather & live ADS-B/audio settings)
            cfg = client.get("/api/config").json()
            assert "home_lat" in cfg
            assert "wdgwars" in cfg
            assert "radar" in cfg
            assert "weather" in cfg
            assert cfg["radar"]["theme"] in ("cyan", "green", "amber")
            upd = client.post(
                "/api/config",
                json={
                    "home_lat": -22.9,
                    "home_lon": -43.2,
                    "adsb": {"stale_timeout_sec": 180},
                    "audio": {"dwell_ms": 400},
                    "wdgwars": {"auto_upload": False, "interval_minutes": 10},
                    "radar": {"theme": "green", "sweep_rpm": 8.0},
                    "weather": {"inmet_radius_km": 300},
                },
            )
            assert upd.status_code == 200
            assert upd.json()["home_lat"] == -22.9
            assert upd.json()["adsb"]["stale_timeout_sec"] == 180
            assert upd.json()["audio"]["dwell_ms"] == 400
            assert upd.json()["wdgwars"]["interval_minutes"] == 10
            assert upd.json()["radar"]["theme"] == "green"
            assert upd.json()["radar"]["sweep_rpm"] == 8.0
            assert upd.json()["weather"]["inmet_radius_km"] == 300

            # Weather & Airports & Polar Reset endpoints
            wx = client.get("/api/weather")
            assert wx.status_code == 200
            wx_body = wx.json()
            assert "inmet" in wx_body and "radar" in wx_body and "clouds_wms" in wx_body

            aps = client.get("/api/airports")
            assert aps.status_code == 200
            assert len(aps.json()["airports"]) >= 25

            rp = client.post("/api/adsb/reset-polar")
            assert rp.status_code == 200
            assert rp.json()["reset"] is True

            # History endpoints
            h_res = client.get("/api/history")
            assert h_res.status_code == 200
            assert "flights" in h_res.json()

            h_exp = client.get("/api/history/export")
            assert h_exp.status_code == 200
            assert h_exp.json()["type"] == "FeatureCollection"

            h_cfg = client.post("/api/config", json={"history": {"log_enabled": False, "show_routes_on_map": False}})
            assert h_cfg.status_code == 200
            assert h_cfg.json()["history"]["log_enabled"] is False
            assert h_cfg.json()["history"]["show_routes_on_map"] is False

            # WDGWars endpoints
            ws_st = client.get("/api/wdgwars/status")
            assert ws_st.status_code == 200
            assert ws_st.json()["session_aircraft_count"] == 0

            ws_exp = client.get("/api/wdgwars/export")
            assert ws_exp.status_code == 200
            assert "aircraft" in ws_exp.json()
            assert ws_exp.json()["aircraft"] == []

            ws_up = client.post("/api/wdgwars/upload", json={"dry_run": False})
            assert ws_up.status_code == 200
            assert ws_up.json()["ok"] is False

            # Audio tune
            tune = client.post(
                "/api/audio/tune",
                json={"freq_mhz": 127.15, "squelch_db": -38.0, "scanner_enabled": False},
            )
            assert tune.status_code == 200
            assert abs(tune.json()["freq_mhz"] - 127.15) < 0.001

            # Frequencies CRUD
            created = client.post(
                "/api/frequencies",
                json={"freq_mhz": 121.5, "label": "Teste Emerg", "enabled": True},
            )
            assert created.status_code == 200
            fid = created.json()["id"]

            flist = client.get("/api/frequencies").json()["frequencies"]
            assert any(f["id"] == fid for f in flist)

            patched = client.patch(f"/api/frequencies/{fid}", json={"enabled": False})
            assert patched.status_code == 200
            assert patched.json()["enabled"] is False

            deleted = client.delete(f"/api/frequencies/{fid}")
            assert deleted.status_code == 200

            # Presets
            presets = client.get("/api/presets").json()["presets"]
            assert "SP" in presets and "RJ" in presets
            applied = client.post("/api/presets/RJ")
            assert applied.status_code == 200
            assert applied.json()["region"] == "RJ"

            # Recordings list + path traversal protection
            recs = client.get("/api/recordings")
            assert recs.status_code == 200
            assert "recordings" in recs.json()
            bad_rec = client.get("/api/recordings/..%2Fconfig.json")
            assert bad_rec.status_code in (400, 404)

            # Simulator mode is strictly rejected; adsb mode succeeds cleanly
            bad_mode = client.post("/api/mode", json={"mode": "simulator"})
            assert bad_mode.status_code == 400
            real_mode = client.post("/api/mode", json={"mode": "adsb"})
            assert real_mode.status_code == 200
            assert real_mode.json()["mode"] == "adsb"

            # Telemetry WebSocket reports zero fake flights, 256-bin spectrum, and logs
            with client.websocket_connect("/ws/telemetry") as ws:
                msg = ws.receive_json()
                assert msg["type"] == "telemetry"
                assert msg["aircraft"]["count"] == 0
                assert len(msg["audio"]["spectrum_db"]) == 256
                assert isinstance(msg.get("logs"), list)

            # Event log REST endpoints
            logs_res = client.get("/api/logs")
            assert logs_res.status_code == 200
            assert isinstance(logs_res.json().get("logs"), list)

            clr_res = client.post("/api/logs/clear")
            assert clr_res.status_code == 200
            assert clr_res.json()["cleared"] is True
            assert client.get("/api/logs").json()["logs"] == []

            # Audio WebSocket delivers binary PCM published via hub
            sample_pcm = b"\x01\x02" * 512

            def _push_pcm() -> None:
                time.sleep(0.15)
                hub.publish_pcm(sample_pcm)

            with client.websocket_connect("/ws/audio") as ws_audio:
                t = threading.Thread(target=_push_pcm, daemon=True)
                t.start()
                pcm = ws_audio.receive_bytes()
                t.join(timeout=2.0)
                assert pcm == sample_pcm
    finally:
        config_mgr.update(original_cfg)
