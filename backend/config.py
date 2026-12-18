"""Persistent configuration and regional aviation frequency presets."""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.json"
RECORDINGS_DIR = PROJECT_ROOT / "recordings"
RTLSDR_DLL_DIR = PROJECT_ROOT / "bin" / "rtlsdr"

VALID_MODES = ("adsb", "audio", "dual", "adsb_tcp")

# Regional Brazilian + general aviation VHF AM frequency presets (MHz)
REGIONAL_PRESETS: dict[str, dict[str, Any]] = {
    "SP": {
        "name": "São Paulo (CGH / GRU / TMA-SP)",
        "home_lat": -23.5505,
        "home_lon": -46.6333,
        "frequencies": [
            {"freq_mhz": 121.500, "label": "Emergência Internacional", "enabled": True},
            {"freq_mhz": 123.450, "label": "Ar-Ar (Coordenação)", "enabled": True},
            {"freq_mhz": 127.150, "label": "Congonhas Torre (SBSP)", "enabled": True},
            {"freq_mhz": 129.400, "label": "Aproximação SP (APP-SP)", "enabled": True},
            {"freq_mhz": 132.750, "label": "Guarulhos Torre (SBGR)", "enabled": True},
            {"freq_mhz": 127.750, "label": "ATIS Guarulhos", "enabled": False},
            {"freq_mhz": 120.700, "label": "Campo de Marte Torre (SBMT)", "enabled": True},
            {"freq_mhz": 124.200, "label": "Controle Curitiba (Seta Sul)", "enabled": False},
        ],
    },
    "RJ": {
        "name": "Rio de Janeiro (SDU / GIG / TMA-RJ)",
        "home_lat": -22.9068,
        "home_lon": -43.1729,
        "frequencies": [
            {"freq_mhz": 121.500, "label": "Emergência Internacional", "enabled": True},
            {"freq_mhz": 123.450, "label": "Ar-Ar (Coordenação)", "enabled": True},
            {"freq_mhz": 118.700, "label": "Santos Dumont Torre (SBRJ)", "enabled": True},
            {"freq_mhz": 118.200, "label": "Galeão Torre (SBGL)", "enabled": True},
            {"freq_mhz": 129.350, "label": "Aproximação Rio (APP-RJ)", "enabled": True},
            {"freq_mhz": 127.600, "label": "ATIS Galeão", "enabled": False},
        ],
    },
    "BSB": {
        "name": "Brasília (BSB / TMA-BR)",
        "home_lat": -15.8697,
        "home_lon": -47.9172,
        "frequencies": [
            {"freq_mhz": 121.500, "label": "Emergência Internacional", "enabled": True},
            {"freq_mhz": 123.450, "label": "Ar-Ar (Coordenação)", "enabled": True},
            {"freq_mhz": 118.100, "label": "Brasília Torre (SBBR)", "enabled": True},
            {"freq_mhz": 119.200, "label": "Aproximação Brasília (APP-BR)", "enabled": True},
            {"freq_mhz": 127.800, "label": "ATIS Brasília", "enabled": False},
        ],
    },
    "CNF": {
        "name": "Belo Horizonte (CNF / PLU)",
        "home_lat": -19.6244,
        "home_lon": -43.9719,
        "frequencies": [
            {"freq_mhz": 121.500, "label": "Emergência Internacional", "enabled": True},
            {"freq_mhz": 123.450, "label": "Ar-Ar (Coordenação)", "enabled": True},
            {"freq_mhz": 118.200, "label": "Confins Torre (SBCF)", "enabled": True},
            {"freq_mhz": 119.250, "label": "Aproximação BH (APP-BH)", "enabled": True},
            {"freq_mhz": 118.600, "label": "Pampulha Torre (SBBH)", "enabled": True},
            {"freq_mhz": 127.850, "label": "ATIS Confins", "enabled": False},
        ],
    },
    "CWB": {
        "name": "Curitiba (CWB / TMA-CT)",
        "home_lat": -25.5285,
        "home_lon": -49.1758,
        "frequencies": [
            {"freq_mhz": 121.500, "label": "Emergência Internacional", "enabled": True},
            {"freq_mhz": 123.450, "label": "Ar-Ar (Coordenação)", "enabled": True},
            {"freq_mhz": 118.550, "label": "Afonso Pena Torre (SBCT)", "enabled": True},
            {"freq_mhz": 120.750, "label": "Aproximação Curitiba (APP-CT)", "enabled": True},
            {"freq_mhz": 118.700, "label": "Bacacheri Torre (SBBI)", "enabled": True},
        ],
    },
    "POA": {
        "name": "Porto Alegre (POA / TMA-PA)",
        "home_lat": -29.9944,
        "home_lon": -51.1714,
        "frequencies": [
            {"freq_mhz": 121.500, "label": "Emergência Internacional", "enabled": True},
            {"freq_mhz": 123.450, "label": "Ar-Ar (Coordenação)", "enabled": True},
            {"freq_mhz": 118.100, "label": "Salgado Filho Torre (SBPA)", "enabled": True},
            {"freq_mhz": 119.100, "label": "Aproximação POA (APP-PA)", "enabled": True},
            {"freq_mhz": 127.700, "label": "ATIS Porto Alegre", "enabled": False},
        ],
    },
    "GERAL": {
        "name": "Geral / Emergência",
        "home_lat": None,
        "home_lon": None,
        "frequencies": [
            {"freq_mhz": 121.500, "label": "Emergência Internacional", "enabled": True},
            {"freq_mhz": 123.450, "label": "Ar-Ar (Coordenação)", "enabled": True},
            {"freq_mhz": 123.500, "label": "Voo Livre / Instrução", "enabled": True},
            {"freq_mhz": 122.750, "label": "UNICOM Geral", "enabled": True},
            {"freq_mhz": 122.900, "label": "Multicom / Aeroclubes", "enabled": True},
        ],
    },
}


