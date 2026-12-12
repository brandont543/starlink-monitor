import asyncio

from app.dishproto import starlink_pb2
from app.monitor.dish import (
    DISH_TIP,
    DishClient,
    derive_dish_state,
    format_signal,
    history_events,
    snapshot_from_status,
    unix_from_ns,
)


def test_derive_state_priority():
    assert derive_dish_state(stow_requested=True, currently_obstructed=True, snr_persistently_low=True, pop_ping_drop_rate=1) == "STOWED"
    assert derive_dish_state(stow_requested=False, currently_obstructed=True, snr_persistently_low=False, pop_ping_drop_rate=0.01) == "OBSTRUCTED"
    assert derive_dish_state(stow_requested=False, currently_obstructed=False, snr_persistently_low=True, pop_ping_drop_rate=0.1) == "SEARCHING"
    assert derive_dish_state(stow_requested=False, currently_obstructed=False, snr_persistently_low=False, pop_ping_drop_rate=0.95) == "NO_DOWNLINK"
    assert derive_dish_state(stow_requested=False, currently_obstructed=False, snr_persistently_low=False, pop_ping_drop_rate=0.01) == "CONNECTED"


def test_signal_format_and_timestamps():
    assert format_signal(0.82)["unit"] == "%"
    assert format_signal(0.82)["value"] == 82.0
    assert format_signal(9.5)["unit"] == "dB"
    assert format_signal(None)["value"] is None
    assert unix_from_ns(1_700_000_000_000_000_000) == 1_700_000_000
    assert unix_from_ns(50_000) is None


def test_status_parser_reads_dish_fields():
    status = starlink_pb2.DishGetStatusResponse()
    status.device_info.hardware_version = "rev_mini"
    status.device_info.software_version = "2026.12.1"
    status.device_state.uptime_s = 12345
    status.pop_ping_latency_ms = 36.5
    status.pop_ping_drop_rate = 0.01
    status.signal_quality = 0.82
    status.downlink_throughput_bps = 80_000_000
    status.uplink_throughput_bps = 8_000_000
    status.eth_speed_mbps = 1000
    status.mobility_class = starlink_pb2.NOMADIC
    status.obstruction_stats.fraction_obstructed = 0.015
    status.obstruction_stats.currently_obstructed = False
    status.alerts.thermal_throttle = True
    status.alerts.unexpected_location = True
    status.is_snr_above_noise_floor = True
    snapshot = snapshot_from_status(status, "192.168.100.1:9200", checked_at=10)
    assert snapshot.reachable is True
    assert snapshot.state == "CONNECTED"
    assert snapshot.hardware_version == "rev_mini"
    assert snapshot.software_version == "2026.12.1"
    assert snapshot.uptime_s == 12345
    assert snapshot.obstruction_fraction == pytest_approx(0.015)
    assert snapshot.currently_obstructed is False
    assert snapshot.pop_ping_latency_ms == pytest_approx(36.5)
    assert "Thermal throttle" in snapshot.alerts
    assert "Roaming / unexpected location" in snapshot.alerts
    assert snapshot.mobility_class == "NOMADIC"
    assert snapshot.eth_speed_mbps == 1000
    public = snapshot.to_public()
    assert public["obstruction_pct"] == pytest_approx(1.5)
    assert public["downlink_mbps"] == pytest_approx(80)
    assert public["signal"]["unit"] == "%"
    assert public["tip"] == ""


def test_history_outages_skip_bogus_timestamps():
    history = starlink_pb2.DishGetHistoryResponse()
    good = history.outages.add()
    good.cause = starlink_pb2.DishOutage.OBSTRUCTED
    good.start_timestamp_ns = 1_700_000_000_000_000_000
    good.duration_ns = 5_000_000_000
    bad = history.outages.add()
    bad.cause = starlink_pb2.DishOutage.BOOTING
    bad.start_timestamp_ns = 1234
    bad.duration_ns = 1_000_000_000
    zero = history.outages.add()
    zero.cause = starlink_pb2.DishOutage.NO_SATS
    zero.start_timestamp_ns = 1_700_000_100_000_000_000
    zero.duration_ns = 0
    events = history_events(history)
    assert len(events) == 1
    assert events[0].cause == "OBSTRUCTED"
    assert events[0].duration_s == pytest_approx(5)


def test_unreachable_dish_is_a_clean_fallback():
    client = DishClient()
    snapshot = asyncio.run(client.poll("127.0.0.1:1", timeout=0.8))
    assert snapshot.reachable is False
    assert snapshot.state is None
    assert "192.168.100.1:9200" in snapshot.tip
    assert snapshot.tip == DISH_TIP
    assert snapshot.to_public()["reachable"] is False


def pytest_approx(value):
    import pytest
    return pytest.approx(value)
