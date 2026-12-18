"""Background worker for ADS-B 1090 MHz reception (RTL-SDR or TCP AVR/Raw)."""

from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Any, Callable

from backend.adsb.decoder import ADSBDecoder, AircraftTracker
from backend.adsb.demodulator import SAMPLE_RATE, ADSBDemodulator
from backend.config import ConfigManager
from backend.event_log import EventLog

logger = logging.getLogger(__name__)

# 262144 bytes = 131072 IQ samples = ~65 ms @ 2 MSPS
READ_BYTES = 262_144


class ADSBWorker:
    """Reads ADS-B frames from an RTL-SDR dongle or TCP dump1090/readsb."""

    def __init__(
        self,
        config: ConfigManager,
        tracker: AircraftTracker,
        source: str = "rtlsdr",
        device_index: int = 0,
        open_sdr_fn: Callable[[int], Any] | None = None,
        event_log: EventLog | None = None,
    ) -> None:
        self.config = config
        self.tracker = tracker
        self.source = source
        self.device_index = device_index
        self._open_sdr_fn = open_sdr_fn
        self._event_log = event_log

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._active = False
        self._error: str | None = None

        cfg = self.config.get()
        self._gain = float(cfg["adsb"].get("gain", 49.6))
        self._gain_dirty = threading.Event()

        self._demod = ADSBDemodulator()
        self._decoder = ADSBDecoder(home_lat=cfg["home_lat"], home_lon=cfg["home_lon"])

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name=f"adsb-{self.source}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        self._active = False

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def set_home(self, home_lat: float, home_lon: float) -> None:
        self._decoder.set_home(home_lat, home_lon)

    def set_gain(self, gain: float) -> None:
        with self._state_lock:
            self._gain = float(gain)
            self._gain_dirty.set()

    def get_state(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "active": self._active,
                "source": self.source,
                "gain": self._gain,
                "error": self._error,
                "frames_decoded": self._demod.frames_decoded,
                "crc_rejected": self._demod.crc_rejected,
            }

    def _run(self) -> None:
        self._active = True
        self._error = None
        try:
            if self.source == "rtlsdr":
                self._run_rtlsdr()
            elif self.source == "tcp":
                self._run_tcp()
            else:
                raise ValueError(f"Fonte ADS-B inválida: {self.source}")
        except Exception as exc:
            logger.exception("ADSBWorker error (%s)", self.source)
            if self._event_log:
                self._event_log.add("sys", f"Erro ADS-B ({self.source}): {exc}", "error")
            with self._state_lock:
                self._error = str(exc)
        finally:
            self._active = False

    def _run_rtlsdr(self) -> None:
        if self._open_sdr_fn is None:
            raise RuntimeError("Função de abertura do RTL-SDR não configurada.")

        self.tracker.set_preserve_on_standby(False)
        sdr = self._open_sdr_fn(self.device_index)
        try:
            sdr.sample_rate = SAMPLE_RATE
            sdr.center_freq = 1_090_000_000
            with self._state_lock:
                sdr.gain = self._gain
            self._demod.reset()
            self._gain_dirty.clear()
            if self._event_log:
                self._event_log.add(
                    "sys",
                    f"ADS-B 1090 MHz aberto no RTL-SDR #{self.device_index} (ganho {self._gain:.1f} dB).",
                    "ok",
                )

            last_prune = time.monotonic()
            while not self._stop_event.is_set():
                if self._gain_dirty.is_set():
                    self._gain_dirty.clear()
                    with self._state_lock:
                        g = self._gain
                    try:
                        sdr.gain = g
                    except Exception as exc:
                        with self._state_lock:
                            self._error = f"Falha ao ajustar ganho ADS-B: {exc}"

                raw = sdr.read_bytes(READ_BYTES)
                frames = self._demod.process_bytes(bytes(raw), known_icaos=self.tracker.known_icaos())
                if frames:
                    cfg = self.config.get()
                    self._decoder.set_home(cfg["home_lat"], cfg["home_lon"])
                    for hex_msg, sig_db in frames:
                        decoded = self._decoder.decode(hex_msg, signal_db=sig_db)
                        if decoded:
                            self.tracker.update_aircraft(decoded, msg_count_inc=1)
                            if self._event_log:
                                parts = [f"*{hex_msg};", f"ICAO:{decoded['icao']}"]
                                if decoded.get("callsign"):
                                    parts.append(f"CALL:{decoded['callsign']}")
                                if decoded.get("alt_ft") is not None:
                                    parts.append(f"ALT:{decoded['alt_ft']}ft")
                                if decoded.get("lat") is not None and decoded.get("lon") is not None:
                                    parts.append(f"POS:{decoded['lat']:.4f},{decoded['lon']:.4f}")
                                if decoded.get("speed_kts") is not None:
                                    parts.append(f"GS:{decoded['speed_kts']}kt")
                                if decoded.get("squawk"):
                                    parts.append(f"SQK:{decoded['squawk']}")
                                parts.append(f"SIG:{sig_db:.1f}dB")
                                self._event_log.add("adsb", " ".join(parts), "info")
                        else:
                            self.tracker.record_raw_message()

                now = time.monotonic()
                if now - last_prune >= 2.0:
                    self.tracker.prune()
                    last_prune = now
        finally:
            try:
                sdr.close()
            except Exception:
                pass
            if self._event_log:
                self._event_log.add("sys", f"RTL-SDR #{self.device_index} (ADS-B) liberado.", "info")

    def _run_tcp(self) -> None:
        self.tracker.set_preserve_on_standby(False)
        buffer = ""
        last_prune = time.monotonic()
        while not self._stop_event.is_set():
            cfg = self.config.get()
            host = str(cfg["adsb"].get("tcp_host", "127.0.0.1"))
            port = int(cfg["adsb"].get("tcp_port", 30002))
            self._decoder.set_home(cfg["home_lat"], cfg["home_lon"])

            sock: socket.socket | None = None
            try:
                sock = socket.create_connection((host, port), timeout=3.0)
                sock.settimeout(1.0)
                if self._event_log:
                    self._event_log.add("sys", f"Conectado ao feed TCP dump1090 {host}:{port}.", "ok")
                with self._state_lock:
                    self._error = None
                while not self._stop_event.is_set():
                    try:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        buffer += chunk.decode("ascii", errors="ignore")
                        while "\n" in buffer:
                            line, buffer = buffer.split("\n", 1)
                            line = line.strip()
                            if line.startswith("*") and line.endswith(";"):
                                hex_msg = line[1:-1].strip().upper()
                                if len(hex_msg) in (14, 28):
                                    decoded = self._decoder.decode(hex_msg)
                                    if decoded:
                                        self.tracker.update_aircraft(decoded, msg_count_inc=1)
                                        if self._event_log:
                                            parts = [f"*{hex_msg};", f"ICAO:{decoded['icao']}"]
                                            if decoded.get("callsign"):
                                                parts.append(f"CALL:{decoded['callsign']}")
                                            if decoded.get("alt_ft") is not None:
                                                parts.append(f"ALT:{decoded['alt_ft']}ft")
                                            if decoded.get("lat") is not None and decoded.get("lon") is not None:
                                                parts.append(f"POS:{decoded['lat']:.4f},{decoded['lon']:.4f}")
                                            self._event_log.add("adsb", " ".join(parts), "info")
                                    else:
                                        self.tracker.record_raw_message()
                    except socket.timeout:
                        pass

                    now = time.monotonic()
                    if now - last_prune >= 2.0:
                        self.tracker.prune()
                        last_prune = now
            except Exception as exc:
                with self._state_lock:
                    self._error = f"Aguardando feed TCP {host}:{port} ({exc})"
                self._stop_event.wait(2.0)
            finally:
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
