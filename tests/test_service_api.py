import asyncio
import time

import pytest

from app.monitor.dish import DishOutageEvent, DishSnapshot
from app.monitor.service import MonitorService
from app.monitor.speedtest import SpeedProgress, SpeedResult
from tests.helpers import make_sample


class FakeSpeed:
    async def run(self, on_progress):
        on_progress(SpeedProgress(phase="download", progress=0.5, message="Download 10 Mbps", download_mbps=10))
        return SpeedResult(10, 2, 30, 45, 3, True, None)

    async def aclose(self):
        return None


class FakeDish:
    def __init__(self):
        self.calls = 0

    async def poll(self, address, timeout=2.5, include_history=False):
        self.calls += 1
        history = []
        if include_history:
            history = [DishOutageEvent(1_700_000_000.0, 4.0, "OBSTRUCTED")]
        return DishSnapshot(
            reachable=True,
            address=address,
            checked_at=1_700_000_010.0,
            state="CONNECTED",
            obstruction_fraction=0.01,
            pop_ping_latency_ms=28,
            hardware_version="rev_mini",
            software_version="2026.12.1",
            history_outages=history,
        )

    async def aclose(self):
        return None


def test_samples_log_a_micro_but_not_a_single_target_blip(service):
    service.handle_sample(make_sample(1, success=2))
    service.handle_sample(make_sample(2, success=3))
    assert service.db.list_outages(0, 10) == []
    for ts, kwargs in (
        (10, {}),
        (12.5, {"state": "offline", "success": 0}),
        (15, {}),
        (17.5, {}),
    ):
        service.handle_sample(make_sample(ts, **kwargs))
    rows = service.db.list_outages(0, 20)
    assert len(rows) == 1
    assert rows[0]["kind"] == "micro"
    assert rows[0]["open"] is False
    status = service.status_dict()
    assert status["state"] == "online"
    assert status["recording_since"] == pytest.approx(1)


def test_speed_and_dish_results_are_stored(db):
    dish = FakeDish()
    monitor = MonitorService(db, speed=FakeSpeed(), dish=dish)
    assert asyncio.run(monitor.execute_speedtest("manual")) is True
    latest = db.latest_speedtest()
    assert latest["download_mbps"] == 10
    assert latest["upload_mbps"] == 2
    asyncio.run(monitor.execute_dish_poll(include_history=True))
    asyncio.run(monitor.execute_dish_poll(include_history=True))
    assert dish.calls == 2
    rows = db.list_outages(1_600_000_000, 1_800_000_000, kind="dish")
    assert len(rows) == 1
    assert rows[0]["dish_reason"] == "OBSTRUCTED"
    status = monitor.status_dict()
    assert status["dish"]["reachable"] is True
    assert status["dish"]["hardware_version"] == "rev_mini"
    assert status["speed"]["download_mbps"] == 10


def test_run_now_queues_a_second_request(service):
    first = service.request_speedtest()
    second = service.request_speedtest()
    assert first["started"] is True
    assert second["queued"] is True
    paused = service.set_speed_paused(True)
    assert paused["speedtest_paused"] is True


def test_api_dashboard_settings_and_export(client, service):
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["ok"] is True
    page = client.get("/")
    assert page.status_code == 200
    assert "chart-latency" in page.text
    assert "7D" in page.text
    assert "Run speed test" in page.text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200

    now = time.time()
    service.handle_sample(make_sample(now - 30, latency=24))
    service.db.insert_speedtest({
        "ts": now - 20,
        "download_mbps": 90,
        "upload_mbps": 12,
        "ok": True,
        "source": "manual",
    })
    service.db._conn.execute(
        """
        INSERT INTO outages (start_ts, end_ts, duration_s, severity, kind, reason, open)
        VALUES (?, ?, 5, 'micro', 'micro', ?, 0)
        """,
        (now - 15, now - 10, "=cmd"),
    )
    summary = client.get("/api/summary?range=1h")
    assert summary.status_code == 200
    body = summary.json()
    assert body["sample_count"] == 1
    assert body["readiness"]["browsing"]["rating"] in {"good", "fair", "poor", "pending"}
    history = client.get("/api/history?range=1h")
    assert history.status_code == 200
    assert history.json()["latency"]
    bad = client.get("/api/history?range=2h")
    assert bad.status_code == 400

    saved = client.put("/api/settings", json={"ping_interval_s": 4, "ping_targets": ["1.1.1.1", "8.8.8.8"]})
    assert saved.status_code == 200
    assert saved.json()["ping_interval_s"] == 4
    assert client.get("/api/settings").json()["ping_targets"] == ["1.1.1.1", "8.8.8.8"]
    rejected = client.put("/api/settings", json={"ping_targets": ["-n"]})
    assert rejected.status_code == 400

    started = client.post("/api/speedtest/start")
    assert started.status_code == 200
    assert started.json()["ok"] is True
    assert client.post("/api/speedtest/pause").json()["speedtest_paused"] is True
    assert client.post("/api/speedtest/resume").json()["speedtest_paused"] is False

    exported = client.get("/api/export.csv?range=1h&save=1")
    assert exported.status_code == 200
    assert "text/csv" in exported.headers["content-type"]
    assert exported.headers["content-disposition"].startswith("attachment;")
    text = exported.content.decode("utf-8-sig")
    assert "record_type" in text
    assert "'=cmd" in text
    assert exported.headers["x-saved-path"]
    document = client.get("/api/export.json?range=1h")
    assert document.status_code == 200
    assert document.json()["outages"]
