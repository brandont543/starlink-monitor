import asyncio

import app.monitor.probe as probe_mod
from app.config import DEFAULTS
from app.metrics import TargetResult
from app.monitor.probe import Prober, build_dns_query, dns_response_ok, parse_ping_output, ping_command


def test_ping_output_parser():
    assert parse_ping_output("Reply from 1.1.1.1: bytes=32 time=14ms TTL=57") == (True, 14.0)
    assert parse_ping_output("Reply from 1.1.1.1: bytes=32 time<1ms TTL=57") == (True, 1.0)
    assert parse_ping_output("64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=12.4 ms") == (True, 12.4)
    ok, latency = parse_ping_output("Request timed out.")
    assert ok is False and latency is None
    ok, latency = parse_ping_output("1 packets transmitted, 0 received, 100% packet loss")
    assert ok is False and latency is None


def test_ping_command_rejects_injection():
    assert ping_command("1.1.1.1", 1000)[0] == "ping"
    try:
        ping_command("-n 1", 1000)
    except ValueError:
        pass
    else:
        raise AssertionError("option-like host was accepted")


def test_dns_query_and_response():
    packet = build_dns_query("example.com", 0x1234)
    assert packet[:2] == b"\x12\x34"
    header = bytearray(12)
    header[0:2] = b"\x12\x34"
    header[2] = 0x81
    header[3] = 0x80
    header[6:8] = (1).to_bytes(2, "big")
    assert dns_response_ok(bytes(header) + b"rest") is True
    header[3] = 0x83
    assert dns_response_ok(bytes(header)) is False
    assert dns_response_ok(b"") is False


async def _patch_checks(monkeypatch, icmp_ok, tcp_ok, dns_ok, http_ok):
    async def icmp(hosts, timeout_ms):
        return [TargetResult(host, icmp_ok, 18.0 if icmp_ok else None, "icmp", None if icmp_ok else "timeout") for host in hosts]

    async def tcp(hosts, timeout_s):
        return [TargetResult(host, tcp_ok, 22.0 if tcp_ok else None, "tcp", None if tcp_ok else "timeout") for host in hosts]

    async def dns(host, timeout):
        return dns_ok, 4.0 if dns_ok else None

    async def http(url, timeout, client):
        return http_ok, 9.0 if http_ok else None

    monkeypatch.setattr(probe_mod, "icmp_many", icmp)
    monkeypatch.setattr(probe_mod, "tcp_many", tcp)
    monkeypatch.setattr(probe_mod, "check_dns", dns)
    monkeypatch.setattr(probe_mod, "check_http", http)


def test_prober_prefers_icmp_and_ignores_one_dead_target(monkeypatch):
    asyncio.run(_prefers_icmp(monkeypatch))


async def _prefers_icmp(monkeypatch):
    async def icmp(hosts, timeout_ms):
        return [
            TargetResult(hosts[0], False, None, "icmp", "timeout"),
            TargetResult(hosts[1], True, 19.0, "icmp", None),
            TargetResult(hosts[2], True, 21.0, "icmp", None),
        ]

    async def tcp(hosts, timeout_s):
        return [TargetResult(host, True, 50.0, "tcp", None) for host in hosts]

    async def dns(host, timeout):
        return True, 3.0

    async def http(url, timeout, client):
        return True, 8.0

    monkeypatch.setattr(probe_mod, "icmp_many", icmp)
    monkeypatch.setattr(probe_mod, "tcp_many", tcp)
    monkeypatch.setattr(probe_mod, "check_dns", dns)
    monkeypatch.setattr(probe_mod, "check_http", http)
    prober = Prober()
    try:
        sample = await prober.probe(DEFAULTS)
    finally:
        await prober.aclose()
    assert sample.state == "online"
    assert prober.method == "icmp"
    assert sample.method == "icmp"
    assert sample.success_count == 2
    assert sample.latency_ms == 20.0


def test_prober_switches_to_tcp_when_icmp_is_filtered(monkeypatch):
    asyncio.run(_switches(monkeypatch))


async def _switches(monkeypatch):
    await _patch_checks(monkeypatch, icmp_ok=False, tcp_ok=True, dns_ok=True, http_ok=True)
    prober = Prober()
    try:
        sample = await prober.probe(DEFAULTS)
    finally:
        await prober.aclose()
    assert prober.method == "tcp"
    assert sample.state == "online"
    assert sample.method == "tcp"
    assert sample.latency_ms == 22.0


def test_prober_offline_only_when_every_check_fails(monkeypatch):
    asyncio.run(_offline(monkeypatch))


async def _offline(monkeypatch):
    await _patch_checks(monkeypatch, icmp_ok=False, tcp_ok=False, dns_ok=False, http_ok=False)
    prober = Prober()
    try:
        sample = await prober.probe(DEFAULTS)
    finally:
        await prober.aclose()
    assert sample.state == "offline"
    assert prober.method == "auto"
