"""Tests for stateful VHF Airband AM demodulator."""

from __future__ import annotations

import numpy as np

from backend.audio.demodulator import AUDIO_RATE, FFT_BINS, OFFSET_HZ, SAMPLE_RATE, VHFAMDemodulator


def _make_am_block(n_samples: int, phase_start: float, tone_hz: float = 1000.0, carrier_amp: float = 0.25, mod_depth: float = 0.7) -> tuple[np.ndarray, float]:
    t = (phase_start + np.arange(n_samples, dtype=np.float64)) / SAMPLE_RATE
    env = carrier_amp * (1.0 + mod_depth * np.sin(2.0 * np.pi * tone_hz * t))
    iq = env * np.exp(1j * 2.0 * np.pi * OFFSET_HZ * t)
    rng = np.random.default_rng(42)
    iq += (rng.normal(0.0, 0.002, size=n_samples) + 1j * rng.normal(0.0, 0.002, size=n_samples))
    return iq.astype(np.complex64), phase_start + n_samples


def test_am_demodulator_recovers_1khz_tone() -> None:
    demod = VHFAMDemodulator(squelch_db=-45.0)
    block_size = 65_536
    cursor = 0.0
    chunks: list[np.ndarray] = []

    for i in range(6):
        iq, cursor = _make_am_block(block_size, cursor, tone_hz=1000.0)
        frame = demod.process_iq(iq, timestamp=i * (block_size / SAMPLE_RATE))
        assert frame.squelch_open is True
        assert len(frame.spectrum_db) == FFT_BINS
        assert frame.rssi_db > -25.0
        if i >= 2:  # Skip filter warmup
            chunks.append(np.frombuffer(frame.pcm_int16, dtype=np.int16).astype(np.float64))

    audio = np.concatenate(chunks)
    spec = np.abs(np.fft.rfft(audio * np.hanning(len(audio))))
    freqs = np.fft.rfftfreq(len(audio), d=1.0 / AUDIO_RATE)
    peak_hz = float(freqs[int(np.argmax(spec))])
    assert 960.0 <= peak_hz <= 1040.0


def test_am_demodulator_squelch_and_rssi_drop() -> None:
    demod = VHFAMDemodulator(squelch_db=-35.0)
    rng = np.random.default_rng(99)
    noise = (rng.normal(0.0, 0.002, 65_536) + 1j * rng.normal(0.0, 0.002, 65_536)).astype(np.complex64)

    f_noise = demod.process_iq(noise, timestamp=0.1)
    assert f_noise.squelch_open is False
    assert f_noise.rssi_db < -40.0
    assert np.all(np.frombuffer(f_noise.pcm_int16, dtype=np.int16) == 0)

    iq_sig, _ = _make_am_block(65_536, 0.0, carrier_amp=0.25)
    f_sig = demod.process_iq(iq_sig, timestamp=0.2)
    assert f_sig.squelch_open is True
    assert f_sig.rssi_db > f_noise.rssi_db + 20.0

    # Wait past hang time (0.35s) with noise to verify squelch closes
    f_after = demod.process_iq(noise, timestamp=1.0)
    assert f_after.squelch_open is False
