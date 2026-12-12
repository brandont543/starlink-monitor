"""Launch the monitor and its desktop window.

Headless mode (`--headless`) is for tests and machines without a display.
The Windows launchers use the default windowed mode.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading

import uvicorn

from app import __version__
from app.api.server import create_app
from app.config import default_data_dir
from app.desktop import open_window, pick_port, wait_healthy
from app.logsetup import configure_logging
from app.monitor.service import MonitorService
from app.storage.db import Database

log = logging.getLogger("starlink")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Starlink Mini connection monitor")
    parser.add_argument("--headless", action="store_true", help="Serve the dashboard without a desktop window")
    parser.add_argument("--port", type=int, default=8765, help="Loopback port (default 8765)")
    parser.add_argument("--browser", action="store_true", help="Open the system browser instead of a desktop window")
    parser.add_argument("--no-tray", action="store_true", help="Do not add a system tray icon")
    return parser


async def serve(port: int, holder: dict | None) -> None:
    database = Database(default_data_dir() / "monitor.db")
    service = MonitorService(database)
    app = create_app(service)
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="info",
        access_log=False,
    )
    server = uvicorn.Server(config)
    if holder is not None:
        holder["service"] = service
        holder["server"] = server
    try:
        await asyncio.gather(server.serve(), service.run())
    finally:
        service.stop()


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("GRPC_VERBOSITY", "ERROR")
    args = build_parser().parse_args(argv)
    configure_logging(default_data_dir())
    try:
        port = pick_port(args.port)
    except RuntimeError as exc:
        log.error("%s", exc)
        return 1
    url = f"http://127.0.0.1:{port}/"
    log.info("Starlink Monitor %s at %s", __version__, url)
    if args.headless:
        try:
            asyncio.run(serve(port, None))
        except KeyboardInterrupt:
            log.info("stopped")
        return 0

    holder: dict = {}

    def runner() -> None:
        try:
            asyncio.run(serve(port, holder))
        except Exception:
            log.exception("server stopped")

    thread = threading.Thread(target=runner, name="starlink-server", daemon=True)
    thread.start()
    try:
        wait_healthy(port)
    except Exception as exc:
        log.error("%s", exc)
        holder_service = holder.get("service")
        if holder_service is not None:
            holder_service.stop()
        return 1
    open_window(url, holder, force_browser=args.browser, use_tray=not args.no_tray)
    thread.join(timeout=8)
    return 0


if __name__ == "__main__":
    sys.exit(main())
