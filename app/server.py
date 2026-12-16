"""Compose the web server for an enrolled data volume."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sqlite3
from functools import partial
from pathlib import Path
from weakref import WeakValueDictionary

from aiohttp import web

from . import public_shelf, shared_area, volume, volume_storage, web_files, web_runtime
from .web_runtime import CLIENTS, SHELF, STORAGE, UPLOAD_LOCKS, WRITE_LOCK

STATIC_DIR = Path(__file__).resolve().parent / "static"
LOG = logging.getLogger("app.server")


@web.middleware
async def security_headers(request: web.Request, handler):
    try:
        if request.path == "/api/v2" or request.path.startswith("/api/v2/"):
            raise web.HTTPNotFound()
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.headers.get("X-Lan-Share") != "1":
            raise web.HTTPForbidden(text='{"error":"write_header_required"}', content_type="application/json")
        response = await handler(request)
    except web.HTTPException as error:
        response = web.Response(status=error.status, headers=error.headers, body=error.body)
    except public_shelf.IdempotencyConflict:
        response = web.json_response({"error": "idempotency_conflict"}, status=409)
    except public_shelf.EntryDeleted:
        response = web.json_response({"error": "entry_deleted"}, status=410)
    except sqlite3.Error as error:
        LOG.warning("public_database_error type=%s", type(error).__name__)
        response = web.json_response({"error": "storage_unavailable"}, status=503)
    except OSError as error:
        LOG.warning("public_storage_error type=%s", type(error).__name__)
        response = web.json_response({"error": "storage_unavailable"}, status=507)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers[
        "Content-Security-Policy"
    ] = "default-src 'self'; img-src 'self' blob: data:; connect-src 'self' ws: wss:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    if request.path.startswith("/api/") or request.path == "/":
        response.headers["Cache-Control"] = "no-store"
    return response


async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


async def health(request: web.Request) -> web.Response:
    with request.app[SHELF].connect() as connection:
        connection.execute("SELECT 1").fetchone()
        item_count, used_bytes = connection.execute(
            "SELECT records, bytes FROM storage_totals WHERE source='shared_items'"
        ).fetchone()
    return web.json_response(
        {
            "ok": True,
            "service": "lan-share",
            "items": item_count,
            "usedBytes": used_bytes,
            "clients": len(request.app[CLIENTS]),
        }
    )


async def storage_lifecycle(app):
    shelf = app[SHELF]
    with app[STORAGE].lease(shelf), shelf.connect() as connection:
        # Keep the WAL open between requests. Finalize the read before serving
        # so other connections can checkpoint and truncate it while we are idle.
        connection.execute("SELECT seq FROM shared_entries LIMIT 1").close()
        yield


def create_app(
    data_dir: str | Path | None = None,
    *,
    max_upload_bytes: int | None = None,
    max_total_bytes: int | None = None,
    enable_device_api: bool = False,
) -> web.Application:
    # Existing release checks call create_app(enable_device_api=False).
    if enable_device_api:
        raise ValueError("The device API has been retired")
    root = Path(data_dir if data_dir is not None else os.environ.get("DATA_DIR", "/data"))
    try:
        volume.check_volume(root, volume.expected_id())
    except (ValueError, OSError, sqlite3.Error) as error:
        raise RuntimeError(f"Data volume rejected before startup: {error}") from error
    selected_data_dir = root.resolve()
    max_upload = max_upload_bytes or int(os.environ.get("MAX_UPLOAD_BYTES", str(volume_storage.DEFAULT_MAX_UPLOAD)))
    max_total = max_total_bytes or int(os.environ.get("MAX_TOTAL_BYTES", str(volume_storage.DEFAULT_MAX_TOTAL)))
    app = web.Application(middlewares=[security_headers], client_max_size=max_upload + 1024**2)
    app[SHELF] = public_shelf.PublicShelf(selected_data_dir)
    app[CLIENTS] = set()
    app[WRITE_LOCK] = asyncio.Lock()
    app[UPLOAD_LOCKS] = WeakValueDictionary()
    app[SHELF].initialize()
    app[STORAGE] = volume_storage.VolumeStorage(selected_data_dir, max_upload=max_upload, max_total=max_total)
    app.cleanup_ctx.append(storage_lifecycle)
    app.add_routes([
        web.get("/", index),
        web.get("/health", health),
        web.get("/api/state", shared_area.api_state),
        web.put("/api/note", shared_area.update_note),
        web.post("/api/items", web_files.upload_item),
        web.post("/api/items/clear", web_files.clear_items),
        web.get("/api/items/{item_id}/preview", web_files.preview_item),
        web.get("/api/items/{item_id}/download", web_files.download_item),
        web.delete("/api/items/{item_id}", web_files.delete_item),
        web.get("/ws", web_runtime.websocket),
        web.static("/static", STATIC_DIR, append_version=True),
        web.get("/api/shared", shared_area.feed),
        web.post("/api/shared/texts", shared_area.post_text),
        web.post("/api/shared/files", partial(web_files.upload_item, shared=True)),
        web.get("/api/shared/files/{item_id}/download", web_files.download_item),
        web.delete("/api/shared/entries/{entry_id}", web_files.delete_entry),
        web.get("/api/shared/note", shared_area.note),
        web.put("/api/shared/note", shared_area.update_note),
    ])
    app.on_shutdown.append(web_runtime.close_websockets)
    return app


async def run_server() -> None:
    port = int(os.environ.get("PORT", "8080"))
    bind_host = os.environ.get("LAN_SHARE_BIND_HOST", "127.0.0.1")
    # Query strings and credentials are excluded from access logs.
    runner = web.AppRunner(create_app(), access_log_format='%a %s %b')
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    try:
        await runner.setup()
        await web.TCPSite(runner, bind_host, port).start()
        await stop.wait()
    finally:
        await runner.cleanup()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)


def main() -> None:
    asyncio.run(run_server())


if __name__ == "__main__":
    main()
