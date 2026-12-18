"""RTL-SDR DLL registration, hardware probing, and single/dual-dongle mode controller."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import threading
import time
from typing import Any, Callable

from backend.adsb.decoder import AircraftTracker
from backend.adsb.worker import ADSBWorker
from backend.audio.recorder import TransmissionRecorder
from backend.audio.worker import AudioWorker
from backend.config import RTLSDR_DLL_DIR, VALID_MODES, ConfigManager
from backend.event_log import EventLog

logger = logging.getLogger(__name__)

_dll_initialized = False
_dll_loaded = False
_dll_path: str | None = None
_dll_error: str | None = None
_dll_handles: list[Any] = []
_rtlsdr_module: Any = None


def init_rtlsdr_dll() -> tuple[bool, str | None, str | None]:
    """Register bin/rtlsdr for Windows ctypes resolution before importing pyrtlsdr."""
    global _dll_initialized, _dll_loaded, _dll_path, _dll_error, _rtlsdr_module
    if _dll_initialized:
        return _dll_loaded, _dll_path, _dll_error

    _dll_initialized = True
    dll_dir = str(RTLSDR_DLL_DIR.resolve())
    candidate = RTLSDR_DLL_DIR / "rtlsdr.dll"

    if RTLSDR_DLL_DIR.exists():
        # Prepend to PATH for fallback resolution
        cur_path = os.environ.get("PATH", "")
        if dll_dir not in cur_path:
            os.environ["PATH"] = dll_dir + os.pathsep + cur_path
        # Python 3.8+ on Windows ignores PATH for ctypes unless add_dll_directory is called
        if hasattr(os, "add_dll_directory"):
            try:
                _dll_handles.append(os.add_dll_directory(dll_dir))
            except OSError as exc:
                logger.warning("add_dll_directory failed for %s: %s", dll_dir, exc)

    if candidate.exists():
        _dll_path = str(candidate.resolve())

    try:
        # Ensure libusb/rtlsdr loads cleanly when present
        if candidate.exists() and os.name == "nt":
            ctypes.CDLL(str(candidate.resolve()))
        import rtlsdr  # type: ignore[import-untyped]

        _rtlsdr_module = rtlsdr
        _dll_loaded = True
        _dll_error = None
    except Exception as exc:
        _dll_loaded = False
        _dll_error = str(exc)
        logger.warning("librtlsdr not available: %s", exc)

    return _dll_loaded, _dll_path, _dll_error


def get_hardware_status() -> dict[str, Any]:
    """Probe librtlsdr DLL status and connected RTL-SDR USB devices safely."""
    loaded, path, err = init_rtlsdr_dll()
    devices: list[dict[str, Any]] = []
    probe_error = err

    if loaded and _rtlsdr_module is not None:
        try:
            count = int(_rtlsdr_module.librtlsdr.rtlsdr_get_device_count())
            for idx in range(count):
                try:
                    name = _rtlsdr_module.librtlsdr.rtlsdr_get_device_name(idx)
                    name_str = name.decode("utf-8", errors="replace") if isinstance(name, (bytes, bytearray)) else str(name)
                except Exception:
                    name_str = f"RTL-SDR #{idx}"

                mfr_str = ""
                prod_str = ""
                serial_str = ""
                try:
                    mfr = ctypes.create_string_buffer(256)
                    prod = ctypes.create_string_buffer(256)
                    ser = ctypes.create_string_buffer(256)
                    rc = _rtlsdr_module.librtlsdr.rtlsdr_get_device_usb_strings(idx, mfr, prod, ser)
                    if rc == 0:
                        mfr_str = mfr.value.decode("utf-8", errors="replace").strip()
                        prod_str = prod.value.decode("utf-8", errors="replace").strip()
                        serial_str = ser.value.decode("utf-8", errors="replace").strip()
                except Exception:
                    pass

                devices.append(
                    {
                        "index": idx,
                        "name": prod_str or name_str,
                        "manufacturer": mfr_str or "Generic",
                        "serial": serial_str or str(idx),
                    }
                )
        except Exception as exc:
            probe_error = str(exc)

    return {
        "dll_loaded": loaded,
        "dll_path": path,
        "dll_error": probe_error,
        "device_count": len(devices),
        "devices": devices,
        "can_dual_mode": len(devices) >= 2,
    }


def open_rtl_sdr(device_index: int = 0) -> Any:
    """Open an RTL-SDR device with clear Portuguese error hints."""
    loaded, _, err = init_rtlsdr_dll()
    if not loaded or _rtlsdr_module is None:
        raise RuntimeError(
            f"Biblioteca librtlsdr (rtlsdr.dll) não carregada: {err or 'arquivo não encontrado em bin/rtlsdr/'}"
        )

    count = int(_rtlsdr_module.librtlsdr.rtlsdr_get_device_count())
    if count == 0:
        raise RuntimeError(
            "Nenhum dongle RTL-SDR detectado via USB. Conecte o dispositivo e, no Windows, "
            "verifique se o driver WinUSB foi instalado com o Zadig."
        )
    if device_index >= count:
        raise RuntimeError(
            f"Dongle RTL-SDR #{device_index} não encontrado (apenas {count} conectado(s))."
        )

    try:
        return _rtlsdr_module.RtlSdr(device_index=device_index)
    except Exception as exc:
        raise RuntimeError(
            f"Falha ao abrir RTL-SDR #{device_index}: {exc}. "
            "Verifique se outro programa (SDR#, dump1090, etc.) não está usando o dongle "
            "ou se o driver WinUSB (Zadig) está configurado."
        ) from exc


class SDRController:
    """Coordinates ADS-B and VHF Audio workers for single- or dual-dongle operation."""

    def __init__(
        self,
        config: ConfigManager,
        tracker: AircraftTracker,
        recorder: TransmissionRecorder,
        on_pcm: Callable[[bytes], None] | None = None,
        on_recording: Callable[[dict[str, Any]], None] | None = None,
        event_log: EventLog | None = None,
    ) -> None:
        self.config = config
        self.tracker = tracker
        self.recorder = recorder
        self.on_pcm = on_pcm
        self.on_recording = on_recording
        self._event_log = event_log

        self._async_lock = asyncio.Lock()
        self._thread_lock = threading.Lock()
        self._adsb_worker: ADSBWorker | None = None
        self._audio_worker: AudioWorker | None = None
        self._mode: str = "adsb"
        self._last_hw_status: dict[str, Any] = get_hardware_status()
        self._transition_error: str | None = None

    @property
    def mode(self) -> str:
        return self._mode

    def start_initial(self) -> None:
        """Start controller synchronously during app lifespan boot."""
        cfg = self.config.get()
        desired = str(cfg.get("mode", "adsb"))
        if desired not in VALID_MODES:
            desired = "adsb"
        self._switch_mode_sync(desired)

    def stop_all(self) -> None:
        with self._thread_lock:
            self._stop_workers_unlocked()

    def _stop_workers_unlocked(self) -> None:
        had_hardware = False
        if self._adsb_worker:
            if self._adsb_worker.source == "rtlsdr":
                had_hardware = True
            self._adsb_worker.stop(timeout=3.0)
            self._adsb_worker = None
        if self._audio_worker:
            if self._audio_worker.source == "rtlsdr":
                had_hardware = True
            self._audio_worker.stop(timeout=3.0)
            self._audio_worker = None
        if had_hardware:
            # Give Windows/libusb time to fully release the USB handle before reopening
            time.sleep(0.25)

    def _switch_mode_sync(self, new_mode: str) -> dict[str, Any]:
        if new_mode not in VALID_MODES:
            raise ValueError(f"Modo inválido: {new_mode}. Opções: {', '.join(VALID_MODES)}")

        with self._thread_lock:
            self._transition_error = None

            # Only re-probe hardware when no RTL-SDR handle is actively open
            has_open_hw = (
                (self._adsb_worker is not None and self._adsb_worker.source == "rtlsdr" and self._adsb_worker.is_running())
                or (self._audio_worker is not None and self._audio_worker.source == "rtlsdr" and self._audio_worker.is_running())
            )
            self._stop_workers_unlocked()

            if has_open_hw or new_mode in ("adsb", "audio", "dual"):
                self._last_hw_status = get_hardware_status()

            hw = self._last_hw_status
            if new_mode == "dual" and not hw["can_dual_mode"]:
                self._transition_error = "Modo Dual requer 2 dongles RTL-SDR conectados."
                if self._event_log:
                    self._event_log.add("sys", self._transition_error, "warn")
                return self.get_status_unlocked()
            elif new_mode in ("adsb", "audio") and hw["device_count"] < 1:
                self._mode = new_mode
                self.config.update({"mode": new_mode})
                self._transition_error = (
                    "Nenhum dongle RTL-SDR detectado via USB. "
                    "Conecte o dispositivo e verifique o driver WinUSB no Zadig."
                )
                if self._event_log:
                    self._event_log.add("sys", self._transition_error, "warn")
                return self.get_status_unlocked()

            if new_mode == "adsb":
                self.tracker.set_preserve_on_standby(False)
                self._adsb_worker = ADSBWorker(
                    self.config,
                    self.tracker,
                    source="rtlsdr",
                    device_index=0,
                    open_sdr_fn=open_rtl_sdr,
                    event_log=self._event_log,
                )
                self._adsb_worker.start()
            elif new_mode == "audio":
                # Keep previously detected aircraft visible on map while listening to VHF
                self.tracker.set_preserve_on_standby(True)
                self._audio_worker = AudioWorker(
                    self.config,
                    self.recorder,
                    on_pcm=self.on_pcm,
                    on_recording=self.on_recording,
                    source="rtlsdr",
                    device_index=0,
                    open_sdr_fn=open_rtl_sdr,
                    event_log=self._event_log,
                )
                self._audio_worker.start()
            elif new_mode == "dual":
                self.tracker.set_preserve_on_standby(False)
                self._adsb_worker = ADSBWorker(
                    self.config,
                    self.tracker,
                    source="rtlsdr",
                    device_index=0,
                    open_sdr_fn=open_rtl_sdr,
                    event_log=self._event_log,
                )
                self._audio_worker = AudioWorker(
                    self.config,
                    self.recorder,
                    on_pcm=self.on_pcm,
                    on_recording=self.on_recording,
                    source="rtlsdr",
                    device_index=1,
                    open_sdr_fn=open_rtl_sdr,
                    event_log=self._event_log,
                )
                self._adsb_worker.start()
                self._audio_worker.start()
            elif new_mode == "adsb_tcp":
                self.tracker.set_preserve_on_standby(False)
                self._adsb_worker = ADSBWorker(self.config, self.tracker, source="tcp", event_log=self._event_log)
                self._adsb_worker.start()

            self._mode = new_mode
            self.config.update({"mode": new_mode})
            if self._event_log:
                self._event_log.add("sys", f"Modo alterado para: {new_mode}", "info")
            return self.get_status_unlocked()

    async def switch_mode(self, new_mode: str) -> dict[str, Any]:
        async with self._async_lock:
            return await asyncio.to_thread(self._switch_mode_sync, new_mode)

    def rescan_hardware(self) -> dict[str, Any]:
        should_start_mode: str | None = None
        with self._thread_lock:
            has_open_hw = (
                (self._adsb_worker is not None and self._adsb_worker.source == "rtlsdr" and self._adsb_worker.is_running())
                or (self._audio_worker is not None and self._audio_worker.source == "rtlsdr" and self._audio_worker.is_running())
            )
            if not has_open_hw:
                self._last_hw_status = get_hardware_status()
                if self._last_hw_status["device_count"] >= 1 and self._mode in ("adsb", "audio", "dual"):
                    if self._mode != "dual" or self._last_hw_status["can_dual_mode"]:
                        should_start_mode = self._mode
            hw_copy = dict(self._last_hw_status)
        if self._event_log:
            self._event_log.add("sys", f"USB verificado: {hw_copy['device_count']} dongle(s) RTL-SDR.", "info")
        if should_start_mode:
            self._switch_mode_sync(should_start_mode)
        return hw_copy

    def apply_home_location(self, lat: float, lon: float) -> None:
        self.tracker.set_home(lat, lon)
        if self._adsb_worker:
            self._adsb_worker.set_home(lat, lon)

    def apply_adsb_gain(self, gain: float) -> None:
        if self._adsb_worker:
            self._adsb_worker.set_gain(gain)

    def apply_audio_settings(self, **kwargs: Any) -> None:
        if self._audio_worker:
            self._audio_worker.apply_settings(**kwargs)

    def get_audio_state(self) -> dict[str, Any]:
        if self._audio_worker:
            return self._audio_worker.get_state()
        cfg = self.config.get()["audio"]
        return {
            "active": False,
            "source": "standby",
            "freq_mhz": float(cfg.get("freq_mhz", 118.4)),
            "label": str(cfg.get("label", "Em espera")),
            "gain": float(cfg.get("gain", 38.6)),
            "squelch_db": float(cfg.get("squelch_db", -35.0)),
            "scanner_enabled": bool(cfg.get("scanner_enabled", False)),
            "auto_record": bool(cfg.get("auto_record", True)),
            "rssi_db": -90.0,
            "squelch_open": False,
            "rms": 0.0,
            "spectrum_db": [-90.0] * 256,
            "sample_rate": 1_024_000,
            "audio_rate": 16_000,
            "error": None,
        }

    def get_adsb_state(self) -> dict[str, Any]:
        if self._adsb_worker:
            return self._adsb_worker.get_state()
        return {
            "active": False,
            "source": "standby",
            "gain": float(self.config.get()["adsb"].get("gain", 49.6)),
            "error": None,
            "frames_decoded": 0,
            "crc_rejected": 0,
        }

    def get_status_unlocked(self) -> dict[str, Any]:
        return {
            "mode": self._mode,
            "transition_error": self._transition_error,
            "hardware": dict(self._last_hw_status),
            "adsb": self.get_adsb_state(),
            "audio": self.get_audio_state(),
        }

    def get_status(self) -> dict[str, Any]:
        with self._thread_lock:
            return self.get_status_unlocked()
