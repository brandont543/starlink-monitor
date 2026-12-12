"""Ties probes, speed tests, dish polls, storage, and keep-awake together."""

from __future__ import annotations

import asyncio
import copy
import logging
import sys
import threading
import time

from app import __version__
from app.config import DEFAULTS, apply_settings, validate_settings
from app.keepawake import set_keep_awake
from app.metrics import ProbeSample
from app.monitor.dish import DISH_TIP, DishClient
from app.monitor.outage import OutageDetector
from app.monitor.probe import Prober
from app.monitor.speedtest import SpeedProgress, SpeedTester
from app.storage.db import Database

log = logging.getLogger("starlink.service")

INITIAL_SPEED_DELAY_S = 30.0


class SettingsStore:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._lock = threading.Lock()
        stored = db.load_settings() or {}
        try:
            self._data = validate_settings({**DEFAULTS, **stored})
        except ValueError:
            log.exception("stored settings were invalid; using defaults")
            self._data = validate_settings(dict(DEFAULTS))
            db.save_settings(self._data)

    def snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)

    def update(self, patch: dict) -> dict:
        with self._lock:
            self._data = apply_settings(self._data, patch)
            saved = copy.deepcopy(self._data)
        self._db.save_settings(saved)
        return saved


class LiveState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sample: ProbeSample | None = None
        self.dish = None
        self.progress = SpeedProgress()
        self.last_speed: dict | None = None
        self.probe_method = "auto"
        self.session_started = time.time()
        self.active_incident: dict | None = None
        self.monitor_running = False

    def progress_running(self) -> bool:
        with self.lock:
            return bool(self.progress.running)


