"""Logging to stderr and a rotating file under the gitignored data directory.

Double-clicking start.bat uses pythonw.exe, which has no console. Writing to
the missing stderr crashes the process before the window opens, so stdio is
pointed at the null device first and every log line also goes to a file.
"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

NO_CONSOLE = sys.stderr is None or sys.stdout is None


def prepare_stdio() -> None:
    """Give pythonw a real stdout/stderr so libraries can log without crashing."""
    if sys.stderr is not None and sys.stdout is not None:
        return
    sink = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = sink
    if sys.stderr is None:
        sys.stderr = sink


def configure_logging(folder: Path) -> None:
    prepare_stdio()
    folder.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root.handlers.clear()
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(formatter)
    root.addHandler(stream)
    try:
        file_handler = RotatingFileHandler(
            folder / "monitor.log",
            maxBytes=2_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError:
        logging.getLogger("starlink").warning("file logging unavailable")
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)


def uvicorn_log_config() -> dict:
    """Keep the file logger uvicorn would otherwise disable, and don't require a console."""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "loggers": {
            "uvicorn": {"level": "INFO", "propagate": True},
            "uvicorn.error": {"level": "INFO", "propagate": True},
            "uvicorn.access": {"level": "WARNING", "propagate": True},
        },
    }


def report_startup_failure(message: str) -> None:
    """Show a dialog when there is no console to read."""
    logging.getLogger("starlink").error("%s", message)
    if not NO_CONSOLE or sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, message, "Starlink Monitor", 0x10)
    except Exception:
        logging.getLogger("starlink").debug("message box failed", exc_info=True)
