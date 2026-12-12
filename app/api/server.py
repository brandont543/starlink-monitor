"""Local dashboard API. Binds to loopback only."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.storage.db import payload_to_csv

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

RANGES = {
    "1h": 3600.0,
    "6h": 6 * 3600.0,
    "24h": 86400.0,
    "3d": 3 * 86400.0,
    "7d": 7 * 86400.0,
    "all": None,
}


def parse_range(key: str, now: float | None = None) -> tuple[str, float, float]:
    moment = time.time() if now is None else now
    cleaned = (key or "").lower().strip()
    if cleaned not in RANGES:
        raise ValueError("Range must be one of 1H, 6H, 24H, 3D, 7D, All")
    span = RANGES[cleaned]
    if span is None:
        return cleaned, 0.0, moment
    return cleaned, moment - span, moment


def create_app(service) -> FastAPI:
    app = FastAPI(title="Starlink Monitor", version=__version__, docs_url=None, redoc_url=None)
    app.state.service = service

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/api/health")
    def health() -> dict:
        db_ok = False
        try:
            db_ok = service.db.ping()
        except Exception:
            db_ok = False
        return {"ok": db_ok, "version": __version__, "db": db_ok}

    @app.get("/api/status")
    def status() -> dict:
        return service.status_dict()

    @app.get("/api/history")
    def history(range_key: str = Query("24h", alias="range")) -> dict:
        try:
            key, start, end = parse_range(range_key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return service.db.history(start, end, range_key=key)

    @app.get("/api/summary")
    def summary(range_key: str = Query("24h", alias="range")) -> dict:
        try:
            key, start, end = parse_range(range_key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        with service.live.lock:
            live = bool(service.live.monitor_running)
        return service.db.summary(start, end, range_key=key, live=live)

    @app.get("/api/outages")
    def outages(
        range_key: str = Query("24h", alias="range"),
        kind: str = "all",
        severity: str = "all",
        sort: str = "start",
        direction: str = "desc",
    ) -> dict:
        try:
            _key, start, end = parse_range(range_key)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        rows = service.db.list_outages(
            start,
            end,
            kind=kind,
            severity=severity,
            sort=sort,
            direction=direction,
        )
        return {"outages": rows}

    @app.get("/api/settings")
    def get_settings() -> dict:
        settings = service.settings.snapshot()
        settings["keep_awake_supported"] = sys.platform == "win32"
        return settings

    @app.put("/api/settings")
    async def put_settings(request: Request) -> dict:
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(400, "Settings must be JSON") from exc
        try:
            updated = service.update_settings(payload)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        updated = dict(updated)
        updated["keep_awake_supported"] = sys.platform == "win32"
        return updated

    @app.post("/api/speedtest/start")
    def start_speedtest() -> dict:
        return service.request_speedtest()

    @app.post("/api/speedtest/pause")
    def pause_speedtest() -> dict:
        settings = service.set_speed_paused(True)
        return {"ok": True, "speedtest_paused": settings["speedtest_paused"]}

    @app.post("/api/speedtest/resume")
    def resume_speedtest() -> dict:
        settings = service.set_speed_paused(False)
        return {"ok": True, "speedtest_paused": settings["speedtest_paused"]}

    @app.get("/api/export.json")
    def export_json(
        range_key: str = Query("24h", alias="range"),
        detail: str = "auto",
        save: int = 0,
    ) -> Response:
        payload, _csv = _export_payload(service, range_key, detail)
        body = json.dumps(payload, indent=2).encode("utf-8")
        name = _export_name(range_key, "json")
        headers = _export_headers(service, name, body, bool(save))
        return Response(content=body, media_type="application/json", headers=headers)

    @app.get("/api/export.csv")
    def export_csv(
        range_key: str = Query("24h", alias="range"),
        detail: str = "auto",
        save: int = 0,
    ) -> Response:
        payload, csv_text = _export_payload(service, range_key, detail)
        del payload
        body = csv_text.encode("utf-8-sig")
        name = _export_name(range_key, "csv")
        headers = _export_headers(service, name, body, bool(save))
        return Response(content=body, media_type="text/csv; charset=utf-8", headers=headers)

    return app


def _export_payload(service, range_key: str, detail: str) -> tuple[dict, str]:
    try:
        key, start, end = parse_range(range_key)
        with service.live.lock:
            live = bool(service.live.monitor_running)
        payload = service.db.export_payload(start, end, range_key=key, detail=detail, live=live)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return payload, payload_to_csv(payload)


def _export_name(range_key: str, extension: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    safe = (range_key or "range").lower().replace(" ", "")
    return f"starlink-{safe}-{stamp}.{extension}"


def _export_headers(service, name: str, body: bytes, save: bool) -> dict[str, str]:
    headers = {"Content-Disposition": f'attachment; filename="{name}"'}
    if save:
        folder = service.db.path.parent / "exports"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(body)
        headers["X-Saved-Path"] = str(path)
    return headers
