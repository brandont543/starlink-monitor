import time

import pytest

from app.storage.db import Database, payload_to_csv
from tests.helpers import make_sample


def test_database_is_wal_and_indexed(db):
    assert db.journal_mode().lower() == "wal"
    names = db.index_names()
    for required in ("idx_samples_ts", "idx_samples_ts_latency", "idx_speed_ts", "idx_outages_start", "idx_dish_ts"):
        assert required in names


def test_summary_uptime_and_percentiles(db):
    now = time.time()
    start = now - 100
    rows = []
    for index in range(11):
        sample = make_sample(start + index * 10, latency=float(index + 1))
        row = sample.to_row()
        row["loss_pct"] = 0
        row["jitter_ms"] = 2
        rows.append(row)
    db.insert_samples(rows)
    db.insert_speedtest({
        "ts": now - 50,
        "download_mbps": 100,
        "upload_mbps": 10,
        "idle_latency_ms": 30,
        "loaded_latency_ms": 40,
        "ok": True,
        "source": "scheduled",
    })
    db.insert_speedtest({
        "ts": now - 20,
        "download_mbps": 200,
        "upload_mbps": 20,
        "ok": True,
        "source": "manual",
    })
    db._conn.execute(
        """
        INSERT INTO outages (start_ts, end_ts, duration_s, severity, kind, reason, open)
        VALUES (?, ?, 10, 'minor', 'outage', 'All connectivity checks failed', 0)
        """,
        (now - 60, now - 50),
    )
    summary = db.summary(now - 3600, now, range_key="1h", now=now, live=False)
    assert summary["monitored_s"] == pytest.approx(100)
    assert summary["downtime_s"] == pytest.approx(10)
    assert summary["uptime_pct"] == pytest.approx(90)
    assert summary["outage_count"] == 1
    assert summary["longest_outage_s"] == pytest.approx(10)
    assert summary["latency"]["median"] == pytest.approx(6)
    assert summary["speed"]["download_avg"] == pytest.approx(150)
    assert summary["speed"]["download_min"] == pytest.approx(100)
    assert summary["speed"]["download_max"] == pytest.approx(200)
    assert summary["speed"]["upload_avg"] == pytest.approx(15)
    assert summary["readiness"]["streaming"]["rating"] == "good"


def test_overlapping_downtime_is_not_double_counted(db):
    now = 1_700_000_000
    db.insert_sample(make_sample(now - 100, latency=30).to_row())
    db.insert_sample(make_sample(now, latency=30).to_row())
    db._conn.execute(
        """
        INSERT INTO outages (start_ts, end_ts, duration_s, severity, kind, reason, dish_reason, open)
        VALUES (?, ?, 30, 'minor', 'outage', 'probe', NULL, 0)
        """,
        (now - 80, now - 50),
    )
    db.insert_dish_outage(now - 70, 30, "OBSTRUCTED")
    summary = db.summary(now - 100, now, now=now, live=False)
    # 30s probe plus a dish outage shifted by 10s => 40s union, not 60s.
    assert summary["downtime_s"] == pytest.approx(40)
    assert summary["dish_outage_count"] == 1
    assert db.insert_dish_outage(now - 70, 30, "OBSTRUCTED") is False


def test_week_of_samples_aggregates_quickly(db):
    now = time.time()
    start = now - 7 * 86400
    step = 10
    count = int(7 * 86400 / step)
    rows = []
    for index in range(count):
        ts = start + index * step
        rows.append({
            "ts": ts,
            "latency_ms": 25 + (index % 50),
            "jitter_ms": 3,
            "loss_pct": 0 if index % 200 else 20,
            "instant_loss_pct": 0,
            "state": "online",
            "dns_ok": 1,
            "http_ok": 1,
            "success_count": 3,
            "attempt_count": 3,
            "method": "icmp",
            "targets": [],
        })
    db.insert_samples(rows)
    started = time.perf_counter()
    history = db.history(start, now, range_key="7d", now=now)
    summary = db.summary(start, now, range_key="7d", now=now, live=False)
    elapsed = time.perf_counter() - started
    assert elapsed < 2.5
    assert len(history["latency"]) > 1000
    assert summary["sample_count"] == count
    assert summary["uptime_pct"] == pytest.approx(100)
    assert summary["latency"]["p95"] is not None


def test_history_buckets_and_export_roundtrip(db):
    now = time.time()
    db.insert_sample(make_sample(now - 30, latency=15).to_row())
    db.insert_sample(make_sample(now - 10, latency=45).to_row())
    db.insert_dish_sample({
        "ts": now - 20,
        "state": "CONNECTED",
        "obstruction_fraction": 0.02,
        "currently_obstructed": 0,
        "pop_ping_latency_ms": 33,
        "downlink_bps": 50_000_000,
        "uplink_bps": 5_000_000,
        "alerts": ["Thermal throttle"],
    })
    history = db.history(now - 3600, now, range_key="1h", now=now)
    assert len(history["latency"]) >= 1
    assert history["dish"][0]["obstruction_pct"] == pytest.approx(2)
    payload = db.export_payload(now - 3600, now, range_key="1h", detail="raw", now=now)
    assert len(payload["samples"]) == 2
    csv_text = payload_to_csv(payload)
    assert "sample" in csv_text and "dish" in csv_text
    with pytest.raises(ValueError):
        db.export_payload(0, now, range_key="all", detail="raw", now=now)


def test_open_outage_housekeeping(db):
    now = time.time()
    db.insert_sample(make_sample(now - 50).to_row())
    outage_id = db.open_outage({
        "start_ts": now - 40,
        "duration_s": 1,
        "severity": "micro",
        "kind": "micro",
        "reason": "Brief drop",
        "peak_loss_pct": 100,
    })
    assert db.close_open_outages(now) == 1
    rows = db.list_outages(now - 100, now, now=now)
    assert rows[0]["id"] == outage_id
    assert rows[0]["open"] is False
    assert "monitor restarted" in rows[0]["reason"]
