"""Tests for the pure NumPy 1090 MHz ADS-B IQ demodulator."""

from __future__ import annotations

from backend.adsb.demodulator import ADSBDemodulator, crc24, encode_adsb_iq

# Real, valid DF17 Mode-S ADS-B frames (CRC-24 == 0)
VALID_IDENT = "8D4840D6202CC371C32CE0576098"
VALID_POS_EVEN = "8D40621D58C382D690C8AC2863A7"
VALID_POS_ODD = "8D40621D58C386435CC412692AD6"
VALID_VEL = "8D485020994409940838175B284F"


def test_crc24_valid_and_corrupted() -> None:
    assert crc24(bytes.fromhex(VALID_IDENT)) == 0
    assert crc24(bytes.fromhex(VALID_POS_EVEN)) == 0
    corrupted = bytearray(bytes.fromhex(VALID_IDENT))
    corrupted[5] ^= 0x01
    assert crc24(corrupted) != 0


def test_demodulator_clean_frames() -> None:
    demod = ADSBDemodulator()
    iq = b"".join(
        [
            encode_adsb_iq(VALID_IDENT, snr_db=35.0, seed=1),
            encode_adsb_iq(VALID_POS_EVEN, snr_db=35.0, seed=2),
            encode_adsb_iq(VALID_VEL, snr_db=35.0, seed=3),
        ]
    )
    decoded = [hex_msg for hex_msg, _sig in demod.process_bytes(iq)]
    assert decoded == [VALID_IDENT, VALID_POS_EVEN, VALID_VEL]


def test_demodulator_noisy_frames() -> None:
    demod = ADSBDemodulator()
    iq = encode_adsb_iq(VALID_POS_ODD, snr_db=18.0, lead_samples=120, tail_samples=120, seed=7)
    decoded = [hex_msg for hex_msg, _sig in demod.process_bytes(iq)]
    assert VALID_POS_ODD in decoded


def test_demodulator_split_across_buffer_boundary() -> None:
    demod = ADSBDemodulator()
    iq = encode_adsb_iq(VALID_IDENT, snr_db=30.0, lead_samples=40, tail_samples=60, seed=9)
    # Split right inside the frame body (even byte boundary)
    split = (len(iq) // 2) & ~1
    out1 = demod.process_bytes(iq[:split])
    out2 = demod.process_bytes(iq[split:])
    found = [h for h, _ in out1 + out2]
    assert found == [VALID_IDENT]


def test_demodulator_rejects_corrupted_crc() -> None:
    bad = bytearray(bytes.fromhex(VALID_IDENT))
    bad[-1] ^= 0xFF
    iq = encode_adsb_iq(bad.hex().upper(), snr_db=35.0, seed=11)
    demod = ADSBDemodulator()
    assert demod.process_bytes(iq) == []
