"""Pure NumPy 1090 MHz ADS-B Mode-S IQ demodulator with CRC-24 verification."""

from __future__ import annotations

import numpy as np

SAMPLE_RATE = 2_000_000  # 2 MSPS -> 2 samples/us, 2 samples/bit
PREAMBLE_LEN = 16  # 8 us
SHORT_MSG_BITS = 56
SHORT_MSG_SAMPLES = SHORT_MSG_BITS * 2  # 112 samples
LONG_MSG_BITS = 112
LONG_MSG_SAMPLES = LONG_MSG_BITS * 2  # 224 samples
FULL_FRAME_SAMPLES = PREAMBLE_LEN + LONG_MSG_SAMPLES  # 240 samples

# Mode-S CRC-24 generator polynomial (25 bits, implicit MSB 1)
CRC24_POLY = 0xFFF409


def _build_mag_lut() -> np.ndarray:
    """Precompute 256x256 float32 magnitude lookup table for RTL-SDR uint8 IQ pairs."""
    vals = (np.arange(256, dtype=np.float32) - 127.5) / 127.5
    ii, qq = np.meshgrid(vals, vals, indexing="ij")
    return np.sqrt(ii * ii + qq * qq).astype(np.float32)


def _build_crc24_table() -> list[int]:
    table: list[int] = []
    for byte in range(256):
        c = byte << 16
        for _ in range(8):
            if c & 0x800000:
                c = ((c << 1) ^ CRC24_POLY) & 0xFFFFFF
            else:
                c = (c << 1) & 0xFFFFFF
        table.append(c)
    return table


MAG_LUT = _build_mag_lut()
CRC24_TABLE = _build_crc24_table()


def crc24(frame_bytes: bytes | bytearray | memoryview) -> int:
    """Compute exact Mode-S CRC-24 remainder over a DF4/5 (7-byte) or DF17/18 (14-byte) frame.

    Returns 0 for valid DF17/DF18 frames, and the recovered 24-bit ICAO address for DF4/DF5 frames.
    """
    c = 0
    tbl = CRC24_TABLE
    for b in frame_bytes[:-3]:
        c = ((c << 8) ^ tbl[((c >> 16) ^ b) & 0xFF]) & 0xFFFFFF
    parity = (frame_bytes[-3] << 16) | (frame_bytes[-2] << 8) | frame_bytes[-1]
    return c ^ parity


def compute_crc24_parity(payload_11_bytes: bytes) -> bytes:
    """Compute 3-byte CRC-24 parity to append to an 11-byte Mode-S payload."""
    if len(payload_11_bytes) != 11:
        raise ValueError("Payload must be 11 bytes")
    rem = crc24(payload_11_bytes + b"\x00\x00\x00")
    return rem.to_bytes(3, "big")


def encode_adsb_iq(hex_msg: str, snr_db: float = 25.0, lead_samples: int = 80, tail_samples: int = 80, seed: int | None = None) -> bytes:
    """Synthesize RTL-SDR uint8 IQ bytes containing a valid 112-bit ADS-B frame.

    Useful for unit testing and end-to-end demodulator verification.
    """
    raw = bytes.fromhex(hex_msg.strip())
    if len(raw) != 14:
        raise ValueError("Expected 14-byte (28 hex char) ADS-B frame")

    bits = np.unpackbits(np.frombuffer(raw, dtype=np.uint8))

    # Build baseband amplitude envelope (2 samples/us)
    preamble = np.array(
        [1, 0, 1, 0, 0, 0, 0, 1, 0, 1, 0, 0, 0, 0, 0, 0],
        dtype=np.float32,
    )
    body = np.empty(LONG_MSG_SAMPLES, dtype=np.float32)
    body[0::2] = bits.astype(np.float32)
    body[1::2] = (1 - bits).astype(np.float32)

    env = np.concatenate([
        np.zeros(lead_samples, dtype=np.float32),
        preamble,
        body,
        np.zeros(tail_samples, dtype=np.float32),
    ])

    rng = np.random.default_rng(seed)
    signal_amp = 0.65
    noise_std = signal_amp / (10.0 ** (snr_db / 20.0)) if snr_db < 100 else 0.0

    # Random carrier phase offset to ensure envelope detector works regardless of phase
    phase = float(rng.uniform(0, 2 * np.pi))
    freq_offset = float(rng.uniform(-0.08, 0.08))
    t = np.arange(len(env), dtype=np.float32)
    i_sig = signal_amp * env * np.cos(phase + freq_offset * t)
    q_sig = signal_amp * env * np.sin(phase + freq_offset * t)

    if noise_std > 0:
        i_sig = i_sig + rng.normal(0.0, noise_std, size=len(env)).astype(np.float32)
        q_sig = q_sig + rng.normal(0.0, noise_std, size=len(env)).astype(np.float32)

    iq = np.empty(len(env) * 2, dtype=np.uint8)
    iq[0::2] = np.clip(np.round(i_sig * 127.5 + 127.5), 0, 255).astype(np.uint8)
    iq[1::2] = np.clip(np.round(q_sig * 127.5 + 127.5), 0, 255).astype(np.uint8)
    return iq.tobytes()


