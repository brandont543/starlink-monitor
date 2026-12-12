from app.metrics import ProbeSample, TargetResult


def make_sample(
    ts: float,
    *,
    state: str = "online",
    success: int = 3,
    attempt: int = 3,
    latency: float | None = 20.0,
) -> ProbeSample:
    targets = []
    for index in range(attempt):
        ok = index < success
        targets.append(
            TargetResult(
                f"host-{index}",
                ok,
                latency if ok else None,
                "icmp",
                None if ok else "failed",
            )
        )
    instant = 0.0 if attempt == 0 else 100.0 * (attempt - success) / attempt
    offline = state == "offline"
    return ProbeSample(
        ts=ts,
        state=state,
        latency_ms=None if success == 0 else latency,
        jitter_ms=1.0,
        loss_pct=instant,
        instant_loss_pct=instant,
        dns_ok=not offline,
        http_ok=not offline,
        success_count=success,
        attempt_count=attempt,
        method="icmp",
        targets=targets,
    )
