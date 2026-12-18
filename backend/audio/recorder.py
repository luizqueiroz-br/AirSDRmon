"""Automatic WAV recorder for VHF airband transmissions."""

from __future__ import annotations

import json
import threading
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import RECORDINGS_DIR

SAMPLE_RATE = 16_000
MIN_DURATION_SEC = 0.5
MAX_DURATION_SEC = 120.0
MAX_RECORDINGS = 100


class TransmissionRecorder:
    """Buffers 16 kHz mono int16 PCM during squelch-open windows and writes WAV files."""

    def __init__(self, recordings_dir: Path = RECORDINGS_DIR) -> None:
        self.recordings_dir = Path(recordings_dir)
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.recordings_dir / "index.json"
        self._lock = threading.Lock()
        self._active = False
        self._buffer = bytearray()
        self._start_ts: datetime | None = None
        self._freq_mhz = 0.0
        self._label = ""
        self._entries: list[dict[str, Any]] = self._load_index()

    def _load_index(self) -> list[dict[str, Any]]:
        if not self.index_path.exists():
            return []
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [e for e in data if (self.recordings_dir / e.get("filename", "")).exists()]
        except Exception:
            pass
        return []

    def _save_index_unlocked(self) -> None:
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._entries, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.index_path)

    def feed(
        self,
        pcm_int16: bytes,
        squelch_open: bool,
        freq_mhz: float,
        label: str,
        enabled: bool,
    ) -> dict[str, Any] | None:
        """Feed one PCM block. Returns recording metadata dict when a WAV is finalized."""
        with self._lock:
            if not enabled:
                if self._active:
                    return self._finalize_unlocked()
                return None

            if squelch_open:
                if not self._active:
                    self._active = True
                    self._buffer = bytearray()
                    self._start_ts = datetime.now(timezone.utc)
                    self._freq_mhz = freq_mhz
                    self._label = label
                elif abs(self._freq_mhz - freq_mhz) > 0.001:
                    # Frequency changed mid-transmission: save current and restart
                    saved = self._finalize_unlocked()
                    self._active = True
                    self._buffer = bytearray()
                    self._start_ts = datetime.now(timezone.utc)
                    self._freq_mhz = freq_mhz
                    self._label = label
                    self._buffer.extend(pcm_int16)
                    return saved

                self._buffer.extend(pcm_int16)
                dur = len(self._buffer) / (SAMPLE_RATE * 2)
                if dur >= MAX_DURATION_SEC:
                    return self._finalize_unlocked()
                return None

            if self._active:
                return self._finalize_unlocked()
            return None

    def flush(self) -> dict[str, Any] | None:
        with self._lock:
            if self._active:
                return self._finalize_unlocked()
            return None

    def _finalize_unlocked(self) -> dict[str, Any] | None:
        self._active = False
        buf = bytes(self._buffer)
        self._buffer = bytearray()
        start_ts = self._start_ts or datetime.now(timezone.utc)
        freq_mhz = self._freq_mhz
        label = self._label

        duration_sec = len(buf) / (SAMPLE_RATE * 2)
        if duration_sec < MIN_DURATION_SEC:
            return None

        stamp = start_ts.strftime("%Y%m%d_%H%M%S_%f")[:19]
        freq_tag = f"{freq_mhz:.3f}".replace(".", "p")
        filename = f"vhf_{freq_tag}MHz_{stamp}.wav"
        wav_path = self.recordings_dir / filename

        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(buf)

        entry = {
            "filename": filename,
            "timestamp": start_ts.isoformat(),
            "freq_mhz": round(freq_mhz, 4),
            "label": label or f"{freq_mhz:.3f} MHz",
            "duration_sec": round(duration_sec, 1),
            "size_bytes": wav_path.stat().st_size,
        }
        self._entries.insert(0, entry)

        # Prune oldest recordings if above limit
        while len(self._entries) > MAX_RECORDINGS:
            old = self._entries.pop()
            old_path = self.recordings_dir / old.get("filename", "")
            if old_path.exists():
                try:
                    old_path.unlink()
                except OSError:
                    pass

        self._save_index_unlocked()
        return entry

    def list_recordings(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._entries)

    def get_recording_path(self, filename: str) -> Path | None:
        # Strict path-traversal protection
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        candidate = (self.recordings_dir / filename).resolve()
        try:
            candidate.relative_to(self.recordings_dir.resolve())
        except ValueError:
            return None
        if not candidate.is_file() or candidate.suffix.lower() != ".wav":
            return None
        return candidate

    def delete_recording(self, filename: str) -> bool:
        path = self.get_recording_path(filename)
        with self._lock:
            if path and path.exists():
                try:
                    path.unlink()
                except OSError:
                    return False
            before = len(self._entries)
            self._entries = [e for e in self._entries if e.get("filename") != filename]
            if len(self._entries) != before:
                self._save_index_unlocked()
                return True
            return path is not None
