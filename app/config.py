"""Defaults and validation for settings stored in the local database."""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlparse

APP_ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict = {
    "ping_interval_s": 2.5,
    "speedtest_interval_s": 1200.0,
    "speedtest_paused": False,
    "ping_targets": ["1.1.1.1", "8.8.8.8", "9.9.9.9"],
    "dns_check_host": "one.one.one.one",
    "http_check_url": "https://cp.cloudflare.com/",
    "dish_grpc_addr": "192.168.100.1:9200",
    "dish_poll_interval_s": 3.0,
    "keep_awake": True,
}

_HOST = re.compile(
    r"\A(?:(?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)\Z"
)


def valid_host(value: str) -> bool:
    if not value or value.startswith("-") or ".." in value:
        return False
    if not _HOST.match(value):
        return False
    if all(part.isdigit() for part in value.split(".")) and value.count(".") == 3:
        return all(0 <= int(part) <= 255 for part in value.split("."))
    return True


def _as_bool(value: object, label: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"{label} must be true or false")


def _as_float(value: object, label: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if number < low or number > high:
        raise ValueError(f"{label} must be between {low:g} and {high:g}")
    return number


def _normalize_targets(value: object) -> list[str]:
    if isinstance(value, str):
        parts = re.split(r"[\s,]+", value.strip())
    elif isinstance(value, list):
        parts = [str(item).strip() for item in value]
    else:
        raise ValueError("Ping targets must be a list of hosts")
    targets: list[str] = []
    for part in parts:
        if not part:
            continue
        if not valid_host(part):
            raise ValueError(f"Invalid ping target: {part}")
        if part not in targets:
            targets.append(part)
    if not 1 <= len(targets) <= 6:
        raise ValueError("Choose between 1 and 6 ping targets")
    return targets


def _normalize_dish(value: object) -> str:
    if not isinstance(value, str) or value.count(":") != 1:
        raise ValueError("Dish address must look like 192.168.100.1:9200")
    host, port_text = value.strip().split(":")
    if not valid_host(host):
        raise ValueError("Dish address host is invalid")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ValueError("Dish port must be a number") from exc
    if not 1 <= port <= 65535:
        raise ValueError("Dish port must be between 1 and 65535")
    return f"{host}:{port}"


def _normalize_url(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("HTTP check URL must be a string")
    text = value.strip()
    if len(text) > 300:
        raise ValueError("HTTP check URL is too long")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("HTTP check URL must start with http:// or https://")
    return text


def validate_settings(settings: dict) -> dict:
    """Return a normalized full settings dict, or raise ValueError."""
    unknown = set(settings) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown setting: {sorted(unknown)[0]}")
    merged = {**DEFAULTS, **settings}
    return {
        "ping_interval_s": _as_float(merged["ping_interval_s"], "Ping interval", 1, 120),
        "speedtest_interval_s": _as_float(merged["speedtest_interval_s"], "Speed test interval", 60, 86400),
        "speedtest_paused": _as_bool(merged["speedtest_paused"], "Speed test pause"),
        "ping_targets": _normalize_targets(merged["ping_targets"]),
        "dns_check_host": _require_host(merged["dns_check_host"], "DNS check host"),
        "http_check_url": _normalize_url(merged["http_check_url"]),
        "dish_grpc_addr": _normalize_dish(merged["dish_grpc_addr"]),
        "dish_poll_interval_s": _as_float(merged["dish_poll_interval_s"], "Dish poll interval", 2, 120),
        "keep_awake": _as_bool(merged["keep_awake"], "Keep awake"),
    }


def _require_host(value: object, label: str) -> str:
    if not isinstance(value, str) or not valid_host(value.strip()):
        raise ValueError(f"{label} is invalid")
    return value.strip()


def default_data_dir() -> Path:
    override = os.environ.get("STARLINK_MONITOR_DATA")
    path = Path(override).expanduser() if override else APP_ROOT / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def apply_settings(current: dict, patch: dict) -> dict:
    if not isinstance(patch, dict):
        raise ValueError("Settings must be a JSON object")
    unknown = set(patch) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown setting: {sorted(unknown)[0]}")
    return validate_settings({**current, **patch})