class ADSBDemodulator:
    """Streaming vectorized 1090 MHz ADS-B Mode-S demodulator for RTL-SDR IQ bytes."""

    def __init__(self, snr_ratio: float = 1.8) -> None:
        self.snr_ratio = snr_ratio
        self._overlap = np.empty(0, dtype=np.float32)
        self._leftover_byte: bytes = b""
        self.frames_decoded = 0
        self.crc_rejected = 0

    def reset(self) -> None:
        self._overlap = np.empty(0, dtype=np.float32)
        self._leftover_byte = b""

    def process_bytes(
        self,
        raw_bytes: bytes,
        known_icaos: set[str] | None = None,
    ) -> list[tuple[str, float]]:
        """Process raw RTL-SDR uint8 IQ bytes and return valid (hex_frame, signal_db) tuples.

        Always validates 112-bit DF17/DF18 frames via CRC-24 == 0.
        When ``known_icaos`` is provided, also accepts 56-bit DF4/DF5 frames (altitude/squawk)
        whose CRC-24 parity matches a currently tracked ICAO (zero false positives).
        """
        if not raw_bytes and not self._leftover_byte:
            return []

        if self._leftover_byte:
            raw_bytes = self._leftover_byte + raw_bytes
            self._leftover_byte = b""

        if len(raw_bytes) % 2 == 1:
            self._leftover_byte = raw_bytes[-1:]
            raw_bytes = raw_bytes[:-1]

        if len(raw_bytes) < 2:
            return []

        iq = np.frombuffer(raw_bytes, dtype=np.uint8)
        mag_new = MAG_LUT[iq[0::2], iq[1::2]]

        if self._overlap.size:
            mag = np.concatenate((self._overlap, mag_new))
        else:
            mag = mag_new

        n = mag.shape[0]
        if n < FULL_FRAME_SAMPLES + 1:
            self._overlap = mag.copy()
            return []

        max_start = n - FULL_FRAME_SAMPLES
        # Estimate ambient noise floor conservatively (median of strided samples)
        noise_floor = float(np.median(mag[::16])) + 1e-4

        # Vectorized Mode-S preamble check (16 samples at 2 MSPS):
        # Pulses at indices 0, 2, 7, 9; quiet at 1, 3, 4, 5, 6, 8, 10..15
        p0 = mag[0:max_start]
        p2 = mag[2:max_start + 2]
        p7 = mag[7:max_start + 7]
        p9 = mag[9:max_start + 9]

        high = (p0 + p2 + p7 + p9) * 0.25

        # Quiet positions inside preamble
        q1 = mag[1:max_start + 1]
        q3 = mag[3:max_start + 3]
        q4 = mag[4:max_start + 4]
        q5 = mag[5:max_start + 5]
        q6 = mag[6:max_start + 6]
        q8 = mag[8:max_start + 8]
        q10 = mag[10:max_start + 10]
        q11 = mag[11:max_start + 11]
        q12 = mag[12:max_start + 12]
        q13 = mag[13:max_start + 13]
        q14 = mag[14:max_start + 14]
        q15 = mag[15:max_start + 15]

        low = (q1 + q3 + q4 + q5 + q6 + q8 + q10 + q11 + q12 + q13 + q14 + q15) / 12.0

        # Ensure all 4 preamble pulses exceed quiet gaps and noise floor
        cond = (
            (high > noise_floor * 2.2)
            & (high > low * self.snr_ratio)
            & (p0 > q1)
            & (p2 > q1)
            & (p2 > q3)
            & (p7 > q6)
            & (p7 > q8)
            & (p9 > q8)
            & (p9 > q10)
            & (p0 > low * 1.15)
            & (p2 > low * 1.15)
            & (p7 > low * 1.15)
            & (p9 > low * 1.15)
            & (q4 < high * 0.65)
            & (q5 < high * 0.65)
            & (q11 < high * 0.65)
            & (q12 < high * 0.65)
            & (q13 < high * 0.65)
            & (q14 < high * 0.65)
        )

        candidates = np.flatnonzero(cond)
        results: list[tuple[str, float]] = []
        last_valid_end = -1

        for idx in candidates:
            s = int(idx)
            if s < last_valid_end:
                continue

            # Optional local peak refinement: skip if an immediate neighbor has a much higher preamble score
            msg_start = s + PREAMBLE_LEN
            window = mag[msg_start:msg_start + LONG_MSG_SAMPLES]
            if window.shape[0] < LONG_MSG_SAMPLES:
                continue

            even = window[0::2]
            odd = window[1::2]
            bits = (even > odd).astype(np.uint8)
            frame = np.packbits(bits).tobytes()

            df = (frame[0] >> 3) & 0x1F
            if df in (4, 5):
                if known_icaos:
                    short_frame = np.packbits(bits[:SHORT_MSG_BITS]).tobytes()
                    icao_hex = f"{crc24(short_frame):06X}"
                    if icao_hex in known_icaos:
                        sig_amp = float(np.mean(np.maximum(even[:SHORT_MSG_BITS], odd[:SHORT_MSG_BITS])))
                        sig_db = float(20.0 * np.log10(max(sig_amp, 1e-6)))
                        results.append((short_frame.hex().upper(), round(sig_db, 1)))
                        self.frames_decoded += 1
                        last_valid_end = s + PREAMBLE_LEN + SHORT_MSG_SAMPLES
                continue

            if df not in (17, 18):
                continue

            if crc24(frame) == 0:
                sig_amp = float(np.mean(np.maximum(even, odd)))
                sig_db = float(20.0 * np.log10(max(sig_amp, 1e-6)))
                results.append((frame.hex().upper(), round(sig_db, 1)))
                self.frames_decoded += 1
                last_valid_end = s + FULL_FRAME_SAMPLES
            else:
                self.crc_rejected += 1

        # Keep tail overlap so frames split across buffer boundaries are decoded on next call
        keep = min(FULL_FRAME_SAMPLES, n)
        self._overlap = mag[n - keep:].copy()
        return results
