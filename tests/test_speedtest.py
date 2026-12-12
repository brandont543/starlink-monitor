import asyncio

import httpx
import pytest

from app.metrics import server_delay_ms
from app.monitor.speedtest import (
    CloudflareBackend,
    SpeedConfig,
    SpeedTester,
    fallback_url,
    measurement_url,
)


class FakeBackend:
    def __init__(self, *, fail_latency_once=False, fail_transfer=False):
        self.latency_calls = 0
        self.moves = []
        self.fail_latency_once = fail_latency_once
        self.fail_transfer = fail_transfer

    async def time_request(self):
        self.latency_calls += 1
        if self.fail_latency_once and self.latency_calls == 1:
            raise httpx.ConnectError("boom")
        return 35.0 + self.latency_calls, ["cfSpeedEdge;dur=5"]

    async def move_bytes(self, direction, nbytes, stream_index=0, on_chunk=None):
        self.moves.append((direction, nbytes, stream_index))
        if self.fail_transfer:
            raise httpx.ConnectError("nope")
        if on_chunk:
            on_chunk(nbytes)
        return type("Outcome", (), {})  # placeholder replaced below


def _config():
    return SpeedConfig(
        latency_samples=3,
        download_streams=2,
        upload_streams=2,
        download_probe_bytes=1_000,
        upload_probe_bytes=1_000,
        download_min_bytes=2_000,
        upload_min_bytes=2_000,
        download_max_bytes=8_000,
        upload_max_bytes=8_000,
        attempts=2,
        retry_delay_s=0,
        loaded_samples=2,
    )


def test_measurement_urls_use_cloudflare_hosts():
    assert measurement_url("down", 1000, 1) == "https://t1.speed.cloudflare.com/__down?bytes=1000"
    assert fallback_url("up", 50) == "https://speed.cloudflare.com/__up?bytes=50"
    assert server_delay_ms(["cfSpeedEdge;dur=5"]) == 5


def test_engine_retries_latency_and_reports_progress():
    from app.metrics import TransferOutcome

    class Backend(FakeBackend):
        async def move_bytes(self, direction, nbytes, stream_index=0, on_chunk=None):
            self.moves.append((direction, nbytes, stream_index))
            if on_chunk:
                on_chunk(nbytes // 2)
                on_chunk(nbytes // 2)
            return TransferOutcome(nbytes=nbytes, seconds=0.5)

    backend = Backend(fail_latency_once=True)
    phases = []

    def on_progress(progress):
        phases.append(progress.phase)

    result = asyncio.run(SpeedTester(backend, _config()).run(on_progress))
    assert result.ok is True
    assert result.download_mbps is not None
    assert result.upload_mbps is not None
    assert result.idle_latency_ms is not None
    assert backend.latency_calls > 3
    assert "latency" in phases and "download" in phases and "upload" in phases
    assert phases[-1] == "done"
    assert any(direction == "down" for direction, _n, _i in backend.moves)
    assert any(direction == "up" for direction, _n, _i in backend.moves)


def test_engine_records_a_partial_failure():
    from app.metrics import TransferOutcome

    class Backend(FakeBackend):
        async def move_bytes(self, direction, nbytes, stream_index=0, on_chunk=None):
            if direction == "down":
                raise httpx.ConnectError("down")
            return TransferOutcome(nbytes=nbytes, seconds=0.4)

    result = asyncio.run(SpeedTester(Backend(), _config()).run(lambda _progress: None))
    assert result.ok is True
    assert result.download_mbps is None
    assert result.upload_mbps is not None
    assert "Download:" in result.error


def test_engine_fails_when_both_directions_fail():
    class Backend(FakeBackend):
        async def move_bytes(self, direction, nbytes, stream_index=0, on_chunk=None):
            raise httpx.ConnectError("nope")

    result = asyncio.run(SpeedTester(Backend(), _config()).run(lambda _progress: None))
    assert result.ok is False
    assert "Download:" in result.error
    assert "Upload:" in result.error


def test_cloudflare_backend_against_mock_transport():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.url.params.get("bytes")))
        if request.url.path == "/__down":
            count = int(request.url.params.get("bytes") or "0")
            return httpx.Response(200, content=b"a" * count, headers={"server-timing": "cfSpeedEdge;dur=4, cfSpeedWorker;dur=1"})
        if request.url.path == "/__up":
            return httpx.Response(200, content=b"{}")
        return httpx.Response(404)

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            backend = CloudflareBackend(client)
            elapsed, headers = await backend.time_request()
            download = await backend.move_bytes("down", 1000, 0)
            upload = await backend.move_bytes("up", 500, 1)
            return elapsed, headers, download, upload

    elapsed, headers, download, upload = asyncio.run(run())
    assert elapsed >= 0
    assert server_delay_ms(headers) == pytest.approx(5)
    assert download.nbytes == 1000
    assert upload.nbytes == 500
    assert ("GET", "/__down", "0") in seen
    assert ("GET", "/__down", "1000") in seen
    assert ("POST", "/__up", "500") in seen
