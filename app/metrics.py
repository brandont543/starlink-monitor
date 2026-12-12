"""Pure measurement math shared by probing, speed tests, storage, and the API."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field


def median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (float(ordered[mid - 1]) + float(ordered[mid])) / 2.0


def percentile(values: list[float], pct: float) -> float | None:
    """Linear-interpolated percentile. ``pct`` is 0-100."""
    if not values:
        return None
    if pct < 0 or pct > 100:
        raise ValueError("percentile must be between 0 and 100")
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(ordered[int(rank)])
    weight = rank - low
    return float(ordered[low]) * (1.0 - weight) + float(ordered[high]) * weight


def rfc3550_jitter(samples: list[float]) -> float | None:
    """RFC 3550 interarrival jitter over successive RTT samples, in the same unit."""
    if not samples:
        return None
    if len(samples) == 1:
        return 0.0
    jitter = 0.0
    previous = samples[0]
    for sample in samples[1:]:
        delta = abs(sample - previous)
        jitter += (delta - jitter) / 16.0
        previous = sample
    return jitter


def mbps(num_bytes: float, seconds: float) -> float:
    if seconds <= 0:
        raise ValueError("seconds must be positive")
    if num_bytes < 0:
        raise ValueError("bytes must be non-negative")
    return (num_bytes * 8.0) / seconds / 1_000_000.0


def plan_transfer_bytes(
    probe_mbps: float,
    target_seconds: float,
    *,
    min_bytes: int,
    max_bytes: int,
) -> int:
    """Size the next transfer so it fills about ``target_seconds``, within caps."""
    if target_seconds <= 0:
        raise ValueError("target_seconds must be positive")
    if min_bytes < 1 or max_bytes < min_bytes:
        raise ValueError("invalid byte bounds")
    if probe_mbps <= 0:
        return min_bytes
    estimate = int(probe_mbps * 1_000_000.0 / 8.0 * target_seconds)
    return max(min_bytes, min(max_bytes, estimate))


@dataclass(frozen=True)
class TransferOutcome:
    nbytes: int
    seconds: float


def parallel_mbps(outcomes: list[TransferOutcome]) -> float:
    """Throughput of streams that started together: total bytes over the longest stream."""
    good = [item for item in outcomes if item.nbytes > 0 and item.seconds > 0]
    if not good:
        raise ValueError("no transfer data")
    total = sum(item.nbytes for item in good)
    wall = max(item.seconds for item in good)
    return mbps(total, wall)


def merge_duration(intervals: list[tuple[float, float]]) -> float:
    """Seconds covered by the union of [start, end] intervals."""
    if not intervals:
        return 0.0
    ordered = sorted((start, end) for start, end in intervals if end > start)
    if not ordered:
        return 0.0
    total = 0.0
    cursor_start, cursor_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= cursor_end:
            cursor_end = max(cursor_end, end)
        else:
            total += cursor_end - cursor_start
            cursor_start, cursor_end = start, end
    total += cursor_end - cursor_start
    return total


def loss_percent(success_count: int, attempt_count: int) -> float:
    if attempt_count <= 0:
        return 0.0
    failed = max(0, attempt_count - success_count)
    return 100.0 * failed / attempt_count


def is_loss_burst(success_count: int, attempt_count: int) -> bool:
    """True when most ping targets failed, and a single host cannot trip it alone."""
    if attempt_count < 2:
        return False
    failed = attempt_count - success_count
    return failed >= 2 and failed >= success_count


@dataclass(frozen=True)
class TargetResult:
    target: str
    ok: bool
    latency_ms: float | None
    method: str
    error: str | None = None


def classify_state(results: list[TargetResult], dns_ok: bool, http_ok: bool) -> str:
    """Online / degraded / offline.

    A full outage (``offline``) requires every ping target, DNS, and HTTP to fail.
    One dead target is not an outage.
    """
    ping_ok = sum(1 for item in results if item.ok)
    ping_n = len(results)
    extras = int(bool(dns_ok)) + int(bool(http_ok))
    if ping_ok + extras == 0:
        return "offline"
    if ping_n == 0:
        return "online" if extras >= 2 else "degraded"
    if ping_ok == 0:
        return "degraded"
    if ping_ok == 1 and ping_n >= 3 and extras == 0:
        return "degraded"
    return "online"


def select_probe_method(
    icmp_results: list[TargetResult] | None,
    tcp_results: list[TargetResult] | None,
    current: str,
) -> str:
    """Lock onto ICMP when it works, else TCP if the path is up, else keep searching.

    ``icmp_results is None`` means the ping program is not available.
    """
    if icmp_results is None:
        return "tcp"
    icmp_ok = any(item.ok for item in icmp_results)
    tcp_ok = any(item.ok for item in (tcp_results or []))
    if icmp_ok:
        return "icmp"
    if tcp_ok:
        return "tcp"
    if current in ("icmp", "tcp"):
        return current
    return "auto"


def classify_incident(duration_s: float, saw_offline: bool) -> tuple[str, str]:
    """Return ``(kind, severity)`` for a finished or in-progress incident."""
    if duration_s < 0:
        duration_s = 0.0
    if saw_offline and duration_s >= 600:
        return "outage", "critical"
    if saw_offline and duration_s >= 60:
        return "outage", "major"
    if saw_offline and duration_s >= 10:
        return "outage", "minor"
    if not saw_offline and duration_s >= 60:
        return "micro", "minor"
    return "micro", "micro"


def incident_reason(saw_offline: bool, kind: str) -> str:
    if saw_offline and kind == "outage":
        return "All connectivity checks failed"
    if saw_offline:
        return "Brief drop — all checks failed, then recovered"
    return "Instability — most ping targets failed"


@dataclass(frozen=True)
class Rating:
    rating: str
    detail: str


def _fmt(value: float | None, suffix: str, digits: int = 0) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}{suffix}"


def readiness(
    *,
    p95_ms: float | None,
    jitter_ms: float | None,
    loss_pct: float | None,
    download_mbps: float | None,
    upload_mbps: float | None,
    latency_samples: int,
    speed_tests: int,
) -> dict[str, dict[str, str]]:
    """Practical Starlink-aware ratings, not fiber ideals."""
    pending_latency = "Need a few minutes of latency samples and at least one speed test."

    def video() -> Rating:
        if latency_samples < 5 or speed_tests < 1 or None in (p95_ms, jitter_ms, loss_pct, download_mbps, upload_mbps):
            return Rating("pending", pending_latency)
        assert p95_ms is not None and jitter_ms is not None and loss_pct is not None
        assert download_mbps is not None and upload_mbps is not None
        detail = (
            f"p95 {_fmt(p95_ms, ' ms')}, jitter {_fmt(jitter_ms, ' ms')}, "
            f"loss {_fmt(loss_pct, '%', 1)}, {download_mbps:.0f}/{upload_mbps:.0f} Mbps."
        )
        if download_mbps >= 3 and upload_mbps >= 3 and p95_ms <= 120 and loss_pct <= 1.5 and jitter_ms <= 30:
            return Rating("good", "Comfortable for HD calls. " + detail)
        if download_mbps >= 1.5 and upload_mbps >= 1 and p95_ms <= 200 and loss_pct <= 4:
            return Rating("fair", "Usable, with some compromise on group calls. " + detail)
        return Rating("poor", "Tight for real-time calls. " + detail)

    def gaming() -> Rating:
        if latency_samples < 5 or speed_tests < 1 or None in (p95_ms, jitter_ms, loss_pct, download_mbps, upload_mbps):
            return Rating("pending", pending_latency)
        assert p95_ms is not None and jitter_ms is not None and loss_pct is not None
        assert download_mbps is not None and upload_mbps is not None
        detail = (
            f"p95 {_fmt(p95_ms, ' ms')}, jitter {_fmt(jitter_ms, ' ms')}, "
            f"loss {_fmt(loss_pct, '%', 1)}, {download_mbps:.0f}/{upload_mbps:.0f} Mbps."
        )
        if p95_ms <= 80 and jitter_ms <= 25 and loss_pct <= 1 and download_mbps >= 5 and upload_mbps >= 3:
            return Rating("good", "Responsive enough for most online games. " + detail)
        if p95_ms <= 130 and jitter_ms <= 45 and loss_pct <= 3 and download_mbps >= 3 and upload_mbps >= 1:
            return Rating("fair", "Playable for many games; competitive shooters may feel it. " + detail)
        return Rating("poor", "Latency, jitter, or loss will show up in game. " + detail)

    def streaming() -> Rating:
        if speed_tests < 1 or download_mbps is None or loss_pct is None or latency_samples < 5:
            return Rating("pending", "Need loss samples and at least one speed test.")
        detail = f"{download_mbps:.0f} Mbps down, loss {_fmt(loss_pct, '%', 1)}."
        if download_mbps >= 25 and loss_pct <= 1.5:
            return Rating("good", "Enough headroom for 4K-class streaming. " + detail)
        if download_mbps >= 5 and loss_pct <= 4:
            return Rating("fair", "Comfortable for HD, short of a reliable 4K margin. " + detail)
        return Rating("poor", "Expect stalls or a drop to a lower quality. " + detail)

    def browsing() -> Rating:
        if latency_samples < 5 or speed_tests < 1 or None in (p95_ms, loss_pct, download_mbps):
            return Rating("pending", pending_latency)
        assert p95_ms is not None and loss_pct is not None and download_mbps is not None
        detail = f"{download_mbps:.0f} Mbps down, p95 {_fmt(p95_ms, ' ms')}, loss {_fmt(loss_pct, '%', 1)}."
        if download_mbps >= 5 and p95_ms <= 150 and loss_pct <= 2:
            return Rating("good", "Pages should feel snappy. " + detail)
        if download_mbps >= 1 and p95_ms <= 300 and loss_pct <= 6:
            return Rating("fair", "Usable browsing, occasionally sluggish. " + detail)
        return Rating("poor", "Browsing will feel slow or stall. " + detail)

    return {
        "video_calls": {"rating": video().rating, "detail": video().detail},
        "gaming": {"rating": gaming().rating, "detail": gaming().detail},
        "streaming": {"rating": streaming().rating, "detail": streaming().detail},
        "browsing": {"rating": browsing().rating, "detail": browsing().detail},
    }


def server_delay_ms(header_values: list[str]) -> float:
    """Sum Cloudflare server-side durations so they can be removed from a client RTT.

    Counts ``cfSpeed*`` and ``cfReqDur`` ``dur=`` values. Ignores the edge's own
    ``cfL4`` RTT, which is not the client's delay.
    """
    total = 0.0
    for header in header_values:
        for part in header.split(","):
            piece = part.strip()
            if "dur=" not in piece:
                continue
            name = piece.split(";", 1)[0].strip()
            if not (name.startswith("cfSpeed") or name.startswith("cfReqDur")):
                continue
            raw = piece.split("dur=", 1)[1].split(";", 1)[0].strip()
            try:
                total += float(raw)
            except ValueError:
                continue
    return total


def chart_bucket(range_key: str, span_s: float) -> float:
    presets = {
        "1h": 5.0,
        "6h": 20.0,
        "24h": 60.0,
        "3d": 180.0,
        "7d": 300.0,
    }
    if range_key in presets:
        return presets[range_key]
    if span_s <= 0:
        return 60.0
    return max(5.0, span_s / 800.0)


def export_bucket(range_key: str, span_s: float) -> float:
    chart = chart_bucket(range_key, span_s)
    return chart if chart <= 60 else 60.0


class JitterTracker:
    """Running RFC 3550 jitter. A missing sample leaves the previous value in place."""

    def __init__(self) -> None:
        self._prev: float | None = None
        self.value: float | None = None

    def update(self, rtt_ms: float | None) -> float | None:
        if rtt_ms is None:
            return self.value
        if self._prev is None or self.value is None:
            self._prev = rtt_ms
            self.value = 0.0
            return 0.0
        self.value = self.value + (abs(rtt_ms - self._prev) - self.value) / 16.0
        self._prev = rtt_ms
        return self.value


class RollingLoss:
    def __init__(self, window: int = 20) -> None:
        if window < 1:
            raise ValueError("window must be positive")
        self.window = window
        self._sent: deque[int] = deque()
        self._lost: deque[int] = deque()

    def add(self, sent: int, lost: int) -> float:
        self._sent.append(max(0, sent))
        self._lost.append(max(0, lost))
        while len(self._sent) > self.window:
            self._sent.popleft()
            self._lost.popleft()
        total = sum(self._sent)
        if total <= 0:
            return 0.0
        return 100.0 * sum(self._lost) / total


@dataclass
class ProbeSample:
    ts: float
    state: str
    latency_ms: float | None
    jitter_ms: float | None
    loss_pct: float
    instant_loss_pct: float
    dns_ok: bool
    http_ok: bool
    success_count: int
    attempt_count: int
    method: str
    targets: list[TargetResult] = field(default_factory=list)

    def to_row(self) -> dict:
        return {
            "ts": self.ts,
            "latency_ms": self.latency_ms,
            "jitter_ms": self.jitter_ms,
            "loss_pct": self.loss_pct,
            "instant_loss_pct": self.instant_loss_pct,
            "state": self.state,
            "dns_ok": int(self.dns_ok),
            "http_ok": int(self.http_ok),
            "success_count": self.success_count,
            "attempt_count": self.attempt_count,
            "method": self.method,
            "targets": [
                {
                    "target": item.target,
                    "ok": item.ok,
                    "latency_ms": item.latency_ms,
                    "method": item.method,
                    "error": item.error,
                }
                for item in self.targets
            ],
        }


def assemble_sample(
    *,
    ts: float,
    results: list[TargetResult],
    dns_ok: bool,
    http_ok: bool,
    jitter_ms: float | None,
    rolling_loss: float,
    method: str,
    http_ms: float | None = None,
    dns_ms: float | None = None,
) -> ProbeSample:
    success = sum(1 for item in results if item.ok)
    attempt = len(results)
    instant = loss_percent(success, attempt)
    latencies = [item.latency_ms for item in results if item.ok and item.latency_ms is not None]
    latency = median([value for value in latencies if value is not None])
    if latency is None and http_ok and http_ms is not None:
        latency = http_ms
    elif latency is None and dns_ok and dns_ms is not None:
        latency = dns_ms
    return ProbeSample(
        ts=ts,
        state=classify_state(results, dns_ok, http_ok),
        latency_ms=latency,
        jitter_ms=jitter_ms,
        loss_pct=rolling_loss,
        instant_loss_pct=instant,
        dns_ok=dns_ok,
        http_ok=http_ok,
        success_count=success,
        attempt_count=attempt,
        method=method,
        targets=list(results),
    )


def csv_safe(value: object) -> str:
    """Stop spreadsheet apps from treating a cell as a formula."""
    if value is None:
        return ""
    text = str(value)
    if text[:1] in ("=", "+", "-", "@"):
        return "'" + text
    return text
