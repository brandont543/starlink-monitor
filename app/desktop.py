"""Desktop window, system tray, and browser fallback."""

from __future__ import annotations

import logging
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

log = logging.getLogger("starlink.desktop")


def pick_port(preferred: int) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"No free port near {preferred}")


def wait_healthy(port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/api/health"
    last = "not started"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return
        except Exception as exc:
            last = str(exc)
            time.sleep(0.15)
    raise RuntimeError(f"Monitor did not become healthy: {last}")


def _app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("starlink.monitor")
    except Exception:
        log.debug("could not set app user model id", exc_info=True)


def _tray_image():
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, 60, 60), fill=(12, 18, 24, 255))
    draw.ellipse((14, 14, 50, 50), outline=(142, 231, 200, 255), width=4)
    draw.ellipse((28, 28, 36, 36), fill=(142, 231, 200, 255))
    return image


def open_window(url: str, holder: dict, *, force_browser: bool, use_tray: bool) -> None:
    _app_id()
    if force_browser:
        _browser_loop(url, holder, use_tray)
        return
    try:
        import webview
    except Exception:
        log.exception("pywebview is unavailable; opening the default browser")
        _browser_loop(url, holder, use_tray)
        return

    try:
        webview.settings["ALLOW_DOWNLOADS"] = True
        window = webview.create_window(
            "Starlink Monitor",
            url,
            width=1280,
            height=860,
            min_size=(980, 680),
            background_color="#080b10",
            text_select=True,
        )
        state = {"allow_close": not use_tray, "icon": None}

        def on_closing() -> bool:
            if state["allow_close"] or state["icon"] is None:
                return True
            try:
                window.hide()
            except Exception:
                log.exception("hide failed")
                return True
            return False

        window.events.closing += on_closing

        def show_window(_icon=None, _item=None) -> None:
            try:
                window.show()
            except Exception:
                log.exception("show failed")
                webbrowser.open(url)

        def run_speed(_icon=None, _item=None) -> None:
            service = holder.get("service")
            if service is not None:
                service.request_speedtest()

        def quit_app(_icon=None, _item=None) -> None:
            state["allow_close"] = True
            _shutdown(holder)
            icon = state.get("icon")
            if icon is not None:
                try:
                    icon.stop()
                except Exception:
                    log.debug("tray stop failed", exc_info=True)
            try:
                window.destroy()
            except Exception:
                log.debug("window destroy failed", exc_info=True)

        if use_tray:
            state["icon"] = _start_tray(show_window, run_speed, quit_app)

        webview.start()
    except Exception:
        log.exception("WebView2 window failed; opening the default browser")
        _browser_loop(url, holder, use_tray)
        return
    _shutdown(holder)


def _start_tray(on_open, on_speed, on_quit):
    try:
        import pystray
    except Exception:
        log.exception("system tray is unavailable")
        return None
    menu = pystray.Menu(
        pystray.MenuItem("Open dashboard", on_open, default=True),
        pystray.MenuItem("Run speed test", on_speed),
        pystray.MenuItem("Quit", on_quit),
    )
    icon = pystray.Icon("starlink-monitor", _tray_image(), "Starlink Monitor", menu)
    threading.Thread(target=icon.run, name="starlink-tray", daemon=True).start()
    return icon


def _browser_loop(url: str, holder: dict, use_tray: bool) -> None:
    webbrowser.open(url)
    log.info("Dashboard: %s", url)
    icon = None

    def quit_app(_icon=None, _item=None) -> None:
        _shutdown(holder)
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        holder["browser_stop"] = True

    if use_tray:
        icon = _start_tray(lambda *_: webbrowser.open(url), lambda *_: _run_speed(holder), quit_app)
    try:
        while not holder.get("browser_stop"):
            time.sleep(0.4)
    except KeyboardInterrupt:
        _shutdown(holder)


def _run_speed(holder: dict) -> None:
    service = holder.get("service")
    if service is not None:
        service.request_speedtest()


def _shutdown(holder: dict) -> None:
    service = holder.get("service")
    server = holder.get("server")
    if service is not None:
        service.stop()
    if server is not None:
        server.should_exit = True
