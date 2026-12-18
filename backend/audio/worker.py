"""Background worker for VHF Airband AM reception, scanning, streaming, and recording."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import numpy as np

from backend.audio.demodulator import AUDIO_RATE, FFT_BINS, OFFSET_HZ, SAMPLE_RATE, VHFAMDemodulator
from backend.audio.recorder import TransmissionRecorder
from backend.config import ConfigManager
from backend.event_log import EventLog

logger = logging.getLogger(__name__)

IQ_BLOCK_SAMPLES = 65_536  # ~64 ms @ 1.024 MSPS -> 1024 audio samples @ 16 kHz


class AudioWorker:
    """Streams VHF AM audio from RTL-SDR, with frequency scanner."""

    def __init__(
        self,
        config: ConfigManager,
        recorder: TransmissionRecorder,
        on_pcm: Callable[[bytes], None] | None = None,
        on_recording: Callable[[dict[str, Any]], None] | None = None,
        source: str = "rtlsdr",
        device_index: int = 0,
        open_sdr_fn: Callable[[int], Any] | None = None,
        event_log: EventLog | None = None,
    ) -> None:
        self.config = config
        self.recorder = recorder
        self.on_pcm = on_pcm
        self.on_recording = on_recording
        self.source = source
        self.device_index = device_index
        self._open_sdr_fn = open_sdr_fn
        self._event_log = event_log

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._tune_dirty = threading.Event()

        cfg = self.config.get()
        audio_cfg = cfg["audio"]
        self._freq_mhz: float = float(audio_cfg.get("freq_mhz", 118.4))
        self._label: str = str(audio_cfg.get("label", "Sintonia Manual"))
        self._gain: float = float(audio_cfg.get("gain", 38.6))
        self._squelch_db: float = float(audio_cfg.get("squelch_db", -35.0))
        self._scanner_enabled: bool = bool(audio_cfg.get("scanner_enabled", False))
        self._auto_record: bool = bool(audio_cfg.get("auto_record", True))
        self._dwell_ms: int = int(audio_cfg.get("dwell_ms", 350))
        self._scan_hold_sec: float = float(audio_cfg.get("scan_hold_sec", 2.0))

        self._rssi_db: float = -80.0
        self._squelch_open: bool = False
        self._rms: float = 0.0
        self._spectrum_db: list[float] = [-90.0] * FFT_BINS
        self._error: str | None = None
        self._active: bool = False
        self._scan_idx: int = 0
        self._last_scan_step: float = 0.0
        self._last_rx_ts: float = 0.0

        self._demod = VHFAMDemodulator(
            sample_rate=SAMPLE_RATE,
            audio_rate=AUDIO_RATE,
            offset_hz=OFFSET_HZ,
            squelch_db=self._squelch_db,
        )

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name=f"audio-{self.source}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        self._active = False
        saved = self.recorder.flush()
        if saved and self.on_recording:
            self.on_recording(saved)

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def apply_settings(
        self,
        freq_mhz: float | None = None,
        label: str | None = None,
        gain: float | None = None,
        squelch_db: float | None = None,
        scanner_enabled: bool | None = None,
        auto_record: bool | None = None,
        dwell_ms: int | None = None,
        scan_hold_sec: float | None = None,
    ) -> None:
        with self._state_lock:
            if freq_mhz is not None:
                self._freq_mhz = round(float(freq_mhz), 4)
                if label is not None:
                    self._label = label
                else:
                    # Match label from configured frequency list if present
                    matched = next(
                        (
                            f["label"]
                            for f in self.config.get().get("frequencies", [])
                            if abs(float(f["freq_mhz"]) - self._freq_mhz) < 0.001
                        ),
                        None,
                    )
                    self._label = matched or "Sintonia Manual"
                self._tune_dirty.set()
            elif label is not None:
                self._label = label

            if gain is not None:
                self._gain = float(gain)
                self._tune_dirty.set()
            if squelch_db is not None:
                self._squelch_db = float(squelch_db)
                self._demod.set_squelch(self._squelch_db)
            if scanner_enabled is not None:
                self._scanner_enabled = bool(scanner_enabled)
                self._last_scan_step = time.monotonic()
            if auto_record is not None:
                self._auto_record = bool(auto_record)
            if dwell_ms is not None:
                self._dwell_ms = max(150, int(dwell_ms))
            if scan_hold_sec is not None:
                self._scan_hold_sec = max(0.0, float(scan_hold_sec))

    def get_state(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "active": self._active,
                "source": self.source,
                "freq_mhz": round(self._freq_mhz, 4),
                "label": self._label,
                "gain": self._gain,
                "squelch_db": self._squelch_db,
                "scanner_enabled": self._scanner_enabled,
                "auto_record": self._auto_record,
                "rssi_db": self._rssi_db,
                "squelch_open": self._squelch_open,
                "rms": self._rms,
                "spectrum_db": list(self._spectrum_db),
                "sample_rate": SAMPLE_RATE,
                "audio_rate": AUDIO_RATE,
                "error": self._error,
            }

    def _maybe_advance_scanner(self, squelch_open: bool) -> None:
        now = time.monotonic()
        with self._state_lock:
            if not self._scanner_enabled:
                return
            if squelch_open:
                self._last_rx_ts = now
                return
            if (now - self._last_rx_ts) < self._scan_hold_sec:
                return
            if (now - self._last_scan_step) < (self._dwell_ms / 1000.0):
                return

        enabled = [f for f in self.config.get().get("frequencies", []) if f.get("enabled", True)]
        if not enabled:
            return
        self._scan_idx = (self._scan_idx + 1) % len(enabled)
        target = enabled[self._scan_idx]
        with self._state_lock:
            self._freq_mhz = round(float(target["freq_mhz"]), 4)
            self._label = str(target.get("label", f"{self._freq_mhz:.3f} MHz"))
            self._last_scan_step = now
            self._tune_dirty.set()

    def _emit_audio(self, pcm: bytes, rssi_db: float, squelch_open: bool, spectrum_db: list[float], rms: float) -> None:
        with self._state_lock:
            prev_sq = self._squelch_open
            self._rssi_db = rssi_db
            self._squelch_open = squelch_open
            self._spectrum_db = spectrum_db
            self._rms = rms
            freq_mhz = self._freq_mhz
            label = self._label
            auto_record = self._auto_record

        if self._event_log and squelch_open != prev_sq:
            if squelch_open:
                self._event_log.add(
                    "vhf",
                    f"RX ABERTO {freq_mhz:.3f} MHz ({label}) — RSSI {rssi_db:.1f} dBFS",
                    "ok",
                )
            else:
                self._event_log.add(
                    "vhf",
                    f"RX FECHADO {freq_mhz:.3f} MHz ({label})",
                    "info",
                )

        if self.on_pcm and pcm:
            self.on_pcm(pcm)

        saved = self.recorder.feed(pcm, squelch_open, freq_mhz, label, auto_record)
        if saved:
            if self._event_log:
                self._event_log.add(
                    "vhf",
                    f"Gravação salva: {saved['filename']} ({saved['duration_sec']}s)",
                    "ok",
                )
            if self.on_recording:
                self.on_recording(saved)

    def _run(self) -> None:
        self._active = True
        self._error = None
        try:
            if self.source == "rtlsdr":
                self._run_rtlsdr()
            else:
                raise ValueError(f"Fonte de áudio inválida: {self.source}")
        except Exception as exc:
            logger.exception("AudioWorker error (%s)", self.source)
            if self._event_log:
                self._event_log.add("vhf", f"Erro VHF: {exc}", "error")
            with self._state_lock:
                self._error = str(exc)
        finally:
            self._active = False

    def _run_rtlsdr(self) -> None:
        if self._open_sdr_fn is None:
            raise RuntimeError("Função de abertura do RTL-SDR não configurada.")

        sdr = self._open_sdr_fn(self.device_index)
        try:
            sdr.sample_rate = SAMPLE_RATE
            with self._state_lock:
                freq_hz = int(round(self._freq_mhz * 1e6 - OFFSET_HZ))
                gain = self._gain
            sdr.center_freq = freq_hz
            sdr.gain = gain
            self._demod.reset()
            self._tune_dirty.clear()
            if self._event_log:
                self._event_log.add(
                    "vhf",
                    f"Rádio VHF AM aberto no RTL-SDR #{self.device_index} em {self._freq_mhz:.3f} MHz ({self._label}).",
                    "ok",
                )

            while not self._stop_event.is_set():
                if self._tune_dirty.is_set():
                    self._tune_dirty.clear()
                    with self._state_lock:
                        new_freq_hz = int(round(self._freq_mhz * 1e6 - OFFSET_HZ))
                        new_gain = self._gain
                    try:
                        sdr.center_freq = new_freq_hz
                        sdr.gain = new_gain
                    except Exception as exc:
                        with self._state_lock:
                            self._error = f"Falha ao sintonizar: {exc}"
                        continue

                samples = sdr.read_samples(IQ_BLOCK_SAMPLES)
                frame = self._demod.process_iq(np.asarray(samples, dtype=np.complex64))
                self._emit_audio(frame.pcm_int16, frame.rssi_db, frame.squelch_open, frame.spectrum_db, frame.rms)
                self._maybe_advance_scanner(frame.squelch_open)
        finally:
            try:
                sdr.close()
            except Exception:
                pass
