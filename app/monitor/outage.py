"""Outage and micro-dropout detection.

A single failed target never opens an incident. An incident opens when the
link is fully offline, or when at least two targets fail and they are a
majority. It stays open through a one-sample recovery so a flap is one event,
then closes on the second healthy sample. The end time is the first healthy
sample, not the confirmation sample.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.metrics import ProbeSample, classify_incident, incident_reason, is_loss_burst

CLEAR_STREAK = 2


def incident_active(sample: ProbeSample) -> bool:
    if sample.state == "offline":
        return True
    return is_loss_burst(sample.success_count, sample.attempt_count)


@dataclass
class Incident:
    start_ts: float
    saw_offline: bool
    peak_loss_pct: float
    clear_streak: int = 0
    pending_end: float | None = None

    def preview(self, now: float) -> dict:
        end = now
        duration = max(0.0, end - self.start_ts)
        kind, severity = classify_incident(duration, self.saw_offline)
        return {
            "start_ts": self.start_ts,
            "end_ts": None,
            "duration_s": duration,
            "kind": kind,
            "severity": severity,
            "reason": incident_reason(self.saw_offline, kind),
            "peak_loss_pct": self.peak_loss_pct,
            "open": True,
            "saw_offline": self.saw_offline,
        }


@dataclass
class DetectorStep:
    opened: bool
    changed: bool
    closed: dict | None
    current: dict | None


class OutageDetector:
    def __init__(self, clear_streak: int = CLEAR_STREAK) -> None:
        if clear_streak < 1:
            raise ValueError("clear_streak must be at least 1")
        self.clear_streak = clear_streak
        self.incident: Incident | None = None

    def update(self, sample: ProbeSample) -> DetectorStep:
        active = incident_active(sample)
        opened = False
        changed = False
        closed: dict | None = None

        if active:
            if self.incident is None:
                self.incident = Incident(
                    start_ts=sample.ts,
                    saw_offline=sample.state == "offline",
                    peak_loss_pct=sample.instant_loss_pct,
                )
                opened = True
            else:
                if sample.state == "offline":
                    self.incident.saw_offline = True
                self.incident.peak_loss_pct = max(self.incident.peak_loss_pct, sample.instant_loss_pct)
                self.incident.clear_streak = 0
                self.incident.pending_end = None
                changed = True
        elif self.incident is not None:
            self.incident.clear_streak += 1
            if self.incident.clear_streak == 1:
                self.incident.pending_end = sample.ts
            changed = True
            if self.incident.clear_streak >= self.clear_streak:
                end = self.incident.pending_end if self.incident.pending_end is not None else sample.ts
                duration = max(0.0, end - self.incident.start_ts)
                kind, severity = classify_incident(duration, self.incident.saw_offline)
                closed = {
                    "start_ts": self.incident.start_ts,
                    "end_ts": end,
                    "duration_s": duration,
                    "kind": kind,
                    "severity": severity,
                    "reason": incident_reason(self.incident.saw_offline, kind),
                    "peak_loss_pct": self.incident.peak_loss_pct,
                    "open": False,
                    "saw_offline": self.incident.saw_offline,
                }
                self.incident = None

        current = None if self.incident is None else self.incident.preview(sample.ts)
        return DetectorStep(opened=opened, changed=changed, closed=closed, current=current)
