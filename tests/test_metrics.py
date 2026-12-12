import pytest

from app.metrics import (
    JitterTracker,
    RollingLoss,
    TargetResult,
    assemble_sample,
    chart_bucket,
    classify_incident,
    classify_state,
    csv_safe,
    mbps,
    median,
    merge_duration,
    parallel_mbps,
    percentile,
    plan_transfer_bytes,
    readiness,
    rfc3550_jitter,
    select_probe_method,
    server_delay_ms,
)
from app.metrics import TransferOutcome


def _targets(pattern: str) -> list[TargetResult]:
    results = []
    for index, flag in enumerate(pattern):
        ok = flag == "1"
        results.append(TargetResult(f"t{index}", ok, 20.0 if ok else None, "icmp", None if ok else "down"))
    return results


def test_median_and_percentiles():
    assert median([]) is None
    assert median([10, 30, 20]) == 20
    assert median([10, 20]) == 15
    values = list(range(1, 101))
    assert percentile(values, 50) == pytest.approx(50.5)
    assert percentile(values, 95) == pytest.approx(95.05)
    assert percentile(values, 99) == pytest.approx(99.01)
    assert percentile([7], 95) == 7


def test_jitter_tracker_matches_series_formula():
    series = [10.0, 10.0, 26.0, 26.0]
    # 0, then a 16 ms step, then a flat sample: 1 + (0-1)/16.
    assert rfc3550_jitter(series) == pytest.approx(0.9375)
    tracker = JitterTracker()
    latest = None
    for sample in series:
        latest = tracker.update(sample)
    assert latest == pytest.approx(rfc3550_jitter(series))
    assert tracker.update(None) == pytest.approx(latest)


def test_throughput_planning():
    assert mbps(800_000, 0.4) == pytest.approx(16.0)
    assert plan_transfer_bytes(100, 4, min_bytes=2_000_000, max_bytes=25_000_000) == 25_000_000
    assert plan_transfer_bytes(10, 4, min_bytes=2_000_000, max_bytes=25_000_000) == 5_000_000
    assert plan_transfer_bytes(0.1, 4, min_bytes=2_000_000, max_bytes=25_000_000) == 2_000_000
    assert parallel_mbps(
        [TransferOutcome(5_000_000, 0.5), TransferOutcome(5_000_000, 0.8)]
    ) == pytest.approx(100.0)


def test_merge_duration_unions_overlaps():
    assert merge_duration([(0, 10), (5, 15), (20, 25)]) == pytest.approx(20)
    assert merge_duration([(5, 5), (1, 0)]) == 0


def test_single_target_failure_is_not_an_outage():
    assert classify_state(_targets("110"), dns_ok=True, http_ok=True) == "online"
    assert classify_state(_targets("100"), dns_ok=False, http_ok=False) == "degraded"
    assert classify_state(_targets("000"), dns_ok=True, http_ok=False) == "degraded"
    assert classify_state(_targets("000"), dns_ok=False, http_ok=False) == "offline"
    assert classify_state(_targets("111"), dns_ok=False, http_ok=False) == "online"
    assert classify_state([], dns_ok=True, http_ok=True) == "online"
    assert classify_state([], dns_ok=True, http_ok=False) == "degraded"


def test_probe_method_selection():
    icmp_up = _targets("100")
    tcp_up = [TargetResult("t0", True, 15.0, "tcp", None)]
    icmp_down = _targets("000")
    tcp_down = [TargetResult("t0", False, None, "tcp", "down")]
    assert select_probe_method(None, tcp_up, "auto") == "tcp"
    assert select_probe_method(icmp_up, tcp_up, "auto") == "icmp"
    assert select_probe_method(icmp_down, tcp_up, "auto") == "tcp"
    assert select_probe_method(icmp_down, tcp_down, "auto") == "auto"
    assert select_probe_method(icmp_down, tcp_down, "icmp") == "icmp"


def test_incident_severity_boundaries():
    assert classify_incident(2.5, True) == ("micro", "micro")
    assert classify_incident(10, True) == ("outage", "minor")
    assert classify_incident(59.9, True) == ("outage", "minor")
    assert classify_incident(60, True) == ("outage", "major")
    assert classify_incident(600, True) == ("outage", "critical")
    assert classify_incident(90, False) == ("micro", "minor")
    assert classify_incident(5, False) == ("micro", "micro")


def test_assemble_sample_uses_ping_latency_and_http_fallback():
    sample = assemble_sample(
        ts=1,
        results=_targets("101"),
        dns_ok=True,
        http_ok=True,
        jitter_ms=0.5,
        rolling_loss=4.0,
        method="icmp",
        http_ms=80,
    )
    assert sample.state == "online"
    assert sample.latency_ms == 20
    assert sample.loss_pct == 4
    assert sample.instant_loss_pct == pytest.approx(100 / 3)
    fallback = assemble_sample(
        ts=2,
        results=_targets("000"),
        dns_ok=False,
        http_ok=True,
        jitter_ms=None,
        rolling_loss=100,
        method="tcp",
        http_ms=40,
    )
    assert fallback.state == "degraded"
    assert fallback.latency_ms == 40


def test_rolling_loss_window():
    window = RollingLoss(window=2)
    assert window.add(2, 0) == 0
    assert window.add(2, 2) == pytest.approx(50)


def test_readiness_ratings():
    excellent = readiness(
        p95_ms=40, jitter_ms=5, loss_pct=0.2, download_mbps=80, upload_mbps=12,
        latency_samples=100, speed_tests=4,
    )
    assert all(item["rating"] == "good" for item in excellent.values())

    sluggish = readiness(
        p95_ms=180, jitter_ms=10, loss_pct=0.2, download_mbps=100, upload_mbps=10,
        latency_samples=100, speed_tests=2,
    )
    assert sluggish["video_calls"]["rating"] == "fair"
    assert sluggish["gaming"]["rating"] == "poor"
    assert sluggish["streaming"]["rating"] == "good"
    assert sluggish["browsing"]["rating"] == "fair"

    modest = readiness(
        p95_ms=40, jitter_ms=5, loss_pct=0.2, download_mbps=6, upload_mbps=1,
        latency_samples=20, speed_tests=1,
    )
    assert modest["video_calls"]["rating"] == "fair"
    assert modest["gaming"]["rating"] == "fair"
    assert modest["streaming"]["rating"] == "fair"
    assert modest["browsing"]["rating"] == "good"

    pending = readiness(
        p95_ms=None, jitter_ms=None, loss_pct=None, download_mbps=None, upload_mbps=None,
        latency_samples=0, speed_tests=0,
    )
    assert all(item["rating"] == "pending" for item in pending.values())


def test_server_timing_and_csv_safety():
    assert server_delay_ms(["cfSpeedEdge;dur=5, cfSpeedWorker;dur=22"]) == pytest.approx(27)
    assert server_delay_ms(['cfL4;desc="rtt=3528"']) == 0
    assert server_delay_ms([]) == 0
    assert csv_safe("=cmd") == "'=cmd"
    assert csv_safe("ok") == "ok"
    assert csv_safe(None) == ""


def test_chart_buckets():
    assert chart_bucket("1h", 3600) == 5
    assert chart_bucket("7d", 7 * 86400) == 300
    assert chart_bucket("all", 8000) == 10
