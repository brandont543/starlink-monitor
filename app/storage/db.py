"""SQLite storage in WAL mode, with time-range aggregation for multi-day history."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
import time
from pathlib import Path

from app.metrics import (
    chart_bucket,
    classify_incident,
    csv_safe,
    export_bucket,
    merge_duration,
    percentile,
    readiness,
)

TABLES = """
CREATE TABLE IF NOT EXISTS samples (
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  latency_ms REAL,
  jitter_ms REAL,
  loss_pct REAL NOT NULL,
  instant_loss_pct REAL NOT NULL,
  state TEXT NOT NULL,
  dns_ok INTEGER NOT NULL,
  http_ok INTEGER NOT NULL,
  success_count INTEGER NOT NULL,
  attempt_count INTEGER NOT NULL,
  method TEXT NOT NULL,
  targets_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE INDEX IF NOT EXISTS idx_samples_ts_latency ON samples(ts, latency_ms);

CREATE TABLE IF NOT EXISTS speedtests (
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  download_mbps REAL,
  upload_mbps REAL,
  idle_latency_ms REAL,
  loaded_latency_ms REAL,
  jitter_ms REAL,
  source TEXT NOT NULL,
  ok INTEGER NOT NULL,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_speed_ts ON speedtests(ts);

CREATE TABLE IF NOT EXISTS outages (
  id INTEGER PRIMARY KEY,
  start_ts REAL NOT NULL,
  end_ts REAL,
  duration_s REAL,
  severity TEXT NOT NULL,
  kind TEXT NOT NULL,
  reason TEXT,
  dish_reason TEXT,
  peak_loss_pct REAL,
  open INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_outages_start ON outages(start_ts);
CREATE UNIQUE INDEX IF NOT EXISTS idx_outages_dish_dedupe
  ON outages(start_ts, dish_reason) WHERE kind = 'dish';

CREATE TABLE IF NOT EXISTS dish_samples (
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  state TEXT,
  uptime_s INTEGER,
  obstruction_fraction REAL,
  currently_obstructed INTEGER,
  signal_quality REAL,
  snr_above_noise INTEGER,
  pop_ping_latency_ms REAL,
  pop_ping_drop_rate REAL,
  downlink_bps REAL,
  uplink_bps REAL,
  hardware_version TEXT,
  software_version TEXT,
  mobility_class TEXT,
  alerts_json TEXT,
  outage_cause TEXT,
  eth_speed_mbps INTEGER
);
CREATE INDEX IF NOT EXISTS idx_dish_ts ON dish_samples(ts);

CREATE TABLE IF NOT EXISTS app_settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

INSERT_SAMPLE = """
INSERT INTO samples (
  ts, latency_ms, jitter_ms, loss_pct, instant_loss_pct, state, dns_ok, http_ok,
  success_count, attempt_count, method, targets_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_OUTAGE_SORTS = {
    "start": "start_ts",
    "duration": "COALESCE(duration_s, 1e18)",
    "severity": "severity",
    "kind": "kind",
}
_KINDS = {"outage", "micro", "dish"}
_SEVERITIES = {"micro", "minor", "major", "critical"}


def _num(value):
    if value is None:
        return None
    return float(value)


def _clip(start: float, end: float | None, window_start: float, window_end: float) -> tuple[float, float] | None:
    stop = window_end if end is None else end
    left = max(start, window_start)
    right = min(stop, window_end)
    if right <= left:
        return None
    return left, right


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._init()

    def _init(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL").fetchone()
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.executescript(TABLES)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def ping(self) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1").fetchone()[0] == 1

    def journal_mode(self) -> str:
        with self._lock:
            return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])

    def index_names(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        return {row["name"] for row in rows}

    def load_settings(self) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT json FROM app_settings WHERE id=1").fetchone()
        if row is None:
            return None
        return json.loads(row["json"])

    def save_settings(self, settings: dict) -> None:
        payload = json.dumps(settings)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO app_settings (id, json) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET json=excluded.json
                """,
                (payload,),
            )

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return None if row is None else row["value"]

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, value),
            )

    def _sample_tuple(self, row: dict) -> tuple:
        targets = row.get("targets", [])
        if not isinstance(targets, str):
            targets = json.dumps(targets)
        loss = float(row.get("loss_pct", 0.0))
        return (
            float(row["ts"]),
            _num(row.get("latency_ms")),
            _num(row.get("jitter_ms")),
            loss,
            float(row.get("instant_loss_pct", loss)),
            row["state"],
            int(bool(row.get("dns_ok"))),
            int(bool(row.get("http_ok"))),
            int(row.get("success_count", 0)),
            int(row.get("attempt_count", 0)),
            row.get("method") or "icmp",
            targets,
        )

    def insert_sample(self, row: dict) -> None:
        with self._lock:
            self._conn.execute(INSERT_SAMPLE, self._sample_tuple(row))

    def insert_samples(self, rows: list[dict]) -> None:
        tuples = [self._sample_tuple(row) for row in rows]
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.executemany(INSERT_SAMPLE, tuples)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def insert_speedtest(self, row: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO speedtests (
                  ts, download_mbps, upload_mbps, idle_latency_ms, loaded_latency_ms,
                  jitter_ms, source, ok, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(row.get("ts", time.time())),
                    _num(row.get("download_mbps")),
                    _num(row.get("upload_mbps")),
                    _num(row.get("idle_latency_ms")),
                    _num(row.get("loaded_latency_ms")),
                    _num(row.get("jitter_ms")),
                    row.get("source") or "manual",
                    int(bool(row.get("ok"))),
                    row.get("error"),
                ),
            )

    def latest_speedtest(self) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM speedtests WHERE ok=1 ORDER BY ts DESC LIMIT 1"
            ).fetchone()
        return None if row is None else self._speed_dict(row)

    def latest_sample_ts(self) -> float | None:
        with self._lock:
            row = self._conn.execute("SELECT MAX(ts) AS ts FROM samples").fetchone()
        if row is None or row["ts"] is None:
            return None
        return float(row["ts"])

    def open_outage(self, incident: dict) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO outages (
                  start_ts, end_ts, duration_s, severity, kind, reason, dish_reason, peak_loss_pct, open
                ) VALUES (?, NULL, ?, ?, ?, ?, NULL, ?, 1)
                """,
                (
                    float(incident["start_ts"]),
                    float(incident["duration_s"]),
                    incident["severity"],
                    incident["kind"],
                    incident.get("reason"),
                    _num(incident.get("peak_loss_pct")),
                ),
            )
            return int(cur.lastrowid)

    def update_open_outage(self, outage_id: int, incident: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE outages
                SET duration_s=?, severity=?, kind=?, reason=?, peak_loss_pct=?
                WHERE id=? AND open=1
                """,
                (
                    float(incident["duration_s"]),
                    incident["severity"],
                    incident["kind"],
                    incident.get("reason"),
                    _num(incident.get("peak_loss_pct")),
                    outage_id,
                ),
            )

    def close_outage(self, outage_id: int, incident: dict) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE outages
                SET end_ts=?, duration_s=?, severity=?, kind=?, reason=?, peak_loss_pct=?, open=0
                WHERE id=?
                """,
                (
                    float(incident["end_ts"]),
                    float(incident["duration_s"]),
                    incident["severity"],
                    incident["kind"],
                    incident.get("reason"),
                    _num(incident.get("peak_loss_pct")),
                    outage_id,
                ),
            )

    def close_open_outages(self, now: float) -> int:
        """Close incidents left open by a previous process, ending at the last sample."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, start_ts, reason FROM outages WHERE open=1 AND kind != 'dish'"
            ).fetchall()
            if not rows:
                return 0
            last = self._conn.execute("SELECT MAX(ts) AS ts FROM samples").fetchone()["ts"]
            end = float(last) if last is not None else float(now)
            for row in rows:
                end_ts = max(float(row["start_ts"]), end)
                reason = row["reason"] or "Connectivity incident"
                if "monitor restarted" not in reason:
                    reason = f"{reason} (monitor restarted)"
                self._conn.execute(
                    "UPDATE outages SET end_ts=?, duration_s=?, open=0, reason=? WHERE id=?",
                    (end_ts, end_ts - float(row["start_ts"]), reason, row["id"]),
                )
            return len(rows)

    def insert_dish_outage(self, start_ts: float, duration_s: float, cause: str) -> bool:
        if duration_s <= 0:
            return False
        severity = classify_incident(duration_s, True)[1]
        rounded = round(float(start_ts), 3)
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO outages (
                      start_ts, end_ts, duration_s, severity, kind, reason, dish_reason, open
                    ) VALUES (?, ?, ?, ?, 'dish', ?, ?, 0)
                    """,
                    (
                        rounded,
                        rounded + float(duration_s),
                        float(duration_s),
                        severity,
                        f"Dish reported {cause}",
                        cause,
                    ),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def insert_dish_sample(self, row: dict) -> None:
        alerts = row.get("alerts") or []
        if not isinstance(alerts, str):
            alerts = json.dumps(alerts)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO dish_samples (
                  ts, state, uptime_s, obstruction_fraction, currently_obstructed, signal_quality,
                  snr_above_noise, pop_ping_latency_ms, pop_ping_drop_rate, downlink_bps, uplink_bps,
                  hardware_version, software_version, mobility_class, alerts_json, outage_cause, eth_speed_mbps
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(row["ts"]),
                    row.get("state"),
                    row.get("uptime_s"),
                    _num(row.get("obstruction_fraction")),
                    row.get("currently_obstructed"),
                    _num(row.get("signal_quality")),
                    row.get("snr_above_noise"),
                    _num(row.get("pop_ping_latency_ms")),
                    _num(row.get("pop_ping_drop_rate")),
                    _num(row.get("downlink_bps")),
                    _num(row.get("uplink_bps")),
                    row.get("hardware_version"),
                    row.get("software_version"),
                    row.get("mobility_class"),
                    alerts,
                    row.get("outage_cause"),
                    row.get("eth_speed_mbps"),
                ),
            )

    def _bucket_samples(self, start: float, end: float, bucket: float) -> list[dict]:
        rows = self._conn.execute(
            """
            SELECT
              CAST(ts / ? AS INTEGER) * ? AS bucket,
              AVG(latency_ms) AS latency_ms,
              AVG(jitter_ms) AS jitter_ms,
              AVG(loss_pct) AS loss_pct,
              SUM(CASE WHEN state = 'offline' THEN 1 ELSE 0 END) AS offline_n
            FROM samples
            WHERE ts >= ? AND ts <= ?
            GROUP BY CAST(ts / ? AS INTEGER)
            ORDER BY bucket
            """,
            (bucket, bucket, start, end, bucket),
        ).fetchall()
        return [
            {
                "t": float(row["bucket"]),
                "latency_ms": _num(row["latency_ms"]),
                "jitter_ms": _num(row["jitter_ms"]),
                "loss_pct": _num(row["loss_pct"]),
                "offline": int(row["offline_n"] or 0) > 0,
            }
            for row in rows
        ]

    def _raw_samples(self, start: float, end: float) -> list[dict]:
        count = self._conn.execute(
            "SELECT COUNT(*) AS n FROM samples WHERE ts>=? AND ts<=?",
            (start, end),
        ).fetchone()["n"]
        if count > 200_000:
            raise ValueError("Raw export is limited to 200,000 samples. Pick a shorter range.")
        rows = self._conn.execute(
            """
            SELECT ts, latency_ms, jitter_ms, loss_pct, state
            FROM samples WHERE ts>=? AND ts<=? ORDER BY ts
            """,
            (start, end),
        ).fetchall()
        return [
            {
                "t": float(row["ts"]),
                "latency_ms": _num(row["latency_ms"]),
                "jitter_ms": _num(row["jitter_ms"]),
                "loss_pct": _num(row["loss_pct"]),
                "state": row["state"],
            }
            for row in rows
        ]

    def _speed_rows(self, start: float, end: float) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM speedtests WHERE ts>=? AND ts<=? ORDER BY ts",
            (start, end),
        ).fetchall()
        return [self._speed_dict(row) for row in rows]

    def _speed_dict(self, row: sqlite3.Row) -> dict:
        return {
            "t": float(row["ts"]),
            "ts": float(row["ts"]),
            "download_mbps": _num(row["download_mbps"]),
            "upload_mbps": _num(row["upload_mbps"]),
            "idle_latency_ms": _num(row["idle_latency_ms"]),
            "loaded_latency_ms": _num(row["loaded_latency_ms"]),
            "jitter_ms": _num(row["jitter_ms"]),
            "source": row["source"],
            "ok": bool(row["ok"]),
            "error": row["error"],
        }

    def _dish_buckets(self, start: float, end: float, bucket: float) -> list[dict]:
        rows = self._conn.execute(
            """
            SELECT
              CAST(ts / ? AS INTEGER) * ? AS bucket,
              AVG(obstruction_fraction) AS obstruction_fraction,
              MAX(currently_obstructed) AS currently_obstructed,
              AVG(pop_ping_latency_ms) AS pop_ping_latency_ms,
              AVG(downlink_bps) AS downlink_bps,
              AVG(uplink_bps) AS uplink_bps,
              AVG(signal_quality) AS signal_quality
            FROM dish_samples
            WHERE ts >= ? AND ts <= ?
            GROUP BY CAST(ts / ? AS INTEGER)
            ORDER BY bucket
            """,
            (bucket, bucket, start, end, bucket),
        ).fetchall()
        return [
            {
                "t": float(row["bucket"]),
                "obstruction_fraction": _num(row["obstruction_fraction"]),
                "obstruction_pct": None
                if row["obstruction_fraction"] is None
                else float(row["obstruction_fraction"]) * 100.0,
                "currently_obstructed": bool(row["currently_obstructed"]),
                "pop_ping_latency_ms": _num(row["pop_ping_latency_ms"]),
                "downlink_mbps": None if row["downlink_bps"] is None else float(row["downlink_bps"]) / 1_000_000.0,
                "uplink_mbps": None if row["uplink_bps"] is None else float(row["uplink_bps"]) / 1_000_000.0,
                "signal_quality": _num(row["signal_quality"]),
            }
            for row in rows
        ]

    def _outage_rows(self, start: float, end: float) -> list[sqlite3.Row]:
        return self._conn.execute(
            """
            SELECT * FROM outages
            WHERE start_ts <= ? AND (end_ts IS NULL OR end_ts >= ?)
            ORDER BY start_ts
            """,
            (end, start),
        ).fetchall()

    def list_outages(
        self,
        start: float,
        end: float,
        *,
        kind: str = "all",
        severity: str = "all",
        sort: str = "start",
        direction: str = "desc",
        now: float | None = None,
    ) -> list[dict]:
        column = _OUTAGE_SORTS.get(sort, "start_ts")
        order = "ASC" if str(direction).lower() == "asc" else "DESC"
        sql = """
            SELECT * FROM outages
            WHERE start_ts <= ? AND (end_ts IS NULL OR end_ts >= ?)
        """
        params: list = [end, start]
        if kind in _KINDS:
            sql += " AND kind = ?"
            params.append(kind)
        if severity in _SEVERITIES:
            sql += " AND severity = ?"
            params.append(severity)
        sql += f" ORDER BY {column} {order}, id {order}"
        moment = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._outage_dict(row, moment) for row in rows]

    def _outage_dict(self, row: sqlite3.Row, now: float) -> dict:
        open_flag = bool(row["open"])
        end_ts = None if row["end_ts"] is None else float(row["end_ts"])
        if open_flag and end_ts is None:
            duration = max(0.0, now - float(row["start_ts"]))
        else:
            duration = None if row["duration_s"] is None else float(row["duration_s"])
        return {
            "id": row["id"],
            "start_ts": float(row["start_ts"]),
            "end_ts": end_ts,
            "duration_s": duration,
            "severity": row["severity"],
            "kind": row["kind"],
            "reason": row["reason"],
            "dish_reason": row["dish_reason"],
            "peak_loss_pct": _num(row["peak_loss_pct"]),
            "open": open_flag,
        }

    def _latency_values(self, start: float, end: float) -> list[float]:
        count = self._conn.execute(
            """
            SELECT COUNT(*) AS n FROM samples
            WHERE ts>=? AND ts<=? AND latency_ms IS NOT NULL
            """,
            (start, end),
        ).fetchone()["n"]
        stride = max(1, int(count) // 50_000)
        if stride == 1:
            rows = self._conn.execute(
                """
                SELECT latency_ms FROM samples
                WHERE ts>=? AND ts<=? AND latency_ms IS NOT NULL
                """,
                (start, end),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT latency_ms FROM samples
                WHERE ts>=? AND ts<=? AND latency_ms IS NOT NULL AND (id % ?) = 0
                """,
                (start, end, stride),
            ).fetchall()
        return [float(row["latency_ms"]) for row in rows]

    def summary(
        self,
        start: float,
        end: float,
        *,
        range_key: str = "all",
        now: float | None = None,
        live: bool = False,
    ) -> dict:
        moment = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts, COUNT(*) AS n,
                       AVG(loss_pct) AS loss_avg, AVG(jitter_ms) AS jitter_avg
                FROM samples WHERE ts>=? AND ts<=?
                """,
                (start, end),
            ).fetchone()
            outage_rows = self._outage_rows(start, min(end, moment))
            speed = self._conn.execute(
                """
                SELECT
                  AVG(download_mbps) AS download_avg,
                  MIN(download_mbps) AS download_min,
                  MAX(download_mbps) AS download_max,
                  AVG(upload_mbps) AS upload_avg,
                  MIN(upload_mbps) AS upload_min,
                  MAX(upload_mbps) AS upload_max,
                  COUNT(*) AS tests
                FROM speedtests
                WHERE ok=1 AND ts>=? AND ts<=?
                """,
                (start, end),
            ).fetchone()
            latencies = self._latency_values(start, end) if row["n"] else []

        sample_count = int(row["n"] or 0)
        if sample_count:
            first = float(row["first_ts"])
            last = float(row["last_ts"])
            end_effective = last
            if live and (moment - last) <= 60:
                end_effective = max(last, min(end, moment))
            window_start, window_end = first, end_effective
            monitored = max(0.0, end_effective - first)
        else:
            window_start, window_end = start, min(end, moment)
            monitored = 0.0

        intervals: list[tuple[float, float]] = []
        longest = 0.0
        counts = {"outage": 0, "micro": 0, "dish": 0}
        for item in outage_rows:
            clipped = _clip(
                float(item["start_ts"]),
                None if item["end_ts"] is None else float(item["end_ts"]),
                window_start,
                window_end,
            )
            if clipped is None:
                continue
            kind = item["kind"]
            if kind in counts:
                counts[kind] += 1
            duration = clipped[1] - clipped[0]
            longest = max(longest, duration)
            intervals.append(clipped)
        downtime = min(monitored, merge_duration(intervals)) if monitored else merge_duration(intervals)
        if monitored > 0:
            uptime = max(0.0, min(100.0, 100.0 * (1.0 - downtime / monitored)))
        else:
            uptime = None

        loss_avg = _num(row["loss_avg"])
        jitter_avg = _num(row["jitter_avg"])
        p50 = percentile(latencies, 50)
        p95 = percentile(latencies, 95)
        p99 = percentile(latencies, 99)
        ratings = readiness(
            p95_ms=p95,
            jitter_ms=jitter_avg,
            loss_pct=loss_avg,
            download_mbps=_num(speed["download_avg"]),
            upload_mbps=_num(speed["upload_avg"]),
            latency_samples=len(latencies),
            speed_tests=int(speed["tests"] or 0),
        )
        return {
            "range": range_key,
            "start": start,
            "end": end,
            "monitored_s": monitored,
            "sample_count": sample_count,
            "uptime_pct": uptime,
            "outage_count": counts["outage"],
            "micro_count": counts["micro"],
            "dish_outage_count": counts["dish"],
            "downtime_s": downtime,
            "longest_outage_s": longest if intervals else None,
            "latency": {
                "median": p50,
                "p95": p95,
                "p99": p99,
                "jitter_avg": jitter_avg,
                "loss_avg": loss_avg,
                "samples": len(latencies),
            },
            "speed": {
                "download_avg": _num(speed["download_avg"]),
                "download_min": _num(speed["download_min"]),
                "download_max": _num(speed["download_max"]),
                "upload_avg": _num(speed["upload_avg"]),
                "upload_min": _num(speed["upload_min"]),
                "upload_max": _num(speed["upload_max"]),
                "tests": int(speed["tests"] or 0),
            },
            "readiness": ratings,
        }

    def history(self, start: float, end: float, *, range_key: str, now: float | None = None) -> dict:
        moment = time.time() if now is None else now
        end = min(end, moment)
        with self._lock:
            if range_key == "all":
                first = self._conn.execute("SELECT MIN(ts) AS ts FROM samples").fetchone()["ts"]
                if first is not None:
                    start = float(first)
            span = max(0.0, end - start)
            bucket = chart_bucket(range_key, span)
            samples = self._bucket_samples(start, end, bucket)
            dish = self._dish_buckets(start, end, bucket)
            speed = self._speed_rows(start, end)
            outages = [self._outage_dict(row, moment) for row in self._outage_rows(start, end)]
        return {
            "range": range_key,
            "start": start,
            "end": end,
            "bucket_s": bucket,
            "latency": [
                {"t": item["t"], "latency_ms": item["latency_ms"], "jitter_ms": item["jitter_ms"]}
                for item in samples
            ],
            "loss": [
                {"t": item["t"], "loss_pct": item["loss_pct"], "offline": item["offline"]}
                for item in samples
            ],
            "speed": speed,
            "dish": dish,
            "outages": outages,
        }

    def export_payload(
        self,
        start: float,
        end: float,
        *,
        range_key: str,
        detail: str = "auto",
        now: float | None = None,
        live: bool = False,
    ) -> dict:
        moment = time.time() if now is None else now
        end = min(end, moment)
        span = max(0.0, end - start)
        if detail not in ("auto", "raw"):
            raise ValueError("detail must be auto or raw")
        if detail == "raw" and span > 48 * 3600:
            raise ValueError("Raw export is limited to 48 hours. Pick a shorter range.")
        with self._lock:
            if detail == "raw":
                samples = self._raw_samples(start, end)
                resolution = 0.0
                dish_bucket = 60.0
            else:
                resolution = export_bucket(range_key, span if range_key != "all" else max(span, 1))
                samples = self._bucket_samples(start, end, resolution)
                dish_bucket = resolution
            dish = self._dish_buckets(start, end, dish_bucket)
            speed = self._speed_rows(start, end)
            outages = [self._outage_dict(row, moment) for row in self._outage_rows(start, end)]
        summary = self.summary(start, end, range_key=range_key, now=moment, live=live)
        return {
            "range": range_key,
            "start": start,
            "end": end,
            "generated_at": moment,
            "sample_resolution_s": resolution,
            "summary": summary,
            "samples": samples,
            "speedtests": speed,
            "outages": outages,
            "dish": dish,
        }


def payload_to_csv(payload: dict) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "record_type",
            "timestamp",
            "latency_ms",
            "jitter_ms",
            "loss_pct",
            "state",
            "download_mbps",
            "upload_mbps",
            "idle_latency_ms",
            "loaded_latency_ms",
            "obstruction_pct",
            "pop_ping_ms",
            "outage_kind",
            "severity",
            "duration_s",
            "reason",
            "dish_reason",
        ]
    )
    for sample in payload["samples"]:
        writer.writerow(
            [
                "sample",
                sample.get("t"),
                sample.get("latency_ms"),
                sample.get("jitter_ms"),
                sample.get("loss_pct"),
                csv_safe(sample.get("state")),
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
            ]
        )
    for test in payload["speedtests"]:
        writer.writerow(
            [
                "speedtest",
                test.get("ts"),
                "",
                "",
                "",
                "",
                test.get("download_mbps"),
                test.get("upload_mbps"),
                test.get("idle_latency_ms"),
                test.get("loaded_latency_ms"),
                "",
                "",
                "",
                "",
                "",
                csv_safe(test.get("error") or test.get("source")),
                "",
            ]
        )
    for outage in payload["outages"]:
        writer.writerow(
            [
                "outage",
                outage.get("start_ts"),
                "",
                "",
                outage.get("peak_loss_pct"),
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                csv_safe(outage.get("kind")),
                csv_safe(outage.get("severity")),
                outage.get("duration_s"),
                csv_safe(outage.get("reason")),
                csv_safe(outage.get("dish_reason")),
            ]
        )
    for dish in payload["dish"]:
        writer.writerow(
            [
                "dish",
                dish.get("t"),
                dish.get("pop_ping_latency_ms"),
                "",
                "",
                csv_safe(dish.get("state")),
                dish.get("downlink_mbps"),
                dish.get("uplink_mbps"),
                "",
                "",
                dish.get("obstruction_pct"),
                dish.get("pop_ping_latency_ms"),
                "",
                "",
                "",
                "",
                "",
            ]
        )
    return buffer.getvalue()
