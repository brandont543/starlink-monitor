"""Multi-target reachability probes.

ICMP is preferred because it measures loss directly. If the ping program is
missing, or ICMP is filtered while TCP/443 still connects, probes switch to
TCP and stay there. DNS (public resolvers, then the system resolver) and an
HTTP check run beside the pings so one dead host cannot look like an outage.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import socket
import struct
import time

import httpx

from app.config import valid_host
from app.metrics import (
    JitterTracker,
    ProbeSample,
    RollingLoss,
    TargetResult,
    assemble_sample,
    median,
    select_probe_method,
)

log = logging.getLogger("starlink.probe")

_TIME_MS = re.compile(r"time[=<]\s*(\d+(?:\.\d+)?)\s*ms", re.IGNORECASE)
_PING_MISSING = False


def parse_ping_output(output: str) -> tuple[bool, float | None]:
    """Return (ok, latency_ms) for a single-echo ping transcript."""
    text = output or ""
    match = _TIME_MS.search(text)
    if match:
        return True, float(match.group(1))
    lowered = text.lower()
    if any(token in lowered for token in ("timed out", "unreachable", "could not find host", "100% packet loss", "100% loss")):
        return False, None
    return False, None


def ping_command(host: str, timeout_ms: int) -> list[str]:
    if not valid_host(host):
        raise ValueError(f"refusing to ping invalid host: {host}")
    timeout_ms = max(200, int(timeout_ms))
    if os.name == "nt":
        return ["ping", "-n", "1", "-w", str(timeout_ms), host]
    wait_s = max(1, int(round(timeout_ms / 1000)))
    return ["ping", "-n", "-c", "1", "-W", str(wait_s), host]


def build_dns_query(name: str, query_id: int) -> bytes:
    cleaned = name.strip().strip(".")
    header = struct.pack(">HHHHHH", query_id & 0xFFFF, 0x0100, 1, 0, 0, 0)
    question = b""
    for label in cleaned.split("."):
        raw = label.encode("ascii")
        if not raw or len(raw) > 63:
            raise ValueError("bad dns name")
        question += bytes([len(raw)]) + raw
    question += b"\x00"
    return header + question + struct.pack(">HH", 1, 1)


def dns_response_ok(packet: bytes) -> bool:
    if len(packet) < 12:
        return False
    flags = struct.unpack(">H", packet[2:4])[0]
    rcode = flags & 0x000F
    ancount = struct.unpack(">H", packet[6:8])[0]
    return rcode == 0 and ancount > 0


def _udp_dns(server: str, host: str, timeout: float) -> tuple[bool, float | None]:
    query = build_dns_query(host, random.randint(0, 65535))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        started = time.perf_counter()
        sock.sendto(query, (server, 53))
        data, _ = sock.recvfrom(2048)
        elapsed = (time.perf_counter() - started) * 1000.0
        return dns_response_ok(data), elapsed
    except Exception:
        return False, None
    finally:
        sock.close()


async def icmp_one(host: str, timeout_ms: int) -> TargetResult:
    global _PING_MISSING
    if _PING_MISSING:
        raise FileNotFoundError("ping")
    command = ping_command(host, timeout_ms)
    kwargs: dict = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    try:
        proc = await asyncio.create_subprocess_exec(*command, **kwargs)
    except FileNotFoundError:
        _PING_MISSING = True
        raise
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=(timeout_ms / 1000) + 1.0)
    except TimeoutError:
        proc.kill()
        return TargetResult(host, False, None, "icmp", "timeout")
    text = (out or b"")[:16384].decode("utf-8", "replace")
    ok, latency = parse_ping_output(text)
    return TargetResult(host, ok, latency, "icmp", None if ok else "failed")


async def icmp_many(hosts: list[str], timeout_ms: int) -> list[TargetResult] | None:
    if not hosts:
        return []
    try:
        return list(await asyncio.gather(*(icmp_one(host, timeout_ms) for host in hosts)))
    except FileNotFoundError:
        return None


async def tcp_one(host: str, timeout_s: float, port: int = 443) -> TargetResult:
    if not valid_host(host):
        return TargetResult(host, False, None, "tcp", "invalid host")
    started = time.perf_counter()
    writer = None
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
        latency = (time.perf_counter() - started) * 1000.0
        return TargetResult(host, True, latency, "tcp", None)
    except Exception as exc:
        return TargetResult(host, False, None, "tcp", exc.__class__.__name__)
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def tcp_many(hosts: list[str], timeout_s: float) -> list[TargetResult]:
    if not hosts:
        return []
    return list(await asyncio.gather(*(tcp_one(host, timeout_s) for host in hosts)))


async def system_dns(host: str, timeout: float) -> tuple[bool, float | None]:
    loop = asyncio.get_running_loop()
    started = time.perf_counter()
    try:
        await asyncio.wait_for(loop.getaddrinfo(host, None), timeout)
        return True, (time.perf_counter() - started) * 1000.0
    except Exception:
        return False, None


async def check_dns(host: str, timeout: float) -> tuple[bool, float | None]:
    for server in ("1.1.1.1", "8.8.8.8"):
        ok, elapsed = await asyncio.to_thread(_udp_dns, server, host, timeout)
        if ok:
            return True, elapsed
    return await system_dns(host, timeout)


async def check_http(url: str, timeout: float, client: httpx.AsyncClient) -> tuple[bool, float | None]:
    started = time.perf_counter()
    try:
        response = await client.get(url, timeout=timeout)
        ok = response.status_code < 500
        return ok, (time.perf_counter() - started) * 1000.0
    except Exception:
        return False, None


class Prober:
    def __init__(self) -> None:
        self.method = "auto"
        self.jitter = JitterTracker()
        self.loss = RollingLoss(window=20)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(3.0, connect=2.0),
            follow_redirects=True,
            headers={"User-Agent": "starlink-monitor/1.0"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def probe(self, settings: dict) -> ProbeSample:
        hosts = list(settings["ping_targets"])
        interval = float(settings["ping_interval_s"])
        timeout_ms = max(400, min(1500, int(interval * 1000) - 200))
        timeout_s = timeout_ms / 1000.0
        dns_task = asyncio.create_task(check_dns(settings["dns_check_host"], timeout_s))
        http_task = asyncio.create_task(check_http(settings["http_check_url"], timeout_s, self._client))

        icmp_results = None
        tcp_results = None
        run_tcp = self.method in ("auto", "tcp")
        if self.method in ("auto", "icmp"):
            icmp_results = await icmp_many(hosts, timeout_ms)
            if icmp_results is None:
                self.method = "tcp"
                run_tcp = True
        if run_tcp:
            tcp_results = await tcp_many(hosts, timeout_s)

        if icmp_results is None and tcp_results is None:
            tcp_results = await tcp_many(hosts, timeout_s)

        self.method = select_probe_method(icmp_results, tcp_results, self.method)
        if self.method == "icmp" and icmp_results is not None:
            targets = icmp_results
            method = "icmp"
        else:
            targets = tcp_results or []
            method = "tcp"
            if self.method != "tcp":
                # Still deciding (both down). Prefer whichever list we have.
                if icmp_results is not None:
                    targets = icmp_results
                    method = "icmp"
                self.method = "auto" if icmp_results is not None else "tcp"

        dns_ok, dns_ms = await dns_task
        http_ok, http_ms = await http_task

        success = sum(1 for item in targets if item.ok)
        latencies = [item.latency_ms for item in targets if item.ok and item.latency_ms is not None]
        ping_latency = median([value for value in latencies if value is not None])
        jitter = self.jitter.update(ping_latency)
        rolling = self.loss.add(len(targets), len(targets) - success)
        return assemble_sample(
            ts=time.time(),
            results=targets,
            dns_ok=dns_ok,
            http_ok=http_ok,
            jitter_ms=jitter,
            rolling_loss=rolling,
            method=method,
            http_ms=http_ms,
            dns_ms=dns_ms,
        )
