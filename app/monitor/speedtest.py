"""Cloudflare speed test without an API key.

Download: GET https://speed.cloudflare.com/__down?bytes=N (and t0–t3 for
parallel connections). Upload: POST /__up. Latency: GET /__down?bytes=0,
with Cloudflare's server-side time removed via the Server-Timing header.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import asdict, dataclass

import httpx

from app.metrics import (
    TransferOutcome,
    mbps,
    median,
    parallel_mbps,
    plan_transfer_bytes,
    rfc3550_jitter,
    server_delay_ms,
)

log = logging.getLogger("starlink.speed")

LATENCY_URL = "https://speed.cloudflare.com/__down?bytes=0"
_PAYLOAD_CHUNK = os.urandom(256 * 1024)


def measurement_url(direction: str, nbytes: int, stream_index: int) -> str:
    host = f"https://t{stream_index % 4}.speed.cloudflare.com"
    path = "__down" if direction == "down" else "__up"
    return f"{host}/{path}?bytes={int(nbytes)}"


def fallback_url(direction: str, nbytes: int) -> str:
    path = "__down" if direction == "down" else "__up"
    return f"https://speed.cloudflare.com/{path}?bytes={int(nbytes)}"


def payload_bytes(nbytes: int) -> bytes:
    if nbytes <= 0:
        return b""
    repeats = (nbytes // len(_PAYLOAD_CHUNK)) + 1
    return (_PAYLOAD_CHUNK * repeats)[:nbytes]


@dataclass
class SpeedConfig:
    latency_samples: int = 6
    download_streams: int = 4
    upload_streams: int = 3
    download_target_s: float = 4.0
    upload_target_s: float = 4.0
    download_probe_bytes: int = 1_000_000
    upload_probe_bytes: int = 400_000
    download_min_bytes: int = 2_000_000
    upload_min_bytes: int = 500_000
    download_max_bytes: int = 25_000_000
    upload_max_bytes: int = 8_000_000
    attempts: int = 2
    retry_delay_s: float = 0.4
    loaded_samples: int = 4


@dataclass
class SpeedProgress:
    running: bool = False
    phase: str = "idle"
    progress: float = 0.0
    download_mbps: float | None = None
    upload_mbps: float | None = None
    idle_latency_ms: float | None = None
    loaded_latency_ms: float | None = None
    message: str = ""
    error: str | None = None
    source: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SpeedResult:
    download_mbps: float | None
    upload_mbps: float | None
    idle_latency_ms: float | None
    loaded_latency_ms: float | None
    latency_jitter_ms: float | None
    ok: bool
    error: str | None

    def to_row(self, source: str, ts: float | None = None) -> dict:
        return {
            "ts": time.time() if ts is None else ts,
            "download_mbps": self.download_mbps,
            "upload_mbps": self.upload_mbps,
            "idle_latency_ms": self.idle_latency_ms,
            "loaded_latency_ms": self.loaded_latency_ms,
            "jitter_ms": self.latency_jitter_ms,
            "source": source,
            "ok": int(self.ok),
            "error": self.error,
        }


class CloudflareBackend:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def aclose(self) -> None:
        await self._client.aclose()

    async def time_request(self) -> tuple[float, list[str]]:
        started = time.perf_counter()
        response = await self._client.get(LATENCY_URL, timeout=8.0)
        response.raise_for_status()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return elapsed_ms, list(response.headers.get_list("server-timing"))

    async def move_bytes(
        self,
        direction: str,
        nbytes: int,
        stream_index: int = 0,
        on_chunk=None,
    ) -> TransferOutcome:
        urls = [
            measurement_url(direction, nbytes, stream_index),
            fallback_url(direction, nbytes),
        ]
        last: Exception | None = None
        for url in urls:
            try:
                if direction == "down":
                    return await self._download(url, nbytes, on_chunk)
                return await self._upload(url, nbytes, on_chunk)
            except Exception as exc:
                last = exc
        assert last is not None
        raise last

    async def _download(self, url: str, max_bytes: int, on_chunk) -> TransferOutcome:
        started = time.perf_counter()
        total = 0
        timeout = httpx.Timeout(30.0, connect=8.0)
        async with self._client.stream("GET", url, timeout=timeout) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(65536):
                total += len(chunk)
                if on_chunk:
                    on_chunk(len(chunk))
                if total >= max_bytes:
                    break
        elapsed = time.perf_counter() - started
        if total <= 0 or elapsed <= 0:
            raise RuntimeError("empty download")
        return TransferOutcome(total, elapsed)

    async def _upload(self, url: str, nbytes: int, on_chunk) -> TransferOutcome:
        body = payload_bytes(nbytes)
        started = time.perf_counter()
        response = await self._client.post(
            url,
            content=body,
            headers={"Content-Type": "application/octet-stream"},
            timeout=httpx.Timeout(40.0, connect=8.0),
        )
        response.raise_for_status()
        elapsed = time.perf_counter() - started
        if elapsed <= 0:
            elapsed = 1e-6
        if on_chunk:
            on_chunk(len(body))
        return TransferOutcome(len(body), elapsed)


class SpeedTester:
    def __init__(self, backend=None, config: SpeedConfig | None = None) -> None:
        self.backend = backend
        self.config = config or SpeedConfig()
        self._owned: CloudflareBackend | None = None

    async def aclose(self) -> None:
        if self._owned is not None:
            await self._owned.aclose()
            self._owned = None

    async def _backend(self):
        if self.backend is not None:
            return self.backend
        if self._owned is None:
            client = httpx.AsyncClient(
                follow_redirects=True,
                headers={"User-Agent": "starlink-monitor/1.0"},
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=8),
            )
            self._owned = CloudflareBackend(client)
        return self._owned

    async def _retry(self, func):
        last: Exception | None = None
        for attempt in range(self.config.attempts):
            try:
                return await func()
            except Exception as exc:
                last = exc
                if attempt + 1 >= self.config.attempts:
                    break
                await asyncio.sleep(self.config.retry_delay_s * (2**attempt))
        assert last is not None
        raise last

    async def _one_latency(self, backend) -> float:
        elapsed_ms, headers = await self._retry(lambda: backend.time_request())
        return max(0.0, float(elapsed_ms) - server_delay_ms(list(headers)))

    async def _collect_latency(self, backend, count: int) -> list[float]:
        samples: list[float] = []
        for _ in range(count):
            samples.append(await self._one_latency(backend))
        return samples

    async def _move_many(self, backend, direction: str, nbytes: int, streams: int, on_chunk) -> list[TransferOutcome]:
        async def one(index: int) -> TransferOutcome:
            return await self._retry(lambda index=index: backend.move_bytes(direction, nbytes, index, on_chunk))

        results = await asyncio.gather(*(one(index) for index in range(streams)), return_exceptions=True)
        good = [item for item in results if isinstance(item, TransferOutcome)]
        if len(good) < max(1, streams // 2):
            errors = [item for item in results if isinstance(item, Exception)]
            if errors:
                raise errors[0]
            raise RuntimeError(f"{direction} failed")
        return good

    async def _measured_mbps(self, backend, direction: str, on_chunk) -> tuple[float, float]:
        cfg = self.config
        if direction == "down":
            probe_bytes = cfg.download_probe_bytes
            streams = cfg.download_streams
            target = cfg.download_target_s
            minimum = cfg.download_min_bytes
            maximum = cfg.download_max_bytes
        else:
            probe_bytes = cfg.upload_probe_bytes
            streams = cfg.upload_streams
            target = cfg.upload_target_s
            minimum = cfg.upload_min_bytes
            maximum = cfg.upload_max_bytes
        probe = await self._retry(lambda: backend.move_bytes(direction, probe_bytes, 0, None))
        probe_rate = mbps(probe.nbytes, probe.seconds)
        total = plan_transfer_bytes(probe_rate, target, min_bytes=minimum, max_bytes=maximum)
        per_stream = max(1, total // max(1, streams))
        outcomes = await self._move_many(backend, direction, per_stream, streams, on_chunk)
        return parallel_mbps(outcomes), probe_rate

    async def run(self, on_progress) -> SpeedResult:
        backend = await self._backend()
        cfg = self.config
        errors: list[str] = []
        download_mbps = None
        upload_mbps = None
        idle = None
        idle_jitter = None
        loaded = None

        def push(**kwargs) -> None:
            on_progress(SpeedProgress(**kwargs))

        try:
            push(phase="latency", progress=0.05, message="Measuring idle latency")
            rtts = await self._collect_latency(backend, cfg.latency_samples)
            kept = rtts[1:] if len(rtts) > 1 else rtts
            idle = median(kept)
            idle_jitter = rfc3550_jitter(kept)
            push(
                phase="latency",
                progress=0.16,
                message=f"Idle latency {idle:.0f} ms" if idle is not None else "Idle latency unavailable",
                idle_latency_ms=idle,
            )
        except Exception as exc:
            errors.append(f"Latency: {exc}")
            log.info("latency phase failed: %s", exc)

        loaded_rtts: list[float] = []

        async def loaded_task() -> None:
            for _ in range(cfg.loaded_samples):
                try:
                    loaded_rtts.append(await self._one_latency(backend))
                except Exception:
                    pass
                await asyncio.sleep(0.15)

        try:
            push(phase="download", progress=0.22, message="Probing download")
            seen = {"bytes": 0, "started": time.perf_counter()}

            def on_down(n: int) -> None:
                seen["bytes"] += n
                elapsed = time.perf_counter() - seen["started"]
                if elapsed >= 0.4 and seen["bytes"] > 0:
                    current = mbps(seen["bytes"], elapsed)
                    push(
                        phase="download",
                        progress=min(0.62, 0.28 + elapsed / 12),
                        message=f"Download {current:.0f} Mbps",
                        download_mbps=current,
                        idle_latency_ms=idle,
                    )

            latencies = asyncio.create_task(loaded_task())
            try:
                download_mbps, _probe = await self._measured_mbps(backend, "down", on_down)
            finally:
                if not latencies.done():
                    latencies.cancel()
                try:
                    await latencies
                except (asyncio.CancelledError, Exception):
                    pass
            loaded = median(loaded_rtts) if loaded_rtts else None
            push(
                phase="download",
                progress=0.68,
                message=f"Download {download_mbps:.1f} Mbps",
                download_mbps=download_mbps,
                idle_latency_ms=idle,
                loaded_latency_ms=loaded,
            )
        except Exception as exc:
            errors.append(f"Download: {exc}")
            log.info("download phase failed: %s", exc)

        try:
            push(
                phase="upload",
                progress=0.74,
                message="Probing upload",
                download_mbps=download_mbps,
                idle_latency_ms=idle,
                loaded_latency_ms=loaded,
            )
            seen_up = {"bytes": 0, "started": time.perf_counter()}

            def on_up(n: int) -> None:
                seen_up["bytes"] += n
                elapsed = time.perf_counter() - seen_up["started"]
                if elapsed >= 0.3 and seen_up["bytes"] > 0:
                    current = mbps(seen_up["bytes"], elapsed)
                    push(
                        phase="upload",
                        progress=min(0.94, 0.76 + elapsed / 12),
                        message=f"Upload {current:.0f} Mbps",
                        download_mbps=download_mbps,
                        upload_mbps=current,
                        idle_latency_ms=idle,
                        loaded_latency_ms=loaded,
                    )

            upload_mbps, _probe = await self._measured_mbps(backend, "up", on_up)
            push(
                phase="upload",
                progress=0.97,
                message=f"Upload {upload_mbps:.1f} Mbps",
                download_mbps=download_mbps,
                upload_mbps=upload_mbps,
                idle_latency_ms=idle,
                loaded_latency_ms=loaded,
            )
        except Exception as exc:
            errors.append(f"Upload: {exc}")
            log.info("upload phase failed: %s", exc)

        error = "; ".join(errors) if errors else None
        ok = download_mbps is not None or upload_mbps is not None
        push(
            phase="done" if ok else "error",
            progress=1.0,
            message="Speed test complete" if ok and not error else (error or "Speed test failed"),
            download_mbps=download_mbps,
            upload_mbps=upload_mbps,
            idle_latency_ms=idle,
            loaded_latency_ms=loaded,
            error=error,
        )
        return SpeedResult(
            download_mbps=download_mbps,
            upload_mbps=upload_mbps,
            idle_latency_ms=idle,
            loaded_latency_ms=loaded,
            latency_jitter_ms=idle_jitter,
            ok=ok,
            error=error,
        )