def _default_frequencies() -> list[dict[str, Any]]:
    return [
        {"id": f"freq_{i}", "freq_mhz": f["freq_mhz"], "label": f["label"], "enabled": f["enabled"]}
        for i, f in enumerate(REGIONAL_PRESETS["SP"]["frequencies"][:6], start=1)
    ]


def default_config() -> dict[str, Any]:
    return {
        "home_lat": -23.5505,
        "home_lon": -46.6333,
        "mode": "adsb",
        "adsb": {
            "gain": 49.6,
            "stale_timeout_sec": 120,
            "hold_on_audio_sec": 300,
            "tcp_host": "127.0.0.1",
            "tcp_port": 30002,
        },
        "audio": {
            "freq_mhz": 118.4,
            "label": "Sintonia Manual",
            "gain": 38.6,
            "squelch_db": -35.0,
            "scanner_enabled": False,
            "dwell_ms": 350,
            "scan_hold_sec": 2.0,
            "auto_record": True,
            "step_khz": 25.0,
        },
        "wdgwars": {
            "api_key": "",
            "api_url": "https://wdgwars.pl/endpoint/upload/",
            "auto_upload": False,
            "interval_minutes": 5,
            "skip_unchanged": True,
        },
        "radar": {
            "effects_enabled": True,
            "sweep_enabled": True,
            "sweep_rpm": 6.0,
            "ping_enabled": True,
            "vector_enabled": True,
            "smooth_motion": True,
            "theme": "cyan",
            "polar_enabled": False,
        },
        "weather": {
            "enabled": True,
            "refresh_minutes": 10,
            "clouds_enabled": False,
            "clouds_opacity": 0.45,
            "rain_radar_enabled": True,
            "rain_radar_opacity": 0.55,
            "inmet_alerts_enabled": True,
            "inmet_regional_only": False,
            "inmet_radius_km": 250,
            "inmet_include_future": True,
            "airports_enabled": True,
        },
        "alerts": {
            "emergency_enabled": True,
            "proximity_enabled": True,
            "proximity_km": 15.0,
            "proximity_max_alt_ft": 5000,
            "military_enabled": True,
            "sound_enabled": True,
        },
        "history": {
            "log_enabled": True,
            "show_routes_on_map": True,
            "max_flights_display": 100,
        },
        "frequencies": _default_frequencies(),
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


class ConfigManager:
    """Thread-safe JSON configuration store with atomic writes."""

    def __init__(self, path: Path = CONFIG_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = default_config()
        self.load()

    def load(self) -> dict[str, Any]:
        with self._lock:
            defaults = default_config()
            if self.path.exists():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        self._data = _deep_merge(defaults, raw)
                    else:
                        self._data = defaults
                except Exception:
                    self._data = defaults
            else:
                self._data = defaults
                self._save_unlocked()
            # Migrate legacy simulator mode to real ADS-B mode
            if self._data.get("mode") not in VALID_MODES:
                self._data["mode"] = "adsb"
                self._save_unlocked()
            # Ensure every frequency entry has an id
            for item in self._data.get("frequencies", []):
                if not item.get("id"):
                    item["id"] = f"freq_{uuid.uuid4().hex[:8]}"
            return copy.deepcopy(self._data)

    def _save_unlocked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, indent=2, ensure_ascii=False)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.08 * (attempt + 1))
        # Fallback for OneDrive/antivirus file-rename locks on Windows
        try:
            self.path.write_text(payload, encoding="utf-8")
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._data = _deep_merge(self._data, patch)
            self._save_unlocked()
            return copy.deepcopy(self._data)

    def add_frequency(self, freq_mhz: float, label: str, enabled: bool = True) -> dict[str, Any]:
        with self._lock:
            entry = {
                "id": f"freq_{uuid.uuid4().hex[:8]}",
                "freq_mhz": round(float(freq_mhz), 4),
                "label": label.strip() or f"{freq_mhz:.3f} MHz",
                "enabled": bool(enabled),
            }
            self._data.setdefault("frequencies", []).append(entry)
            self._save_unlocked()
            return copy.deepcopy(entry)

    def update_frequency(self, freq_id: str, enabled: bool | None = None, label: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            for item in self._data.get("frequencies", []):
                if item.get("id") == freq_id:
                    if enabled is not None:
                        item["enabled"] = bool(enabled)
                    if label is not None:
                        item["label"] = label.strip() or item["label"]
                    self._save_unlocked()
                    return copy.deepcopy(item)
            return None

    def delete_frequency(self, freq_id: str) -> bool:
        with self._lock:
            freqs = self._data.get("frequencies", [])
            new_freqs = [f for f in freqs if f.get("id") != freq_id]
            if len(new_freqs) == len(freqs):
                return False
            self._data["frequencies"] = new_freqs
            self._save_unlocked()
            return True

    def apply_preset(self, region: str) -> dict[str, Any] | None:
        key = region.upper()
        preset = REGIONAL_PRESETS.get(key)
        if not preset:
            return None
        with self._lock:
            self._data["frequencies"] = [
                {
                    "id": f"freq_{key.lower()}_{i}",
                    "freq_mhz": round(float(f["freq_mhz"]), 4),
                    "label": f["label"],
                    "enabled": bool(f.get("enabled", True)),
                }
                for i, f in enumerate(preset["frequencies"], start=1)
            ]
            # Tune to first enabled aviation frequency
            enabled_freqs = [f for f in self._data["frequencies"] if f["enabled"]]
            if enabled_freqs:
                self._data["audio"]["freq_mhz"] = enabled_freqs[0]["freq_mhz"]
                self._data["audio"]["label"] = enabled_freqs[0]["label"]
            self._save_unlocked()
            return copy.deepcopy(self._data)
