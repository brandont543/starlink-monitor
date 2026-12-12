"""Starlink Mini local gRPC telemetry.

The dish listens on 192.168.100.1:9200. When that address is unreachable the
rest of the monitor keeps running and the UI explains how to enable dish stats.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger("starlink.dish")

DISH_TIP = (
    "Dish stats are read from the Starlink Mini at 192.168.100.1:9200. "
    "Connect this PC to the Starlink Wi-Fi, or add a route to 192.168.100.1 "
    "through the Starlink router. No app login is required. "
    "Speed, uptime, and stability monitoring continue either way."
)

ALERTS: tuple[tuple[str, str], ...] = (
    ("thermal_shutdown", "Thermal shutdown"),
    ("thermal_throttle", "Thermal throttle"),
    ("power_supply_thermal_throttle", "Power supply thermal throttle"),
    ("unexpected_location", "Roaming / unexpected location"),
    ("motors_stuck", "Motors stuck"),
    ("mast_not_near_vertical", "Mast not vertical"),
    ("is_heating", "Heating"),
    ("is_power_save_idle", "Power save idle"),
    ("slow_ethernet_speeds", "Slow Ethernet"),
    ("slow_ethernet_speeds_100", "Ethernet limited to 100 Mbps"),
    ("no_ethernet_link", "No Ethernet link"),
    ("install_pending", "Install pending"),
    ("lower_signal_than_predicted", "Signal lower than predicted"),
    ("obstruction_map_reset", "Obstruction map reset"),
)

CAUSE_LABELS = {
    "UNKNOWN": "Unknown",
    "BOOTING": "Booting",
    "STOWED": "Stowed",
    "THERMAL_SHUTDOWN": "Thermal shutdown",
    "NO_SCHEDULE": "No schedule",
    "NO_SATS": "No satellites",
    "OBSTRUCTED": "Obstructed",
    "NO_DOWNLINK": "No downlink",
    "NO_PINGS": "No pings",
    "ACTUATOR_ACTIVITY": "Actuator moving",
    "CABLE_TEST": "Cable test",
    "SLEEPING": "Sleeping",
    "SKY_SEARCH": "Sky search",
    "INHIBIT_RF": "RF inhibited",
}


def cause_label(name: str | None) -> str | None:
    if not name:
        return None
    return CAUSE_LABELS.get(name, name.replace("_", " ").title())


def derive_dish_state(
    *,
    stow_requested: bool | None,
    currently_obstructed: bool | None,
    snr_persistently_low: bool | None,
    pop_ping_drop_rate: float | None,
) -> str:
    if stow_requested:
        return "STOWED"
    if currently_obstructed:
        return "OBSTRUCTED"
    if snr_persistently_low:
        return "SEARCHING"
    if pop_ping_drop_rate is not None and pop_ping_drop_rate >= 0.9:
        return "NO_DOWNLINK"
    return "CONNECTED"


def format_signal(quality: float | None) -> dict:
    if quality is None:
        return {"value": None, "unit": None, "label": "Signal"}
    if 0 <= quality <= 1.5:
        return {"value": round(quality * 100.0, 1), "unit": "%", "label": "Signal quality"}
    return {"value": round(quality, 2), "unit": "dB", "label": "SNR"}


def unix_from_ns(ns: int) -> float | None:
    """Starlink outage timestamps are Unix epoch nanoseconds."""
    if ns < 10**18:
        return None
    ts = ns / 1e9
    if ts < 1_600_000_000 or ts > 4_100_000_000:
        return None
    return ts


def active_alerts(alerts) -> list[str]:
    found: list[str] = []
    for name, label in ALERTS:
        if getattr(alerts, name, False):
            found.append(label)
    return found


@dataclass
class DishOutageEvent:
    start_ts: float
    duration_s: float
    cause: str


@dataclass
class DishSnapshot:
    reachable: bool
    address: str
    checked_at: float
    error: str | None = None
    tip: str = ""
    state: str | None = None
    uptime_s: int | None = None
    obstruction_fraction: float | None = None
    currently_obstructed: bool | None = None
    signal_quality: float | None = None
    snr_above_noise: bool | None = None
    pop_ping_latency_ms: float | None = None
    pop_ping_drop_rate: float | None = None
    downlink_bps: float | None = None
    uplink_bps: float | None = None
    hardware_version: str | None = None
    software_version: str | None = None
    mobility_class: str | None = None
    alerts: list[str] = field(default_factory=list)
    outage_cause: str | None = None
    eth_speed_mbps: int | None = None
    history_outages: list[DishOutageEvent] = field(default_factory=list)

    def to_row(self) -> dict:
        return {
            "ts": self.checked_at,
            "state": self.state,
            "uptime_s": self.uptime_s,
            "obstruction_fraction": self.obstruction_fraction,
            "currently_obstructed": None if self.currently_obstructed is None else int(self.currently_obstructed),
            "signal_quality": self.signal_quality,
            "snr_above_noise": None if self.snr_above_noise is None else int(self.snr_above_noise),
            "pop_ping_latency_ms": self.pop_ping_latency_ms,
            "pop_ping_drop_rate": self.pop_ping_drop_rate,
            "downlink_bps": self.downlink_bps,
            "uplink_bps": self.uplink_bps,
            "hardware_version": self.hardware_version,
            "software_version": self.software_version,
            "mobility_class": self.mobility_class,
            "alerts": list(self.alerts),
            "outage_cause": self.outage_cause,
            "eth_speed_mbps": self.eth_speed_mbps,
        }

    def to_public(self) -> dict:
        signal = format_signal(self.signal_quality)
        return {
            "reachable": self.reachable,
            "address": self.address,
            "checked_at": self.checked_at,
            "error": self.error,
            "tip": "" if self.reachable else (self.tip or DISH_TIP),
            "state": self.state,
            "uptime_s": self.uptime_s,
            "obstruction_fraction": self.obstruction_fraction,
            "obstruction_pct": None if self.obstruction_fraction is None else self.obstruction_fraction * 100.0,
            "currently_obstructed": self.currently_obstructed,
            "signal": signal,
            "signal_quality": self.signal_quality,
            "pop_ping_latency_ms": self.pop_ping_latency_ms,
            "pop_ping_drop_pct": None if self.pop_ping_drop_rate is None else self.pop_ping_drop_rate * 100.0,
            "downlink_mbps": None if self.downlink_bps is None else self.downlink_bps / 1_000_000.0,
            "uplink_mbps": None if self.uplink_bps is None else self.uplink_bps / 1_000_000.0,
            "hardware_version": self.hardware_version,
            "software_version": self.software_version,
            "mobility_class": self.mobility_class,
            "alerts": list(self.alerts),
            "outage_cause": self.outage_cause,
            "outage_label": cause_label(self.outage_cause),
            "eth_speed_mbps": self.eth_speed_mbps,
        }


def unreachable(address: str, error: str) -> DishSnapshot:
    return DishSnapshot(
        reachable=False,
        address=address,
        checked_at=time.time(),
        error=(error or "unreachable")[:300],
        tip=DISH_TIP,
    )


def _cause_name(value: int) -> str:
    from app.dishproto import starlink_pb2

    try:
        return starlink_pb2.DishOutage.Cause.Name(int(value))
    except ValueError:
        return f"CAUSE_{value}"


def _opt_float(message, name: str) -> float | None:
    if not message.HasField(name):
        return None
    return float(getattr(message, name))


def _opt_bool(message, name: str) -> bool | None:
    if not message.HasField(name):
        return None
    return bool(getattr(message, name))


def snapshot_from_status(status, address: str, checked_at: float | None = None) -> DishSnapshot:
    info = status.device_info if status.HasField("device_info") else None
    device_state = status.device_state if status.HasField("device_state") else None
    obstruction = status.obstruction_stats if status.HasField("obstruction_stats") else None
    alerts = active_alerts(status.alerts) if status.HasField("alerts") else []
    cause = None
    if status.HasField("outage"):
        name = _cause_name(status.outage.cause)
        if name != "UNKNOWN":
            cause = name
    mobility = None
    if status.HasField("mobility_class"):
        from app.dishproto import starlink_pb2

        mobility = starlink_pb2.UserMobilityClass.Name(status.mobility_class)
    drop = _opt_float(status, "pop_ping_drop_rate")
    obstructed = bool(obstruction.currently_obstructed) if obstruction is not None else None
    fraction = float(obstruction.fraction_obstructed) if obstruction is not None else None
    stowed = _opt_bool(status, "stow_requested")
    low = _opt_bool(status, "is_snr_persistently_low")
    state = derive_dish_state(
        stow_requested=stowed,
        currently_obstructed=obstructed,
        snr_persistently_low=low,
        pop_ping_drop_rate=drop,
    )
    eth = status.eth_speed_mbps if status.HasField("eth_speed_mbps") else None
    return DishSnapshot(
        reachable=True,
        address=address,
        checked_at=checked_at if checked_at is not None else time.time(),
        tip="",
        state=state,
        uptime_s=int(device_state.uptime_s) if device_state is not None else None,
        obstruction_fraction=fraction,
        currently_obstructed=obstructed,
        signal_quality=_opt_float(status, "signal_quality"),
        snr_above_noise=_opt_bool(status, "is_snr_above_noise_floor"),
        pop_ping_latency_ms=_opt_float(status, "pop_ping_latency_ms"),
        pop_ping_drop_rate=drop,
        downlink_bps=_opt_float(status, "downlink_throughput_bps"),
        uplink_bps=_opt_float(status, "uplink_throughput_bps"),
        hardware_version=(info.hardware_version or None) if info is not None else None,
        software_version=(info.software_version or None) if info is not None else None,
        mobility_class=mobility,
        alerts=alerts,
        outage_cause=cause,
        eth_speed_mbps=int(eth) if eth not in (None, 0) else None,
    )


def history_events(message) -> list[DishOutageEvent]:
    events: list[DishOutageEvent] = []
    for outage in message.outages:
        start = unix_from_ns(int(outage.start_timestamp_ns))
        if start is None:
            continue
        duration = float(outage.duration_ns) / 1e9
        if duration <= 0:
            continue
        events.append(DishOutageEvent(start_ts=start, duration_s=duration, cause=_cause_name(outage.cause)))
    return events


def _short_error(exc: Exception) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return " ".join(text.split())[:300]


class DishClient:
    async def poll(self, address: str, timeout: float = 2.5, include_history: bool = False) -> DishSnapshot:
        try:
            return await asyncio.to_thread(self._poll_blocking, address, timeout, include_history)
        except Exception as exc:
            log.debug("dish poll failed", exc_info=True)
            return unreachable(address, _short_error(exc))

    def _poll_blocking(self, address: str, timeout: float, include_history: bool) -> DishSnapshot:
        try:
            import grpc

            from app.dishproto import starlink_pb2
            from app.dishproto import starlink_pb2_grpc
        except ImportError as exc:
            return unreachable(address, f"Dish telemetry dependency missing: {exc}")

        channel = grpc.insecure_channel(
            address,
            options=[
                ("grpc.enable_http_proxy", 0),
                ("grpc.max_receive_message_length", 16 * 1024 * 1024),
            ],
        )
        try:
            grpc.channel_ready_future(channel).result(timeout=timeout)
            stub = starlink_pb2_grpc.DeviceStub(channel)
            request = starlink_pb2.Request()
            request.id = 1
            request.get_status.SetInParent()
            response = stub.Handle(request, timeout=timeout)
            if response.WhichOneof("response") != "dish_get_status":
                return unreachable(address, "Dish responded without a status message")
            snapshot = snapshot_from_status(response.dish_get_status, address)
            if include_history:
                snapshot.history_outages = self._history(stub, starlink_pb2, timeout)
            return snapshot
        except Exception as exc:
            return unreachable(address, _short_error(exc))
        finally:
            channel.close()

    @staticmethod
    def _history(stub, pb2, timeout: float) -> list[DishOutageEvent]:
        try:
            request = pb2.Request()
            request.id = 2
            request.get_history.SetInParent()
            response = stub.Handle(request, timeout=timeout)
            if response.WhichOneof("response") != "dish_get_history":
                return []
            return history_events(response.dish_get_history)
        except Exception:
            log.info("dish history unavailable", exc_info=True)
            return []

    async def aclose(self) -> None:
        return None
