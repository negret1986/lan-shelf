"""App-local write locks, WebSocket subscribers and bounded request I/O."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from aiohttp import WSMsgType, web

from . import public_shelf, volume_storage

LOG = logging.getLogger(__name__)
MAX_TEXT_CHARS = 500_000
MAX_JSON_BYTES = 8 * 1024**2
NOTIFY_TIMEOUT = 2

SHELF = web.AppKey("public_shelf", public_shelf.PublicShelf)
CLIENTS = web.AppKey("clients", set)
WRITE_LOCK = web.AppKey("write_lock", asyncio.Lock)
UPLOAD_LOCKS = web.AppKey("upload_locks", WeakValueDictionary)
STORAGE = web.AppKey("volume_storage", volume_storage.VolumeStorage)


async def broadcast(app: web.Application, message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False)

    async def send(socket):
        if socket.closed:
            app[CLIENTS].discard(socket)
            return
        try:
            await asyncio.wait_for(socket.send_str(payload), timeout=NOTIFY_TIMEOUT)
        except (ConnectionError, RuntimeError, asyncio.TimeoutError) as error:
            app[CLIENTS].discard(socket)
            LOG.warning("public_notification_failed type=%s", type(error).__name__)

    await asyncio.gather(*(send(socket) for socket in tuple(app[CLIENTS])))


async def read_json(request: web.Request) -> dict[str, Any]:
    """Bound small control requests independently of the attachment limit."""
    raw = bytearray()
    async for chunk in request.content.iter_chunked(64 * 1024):
        raw.extend(chunk)
        if len(raw) > MAX_JSON_BYTES:
            raise web.HTTPRequestEntityTooLarge(
                max_size=MAX_JSON_BYTES, actual_size=len(raw),
                text='{"error":"json_too_large"}', content_type="application/json",
            )
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise web.HTTPBadRequest(text='{"error":"invalid_json"}', content_type="application/json") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error":"invalid_json"}', content_type="application/json")
    return body


def request_id(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,100}', value):
        raise web.HTTPBadRequest(text='{"error":"invalid_request_id"}', content_type='application/json')
    return value


async def storage_task(function, *args, **kwargs):
    """Keep the caller's directory handles and write lock alive until I/O finishes."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise


async def websocket(request: web.Request) -> web.WebSocketResponse:
    origin = request.headers.get("Origin")
    if origin is not None:
        try:
            supplied = urlsplit(origin)
            expected = urlsplit(f"{request.scheme}://{request.host}")
            def origin_tuple(url):
                return url.scheme.lower(), url.hostname, url.port or (443 if url.scheme == "https" else 80)
            allowed = not supplied.username and not supplied.password and not supplied.path and not supplied.query and not supplied.fragment and origin_tuple(supplied) == origin_tuple(expected)
        except ValueError:
            allowed = False
        if not allowed:
            raise web.HTTPForbidden(text='{"error":"origin_not_allowed"}', content_type="application/json")
    socket = web.WebSocketResponse(heartbeat=25, max_msg_size=64 * 1024)
    await socket.prepare(request)
    paged = request.query.get("snapshot") == "paged"
    async with request.app[WRITE_LOCK]:
        if paged:
            state = request.app[SHELF].snapshot(include_files=False)
        else:
            state = await asyncio.to_thread(request.app[SHELF].snapshot)
        request.app[CLIENTS].add(socket)
    try:
        hello = {"type": "hello", "state": state, "clients": len(request.app[CLIENTS])}
        if paged:
            hello["maxUploadBytes"] = request.app[STORAGE].max_upload
        await socket.send_json(hello)
        await broadcast(request.app, {"type": "presence", "clients": len(request.app[CLIENTS])})
        async for message in socket:
            if message.type == WSMsgType.TEXT and message.data == "ping":
                await socket.send_str('{"type":"pong"}')
            elif message.type == WSMsgType.ERROR:
                break
    finally:
        request.app[CLIENTS].discard(socket)
        await broadcast(request.app, {"type": "presence", "clients": len(request.app[CLIENTS])})
    return socket


async def close_websockets(app: web.Application) -> None:
    for socket in tuple(app[CLIENTS]):
        await socket.close(code=1001, message=b"server shutdown")
    app[CLIENTS].clear()
