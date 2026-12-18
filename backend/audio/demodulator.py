"""Stateful VHF Airband AM demodulator with FFT spectrum and squelch."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi

SAMPLE_RATE = 1_024_000
AUDIO_RATE = 16_000
OFFSET_HZ = 100_000  # Avoid RTL-SDR DC spike
DECIM_1 = 8  # 1024 kHz -> 128 kHz
DECIM_2 = 8  # 128 kHz -> 16 kHz
FFT_BINS = 256


@dataclass
class AudioFrame:
    pcm_int16: bytes
    rssi_db: float
    squelch_open: bool
    spectrum_db: list[float]
    rms: float


class VHFAMDemodulator:
    """Continuous-phase stateful AM demodulator for 118-137 MHz airband IQ streams."""

    def __init__(
        self,
        sample_rate: int = SAMPLE_RATE,
        audio_rate: int = AUDIO_RATE,
        offset_hz: float = OFFSET_HZ,
        squelch_db: float = -35.0,
    ) -> None:
        self.sample_rate = sample_rate
        self.audio_rate = audio_rate
        self.offset_hz = offset_hz
        self.squelch_db = squelch_db
        self.hysteresis_db = 2.0
        self.hang_time_sec = 0.35

        self._phase = 0.0
        self._squelch_open = False
        self._last_above_ts = 0.0
        self._rssi_ema = -80.0
        self._agc_gain = 1.0
        self._dc_state = 0.0
        self._time_cursor = 0.0

        mid_rate = sample_rate / DECIM_1  # 128 kHz

        # Stage 1 anti-aliasing low-pass (complex baseband)
        self._sos1 = butter(5, 45_000, btype="low", fs=sample_rate, output="sos")
        self._zi1_r = sosfilt_zi(self._sos1) * 0.0
        self._zi1_i = sosfilt_zi(self._sos1) * 0.0

        # Stage 2 AM channel filter (±5.5 kHz -> 11 kHz airband channel)
        self._sos2 = butter(6, 5_500, btype="low", fs=mid_rate, output="sos")
        self._zi2_r = sosfilt_zi(self._sos2) * 0.0
        self._zi2_i = sosfilt_zi(self._sos2) * 0.0

        # Aviation voice bandpass (300 - 3400 Hz)
        self._sos_voice = butter(4, [300, 3_400], btype="bandpass", fs=audio_rate, output="sos")
        self._zi_voice = sosfilt_zi(self._sos_voice) * 0.0

        self._hann = np.hanning(FFT_BINS).astype(np.float32)
        self._hann_norm = float(np.sum(self._hann)) + 1e-12

    def reset(self) -> None:
        self._phase = 0.0
        self._squelch_open = False
        self._last_above_ts = 0.0
        self._rssi_ema = -80.0
        self._agc_gain = 1.0
        self._dc_state = 0.0
        self._zi1_r = sosfilt_zi(self._sos1) * 0.0
        self._zi1_i = sosfilt_zi(self._sos1) * 0.0
        self._zi2_r = sosfilt_zi(self._sos2) * 0.0
        self._zi2_i = sosfilt_zi(self._sos2) * 0.0
        self._zi_voice = sosfilt_zi(self._sos_voice) * 0.0

    def set_squelch(self, squelch_db: float) -> None:
        self.squelch_db = float(squelch_db)

    def _compute_spectrum(self, samples: np.ndarray) -> list[float]:
        """Compute 256-bin Hann-windowed FFT centered around the tuned frequency."""
        n = samples.shape[0]
        if n < FFT_BINS:
            return [-90.0] * FFT_BINS
        # Average 4 slices for smoother, less jittery waterfall/spectrum display
        step = max(FFT_BINS, (n - FFT_BINS) // 3)
        acc = np.zeros(FFT_BINS, dtype=np.float32)
        count = 0
        for start in range(0, n - FFT_BINS + 1, step):
            seg = samples[start:start + FFT_BINS] * self._hann
            spec = np.fft.fftshift(np.fft.fft(seg))
            acc += (np.abs(spec) / self._hann_norm) ** 2
            count += 1
            if count >= 6:
                break
        power = acc / max(count, 1)
        db = 10.0 * np.log10(power + 1e-12)
        return [round(float(v), 1) for v in np.clip(db, -110.0, 0.0)]

    def process_iq(self, samples: np.ndarray, timestamp: float | None = None) -> AudioFrame:
        """Process complex64 IQ samples tuned to (target_freq - offset_hz)."""
        if samples.size == 0:
            return AudioFrame(b"", self._rssi_ema, self._squelch_open, [-90.0] * FFT_BINS, 0.0)

        x = np.asarray(samples, dtype=np.complex64)
        n = x.shape[0]

        # Shift target channel from +offset_hz down to DC (continuous phase)
        phase_inc = -2.0 * np.pi * (self.offset_hz / self.sample_rate)
        phases = self._phase + phase_inc * np.arange(n, dtype=np.float64)
        self._phase = float((self._phase + phase_inc * n) % (2.0 * np.pi))
        mixer = np.exp(1j * phases).astype(np.complex64)
        shifted = x * mixer

        spectrum_db = self._compute_spectrum(shifted)

        # Stage 1: filter & decimate by 8 (1024 kHz -> 128 kHz)
        r1, self._zi1_r = sosfilt(self._sos1, shifted.real, zi=self._zi1_r)
        i1, self._zi1_i = sosfilt(self._sos1, shifted.imag, zi=self._zi1_i)
        r1d = r1[::DECIM_1]
        i1d = i1[::DECIM_1]

        # Stage 2: AM channel filter & decimate by 8 (128 kHz -> 16 kHz)
        r2, self._zi2_r = sosfilt(self._sos2, r1d, zi=self._zi2_r)
        i2, self._zi2_i = sosfilt(self._sos2, i1d, zi=self._zi2_i)
        z = r2[::DECIM_2] + 1j * i2[::DECIM_2]

        if z.size == 0:
            return AudioFrame(b"", self._rssi_ema, self._squelch_open, spectrum_db, 0.0)

        # Channel RSSI in dBFS
        block_power = float(np.mean(z.real * z.real + z.imag * z.imag))
        inst_rssi = 10.0 * np.log10(block_power + 1e-12)
        if self._rssi_ema < -79.0:
            self._rssi_ema = inst_rssi
        else:
            self._rssi_ema = 0.65 * self._rssi_ema + 0.35 * inst_rssi

        # Squelch with hysteresis and hang time
        block_dur = z.size / self.audio_rate
        if timestamp is None:
            self._time_cursor += block_dur
            now = self._time_cursor
        else:
            now = timestamp

        if not self._squelch_open:
            if inst_rssi >= self.squelch_db:
                self._squelch_open = True
                self._last_above_ts = now
        else:
            if inst_rssi >= (self.squelch_db - self.hysteresis_db):
                self._last_above_ts = now
            elif (now - self._last_above_ts) >= self.hang_time_sec:
                self._squelch_open = False

        # AM envelope detection + DC removal
        env = np.abs(z).astype(np.float64)
        mean_env = float(np.mean(env))
        self._dc_state = 0.9 * self._dc_state + 0.1 * mean_env
        ac = env - self._dc_state

        # Voice bandpass 300 - 3400 Hz
        voice, self._zi_voice = sosfilt(self._sos_voice, ac, zi=self._zi_voice)

        if not self._squelch_open:
            # Keep filter state warm above, emit silence when squelch is closed
            pcm = np.zeros(voice.shape[0], dtype=np.int16)
            return AudioFrame(pcm.tobytes(), round(self._rssi_ema, 1), False, spectrum_db, 0.0)

        # Soft AGC targeting ~0.28 RMS with tanh limiter
        rms = float(np.sqrt(np.mean(voice * voice) + 1e-12))
        target_gain = min(40.0, 0.28 / max(rms, 0.004))
        self._agc_gain = 0.85 * self._agc_gain + 0.15 * target_gain
        norm = np.tanh(voice * self._agc_gain * 1.15)
        out_rms = float(np.sqrt(np.mean(norm * norm) + 1e-12))
        pcm = np.clip(norm * 32767.0, -32768, 32767).astype(np.int16)
        return AudioFrame(pcm.tobytes(), round(self._rssi_ema, 1), True, spectrum_db, round(out_rms, 3))
