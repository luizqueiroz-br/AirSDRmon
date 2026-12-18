"""Tests for pyModeS v3 ADS-B decoder and AircraftTracker."""

from __future__ import annotations

from backend.adsb.decoder import ADSBDecoder, AircraftTracker, haversine_km_bearing

MSG_IDENT = "8D4840D6202CC371C32CE0576098"  # KLM1023, ICAO 4840D6
MSG_POS_EVEN = "8D40621D58C382D690C8AC2863A7"  # ICAO 40621D, 38000 ft, ~52.257, 3.919
MSG_POS_ODD = "8D40621D58C386435CC412692AD6"  # ICAO 40621D, 38000 ft, ~52.266, 3.939
MSG_VEL = "8D485020994409940838175B284F"  # ICAO 485020, GS 159, track ~182.9, VR -832


def test_decode_identification_and_velocity() -> None:
    dec = ADSBDecoder(home_lat=52.0, home_lon=4.0)
    ident = dec.decode(MSG_IDENT, signal_db=-15.2, timestamp=100.0)
    assert ident is not None
    assert ident["icao"] == "4840D6"
    assert ident["callsign"] == "KLM1023"
    assert ident["signal_db"] == -15.2

    vel = dec.decode(MSG_VEL, timestamp=101.0)
    assert vel is not None
    assert vel["icao"] == "485020"
    assert vel["speed_kts"] == 159
    assert 182.0 <= vel["heading_deg"] <= 184.0
    assert vel["vrate_fpm"] == -832


def test_decode_global_and_local_cpr() -> None:
    dec = ADSBDecoder(home_lat=52.0, home_lon=4.0)
    p0 = dec.decode(MSG_POS_EVEN, timestamp=100.0)
    assert p0 is not None
    assert p0["icao"] == "40621D"
    assert p0["alt_ft"] == 38000
    assert abs(p0["lat"] - 52.2572) < 0.02
    assert abs(p0["lon"] - 3.9194) < 0.02

    p1 = dec.decode(MSG_POS_ODD, timestamp=101.0)
    assert p1 is not None
    assert abs(p1["lat"] - 52.2658) < 0.01
    assert abs(p1["lon"] - 3.9389) < 0.01


def test_tracker_trail_distance_and_expiration() -> None:
    tracker = AircraftTracker(home_lat=52.0, home_lon=4.0, stale_timeout_sec=30.0, hold_on_audio_sec=120.0)
    tracker.update_aircraft({"icao": "40621D", "callsign": "TST101", "lat": 52.2, "lon": 4.0, "alt_ft": 30000}, now=10.0)
    tracker.update_aircraft({"icao": "40621D", "lat": 52.25, "lon": 4.05, "alt_ft": 30500}, now=15.0)

    snap = tracker.get_snapshot(now=16.0)
    assert snap["count"] == 1
    ac = snap["aircraft"][0]
    assert ac["callsign"] == "TST101"
    assert len(ac["trail"]) == 2
    expected_dist, _ = haversine_km_bearing(52.0, 4.0, 52.25, 4.05)
    assert abs(ac["distance_km"] - expected_dist) < 0.2

    # Preserved on audio standby past normal stale timeout
    tracker.set_preserve_on_standby(True)
    assert tracker.prune(now=60.0) == 0
    assert tracker.get_snapshot(now=60.0)["count"] == 1

    # Expired once normal ADS-B mode resumes
    tracker.set_preserve_on_standby(False)
    assert tracker.prune(now=60.0) == 1
    assert tracker.get_snapshot(now=60.0)["count"] == 0