class MonitorService:
    def __init__(self, db: Database, prober=None, speed=None, dish=None) -> None:
        self.db = db
        self.settings = SettingsStore(db)
        self.prober = prober if prober is not None else Prober()
        self.speed = speed if speed is not None else SpeedTester()
        self.dish = dish if dish is not None else DishClient()
        self.detector = OutageDetector()
        self.live = LiveState()
        self.live.last_speed = db.latest_speedtest()
        self._running = False
        self._open_id: int | None = None
        self._wake = threading.Event()
        self._manual_lock = threading.Lock()
        self._manual_count = 0
        self._next_speed_at: float | None = None
        self._speed_lock: asyncio.Lock | None = None

    def update_settings(self, patch: dict) -> dict:
        updated = self.settings.update(patch)
        if "keep_awake" in patch:
            self.apply_keep_awake()
        return updated

    def apply_keep_awake(self) -> bool:
        return set_keep_awake(bool(self.settings.snapshot()["keep_awake"]))

    def request_speedtest(self) -> dict:
        with self._manual_lock:
            running = self.live.progress_running()
        if self._manual_count >= 1:
            queued = True
        else:
            self._manual_count = 1
            queued = running
        if not queued:
            self._set_progress(
                SpeedProgress(
                    running=True,
                    phase="starting",
                    progress=0.02,
                    message="Starting speed test",
                    source="manual",
                )
            )
        self._wake.set()
        return {"ok": True, "started": not queued, "queued": queued}

    def set_speed_paused(self, paused: bool) -> dict:
        updated = self.settings.update({"speedtest_paused": bool(paused)})
        self._wake.set()
        return updated

    def handle_sample(self, sample: ProbeSample) -> None:
        self.db.insert_sample(sample.to_row())
        if self.db.get_meta("recording_since") is None:
            self.db.set_meta("recording_since", f"{float(sample.ts):.3f}")
        step = self.detector.update(sample)
        if step.opened and step.current:
            self._open_id = self.db.open_outage(step.current)
            log.info("incident started (%s)", step.current["kind"])
        elif step.closed and self._open_id:
            self.db.close_outage(self._open_id, step.closed)
            log.info(
                "incident closed %s %s %.1fs",
                step.closed["kind"],
                step.closed["severity"],
                step.closed["duration_s"],
            )
            self._open_id = None
        elif step.changed and self._open_id and step.current:
            self.db.update_open_outage(self._open_id, step.current)
        with self.live.lock:
            self.live.sample = sample
            self.live.probe_method = getattr(self.prober, "method", self.live.probe_method)
            self.live.active_incident = step.current if self._open_id else None

    def _set_progress(self, progress: SpeedProgress) -> None:
        with self.live.lock:
            self.live.progress = progress

    def _on_speed_progress(self, progress: SpeedProgress, source: str) -> None:
        progress.running = True
        progress.source = source
        self._set_progress(progress)

    def _speedlock(self) -> asyncio.Lock:
        if self._speed_lock is None:
            self._speed_lock = asyncio.Lock()
        return self._speed_lock

    async def execute_speedtest(self, source: str) -> bool:
        lock = self._speedlock()
        if lock.locked():
            return False
        async with lock:
            self._set_progress(
                SpeedProgress(
                    running=True,
                    phase="starting",
                    progress=0.01,
                    message="Starting speed test",
                    source=source,
                )
            )
            try:
                result = await self.speed.run(lambda progress: self._on_speed_progress(progress, source))
                row = result.to_row(source)
                self.db.insert_speedtest(row)
                if result.ok:
                    with self.live.lock:
                        self.live.last_speed = {
                            "ts": row["ts"],
                            "download_mbps": result.download_mbps,
                            "upload_mbps": result.upload_mbps,
                            "idle_latency_ms": result.idle_latency_ms,
                            "loaded_latency_ms": result.loaded_latency_ms,
                            "ok": True,
                        }
                message = "Speed test complete" if result.ok and not result.error else (result.error or "Speed test failed")
                self._set_progress(
                    SpeedProgress(
                        running=False,
                        phase="done" if result.ok else "error",
                        progress=1.0,
                        message=message,
                        download_mbps=result.download_mbps,
                        upload_mbps=result.upload_mbps,
                        idle_latency_ms=result.idle_latency_ms,
                        loaded_latency_ms=result.loaded_latency_ms,
                        error=result.error,
                        source=source,
                    )
                )
                return result.ok
            except Exception as exc:
                log.exception("speed test failed")
                self.db.insert_speedtest({"ok": False, "error": str(exc), "source": source, "ts": time.time()})
                self._set_progress(
                    SpeedProgress(
                        running=False,
                        phase="error",
                        progress=1.0,
                        message=str(exc),
                        error=str(exc),
                        source=source,
                    )
                )
                return False

    async def execute_dish_poll(self, include_history: bool = False) -> None:
        settings = self.settings.snapshot()
        snapshot = await self.dish.poll(
            settings["dish_grpc_addr"],
            timeout=2.5,
            include_history=include_history,
        )
        with self.live.lock:
            previous = None if self.live.dish is None else self.live.dish.reachable
            self.live.dish = snapshot
        if previous is None or previous != snapshot.reachable:
            log.info("dish reachable=%s %s", snapshot.reachable, snapshot.error or snapshot.state)
        if snapshot.reachable:
            self.db.insert_dish_sample(snapshot.to_row())
            for event in snapshot.history_outages:
                self.db.insert_dish_outage(event.start_ts, event.duration_s, event.cause)

    def status_dict(self) -> dict:
        settings = self.settings.snapshot()
        with self.live.lock:
            sample = self.live.sample
            dish = self.live.dish
            progress = self.live.progress
            last_speed = dict(self.live.last_speed) if self.live.last_speed else None
            method = self.live.probe_method
            session = self.live.session_started
            incident = dict(self.live.active_incident) if self.live.active_incident else None
            running = self.live.monitor_running
        recording = self.db.get_meta("recording_since")
        next_in = None
        if self._next_speed_at is not None and not settings["speedtest_paused"]:
            next_in = max(0.0, self._next_speed_at - time.monotonic())
        if dish is None:
            dish_public = {
                "reachable": None,
                "address": settings["dish_grpc_addr"],
                "tip": DISH_TIP,
                "state": None,
                "status": "checking",
                "alerts": [],
            }
        else:
            dish_public = dish.to_public()
        progress_dict = progress.to_dict()
        progress_dict["paused"] = bool(settings["speedtest_paused"])
        progress_dict["next_in_s"] = next_in
        targets = []
        if sample is not None:
            targets = [
                {
                    "target": item.target,
                    "ok": item.ok,
                    "latency_ms": item.latency_ms,
                    "method": item.method,
                }
                for item in sample.targets
            ]
        return {
            "state": None if sample is None else sample.state,
            "latency_ms": None if sample is None else sample.latency_ms,
            "jitter_ms": None if sample is None else sample.jitter_ms,
            "loss_pct": None if sample is None else sample.loss_pct,
            "instant_loss_pct": None if sample is None else sample.instant_loss_pct,
            "dns_ok": None if sample is None else sample.dns_ok,
            "http_ok": None if sample is None else sample.http_ok,
            "targets": targets,
            "probe_method": method,
            "speed": last_speed,
            "speedtest": progress_dict,
            "dish": dish_public,
            "active_incident": incident,
            "session_started_at": session,
            "recording_since": float(recording) if recording else None,
            "server_time": time.time(),
            "keep_awake": bool(settings["keep_awake"]),
            "keep_awake_supported": sys.platform == "win32",
            "monitor_running": running,
            "version": __version__,
            "ping_interval_s": settings["ping_interval_s"],
            "speedtest_interval_s": settings["speedtest_interval_s"],
        }

    async def _probe_loop(self) -> None:
        while self._running:
            started = time.monotonic()
            settings = self.settings.snapshot()
            try:
                sample = await self.prober.probe(settings)
                self.handle_sample(sample)
            except Exception:
                log.exception("probe failed")
            delay = max(0.05, float(settings["ping_interval_s"]) - (time.monotonic() - started))
            await asyncio.sleep(delay)

    async def _speed_loop(self) -> None:
        self._next_speed_at = time.monotonic() + INITIAL_SPEED_DELAY_S
        while self._running:
            settings = self.settings.snapshot()
            if settings["speedtest_paused"]:
                timeout = 1.0
            else:
                timeout = max(0.2, self._next_speed_at - time.monotonic())
            await asyncio.to_thread(self._wake.wait, timeout)
            if not self._running:
                break
            with self._manual_lock:
                manual = self._manual_count > 0
                if manual:
                    self._manual_count -= 1
                if self._manual_count <= 0:
                    self._manual_count = 0
                    self._wake.clear()
                else:
                    self._wake.set()
            settings = self.settings.snapshot()
            due = time.monotonic() >= (self._next_speed_at or 0)
            if manual or (due and not settings["speedtest_paused"]):
                await self.execute_speedtest("manual" if manual else "scheduled")
                self._next_speed_at = time.monotonic() + float(settings["speedtest_interval_s"])

    async def _dish_loop(self) -> None:
        last_history = 0.0
        while self._running:
            started = time.monotonic()
            include = (started - last_history) >= 30
            try:
                await self.execute_dish_poll(include_history=include)
                if include:
                    last_history = time.monotonic()
            except Exception:
                log.exception("dish loop")
            interval = float(self.settings.snapshot()["dish_poll_interval_s"])
            delay = max(0.2, interval - (time.monotonic() - started))
            await asyncio.sleep(delay)

    async def _awake_loop(self) -> None:
        while self._running:
            try:
                self.apply_keep_awake()
            except Exception:
                log.exception("keep awake")
            await asyncio.sleep(60)

    async def _close_clients(self) -> None:
        for obj in (self.prober, self.speed, self.dish):
            closer = getattr(obj, "aclose", None)
            if closer is None:
                continue
            try:
                await closer()
            except Exception:
                log.debug("client close failed", exc_info=True)

    async def run(self) -> None:
        self._running = True
        with self.live.lock:
            self.live.monitor_running = True
        self.db.close_open_outages(time.time())
        self.apply_keep_awake()
        tasks = [
            asyncio.create_task(self._probe_loop(), name="probe"),
            asyncio.create_task(self._speed_loop(), name="speed"),
            asyncio.create_task(self._dish_loop(), name="dish"),
            asyncio.create_task(self._awake_loop(), name="awake"),
        ]
        try:
            while self._running:
                await asyncio.sleep(0.2)
        finally:
            self._running = False
            self._wake.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            set_keep_awake(False)
            await self._close_clients()
            with self.live.lock:
                self.live.monitor_running = False

    def stop(self) -> None:
        self._running = False
        self._wake.set()
