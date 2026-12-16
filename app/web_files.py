"""HTTP contracts for public attachment upload, download and removal."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import nullcontext

from aiohttp import web
from aiohttp.multipart import BodyPartReader

from . import attachment_http, blob_store, public_shelf
from .volume_storage import utc_now
from .web_runtime import SHELF, STORAGE, UPLOAD_LOCKS, WRITE_LOCK, broadcast, read_json, request_id, storage_task

# Leave room on the data volume for SQLite transactions and their WAL.
UPLOAD_DISK_RESERVE = 16 * 1024**2


def write_chunk(target, data):
    check_disk_space(target.fileno(), len(data))
    target.write(data)
    target.flush()


async def check_quota(store, amount: int, *, refresh: bool = False) -> None:
    # The caller holds WRITE_LOCK through admission. Avoid a disk read on each chunk.
    room = store.cached_upload_room()
    if refresh or room is None or amount > room:
        room = await storage_task(store.upload_room, refresh=True)
    if amount > room:
        raise web.HTTPInsufficientStorage(text='{"error":"storage_limit_reached"}', content_type="application/json")


def check_disk_space(fd, amount):
    if shutil.disk_usage(fd).free - amount < UPLOAD_DISK_RESERVE:
        raise web.HTTPInsufficientStorage(text='{"error":"disk_space_low"}', content_type="application/json")


def original_matches(directory, name, size: int, digest: str) -> bool:
    try:
        with blob_store.attachment_directory(directory) as fd, blob_store.open_blob(fd, name) as source:
            return os.fstat(source.fileno()).st_size == size and hashlib.file_digest(source, "sha256").hexdigest() == digest
    except (FileNotFoundError, NotADirectoryError, blob_store.UnsafeBlob):
        return False


async def upload_item(request: web.Request, *, shared=False) -> web.Response:
    if shared and not request.headers.get("X-Client-File-Id"):
        return web.json_response({"error": "request_id_required"}, status=400)
    client_id = request_id(request.headers.get("X-Client-File-Id"))
    if not request.content_type.startswith("multipart/"):
        return web.json_response({"error": "multipart_required"}, status=415)
    # A concurrent retry waits for its own key only. Weak entries disappear after
    # the last waiter leaves. Re-check the database after acquiring the key.
    lock = request.app[UPLOAD_LOCKS].setdefault(client_id, asyncio.Lock()) if client_id else nullcontext()
    async with lock:
        with blob_store.attachment_directory(request.app[SHELF].uploads) as fd:
            return await receive_upload(request, client_id, fd, shared=shared)


async def receive_upload(request: web.Request, client_id: str | None, fd: int, *, shared: bool) -> web.Response:
    store = request.app[STORAGE]
    shelf = request.app[SHELF]
    directory = shelf.uploads
    previous = shelf.upload_candidate(client_id) if client_id else None
    if previous is None:
        # Multipart Content-Length includes framing. The browser supplies the file
        # size separately as a hint. Actual chunks are always checked before writing.
        size_hint = request.headers.get("X-File-Size", "")
        expected = int(size_hint) if re.fullmatch(r"[0-9]{1,19}", size_hint) else 0
        if expected > store.max_upload:
            raise web.HTTPRequestEntityTooLarge(max_size=store.max_upload, actual_size=expected)
        async with request.app[WRITE_LOCK]:
            await check_quota(store, max(expected, 1), refresh=True)
        await storage_task(check_disk_space, fd, max(expected, 1))
    item_id = uuid.uuid4().hex
    stored_name = item_id
    partial_name = f".{stored_name}.part"
    size = 0
    staged = 0
    checksum = hashlib.sha256()
    committed = False
    created_partial = renamed = False
    try:
        reader = await request.multipart()
        field = await reader.next()
        if not isinstance(field, BodyPartReader) or not field.filename or field.name != "file":
            return web.json_response({"error": "file_required"}, status=400)
        original_name = attachment_http.clean_filename(field.filename)
        mime_type = attachment_http.media_type(field.headers.get("Content-Type"))
        with (blob_store.create_partial(fd, partial_name) if previous is None else nullcontext(None)) as target:
            created_partial = target is not None
            while True:
                chunk = await field.read_chunk(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > store.max_upload:
                    raise web.HTTPRequestEntityTooLarge(max_size=store.max_upload, actual_size=size)
                if target is not None:
                    async with request.app[WRITE_LOCK]:
                        await check_quota(store, len(chunk))
                        store.staged_bytes += len(chunk)
                        staged += len(chunk)
                    await storage_task(write_chunk, target, chunk)
                checksum.update(chunk)
            if target is not None:
                await storage_task(os.fsync, target.fileno())
        if await reader.next() is not None:
            return web.json_response({"error": "single_file_required"}, status=400)

        digest = checksum.hexdigest()
        fingerprint = hashlib.sha256(json.dumps([original_name, mime_type, size, digest], ensure_ascii=False).encode()).hexdigest()
        verified_name = None
        if previous is not None and previous["fingerprint"] == fingerprint and previous["stored_name"]:
            # A restore may leave the DB intact but omit or change a blob. Read it
            # outside the write lock, then recheck the tombstone in the transaction.
            if await asyncio.to_thread(original_matches, directory, previous["stored_name"], size, digest):
                verified_name = previous["stored_name"]

        def commit_upload():
            nonlocal renamed, committed
            with store.connect(write=True):
                with request.app[SHELF].connect() as connection:
                    prior = public_shelf.prior_request(connection, client_id, fingerprint)
                    if prior:
                        item = shelf.replay_file(connection, prior, verified_name)
                        if item is None:
                            return 410, {"error": "file_unavailable"}
                        return 200, item
                    if store.upload_room(refresh=True) < 0:
                        return 507, {"error": "storage_limit_reached"}
                    blob_store.publish(directory, fd, partial_name, stored_name)
                    renamed = True
                    os.fsync(fd)
                    created_at = utc_now()
                    connection.execute(
                        "INSERT INTO shared_items(id, original_name, stored_name, mime_type, size, created_at, sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (item_id, original_name, stored_name, mime_type, size, created_at, digest),
                    )
                    public_shelf.remember_file(connection, item_id, created_at, client_id, fingerprint)
                    row = connection.execute("SELECT * FROM shared_items WHERE id=?", (item_id,)).fetchone()
                    item = request.app[SHELF].file_payload(row)
                committed = True
                store.quota_changed()
            return 201, item

        async with request.app[WRITE_LOCK]:
            status, result = await storage_task(commit_upload)
    except (ValueError, AssertionError):
        return web.json_response({"error": "invalid_multipart"}, status=400)
    finally:
        store.staged_bytes -= staged
        if created_partial and not renamed:
            public_shelf.cleanup_files(fd, [partial_name])
        if renamed and not committed:
            public_shelf.cleanup_files(fd, [stored_name])

    if status == 201:
        await broadcast(request.app, {"type": "item_added", "item": result})
    if status in (200, 201):
        result = {"file" if shared else "item": result}
    return web.json_response(result, status=status)


def find_item(app: web.Application, item_id: str) -> sqlite3.Row | None:
    with app[SHELF].connect() as connection:
        return connection.execute(
            "SELECT * FROM shared_items WHERE id = ?",
            (item_id,),
        ).fetchone()


async def serve_item(request: web.Request, *, preview: bool) -> web.StreamResponse:
    row = find_item(request.app, request.match_info["item_id"])
    if row is None:
        raise web.HTTPNotFound()
    if preview and row["mime_type"] not in public_shelf.SAFE_PREVIEW_TYPES:
        raise web.HTTPNotFound()
    response = attachment_http.attachment_response(request.app[SHELF].uploads, row["stored_name"])
    response.content_type = row["mime_type"] if preview else "application/octet-stream"
    if row["sha256"]:
        response.headers["X-Content-SHA256"] = row["sha256"]
    response.headers["Content-Disposition"] = attachment_http.content_disposition(
        "inline" if preview else "attachment", row["original_name"]
    )
    return response


async def preview_item(request: web.Request) -> web.StreamResponse:
    return await serve_item(request, preview=True)


async def download_item(request: web.Request) -> web.StreamResponse:
    return await serve_item(request, preview=False)


async def remove_from_shelf(app, scope, identifier=None):
    shelf = app[SHELF]
    if scope is not public_shelf.Removal.ALL_FILES:
        exists = await asyncio.to_thread(shelf.has_removal_target, scope, identifier)
        if not exists:
            return 0, 0

    async with app[WRITE_LOCK]:
        try:
            return await storage_task(shelf.remove, scope, identifier)
        except blob_store.UnsafeBlob:
            raise web.HTTPConflict(text='{"error":"unsafe_attachment"}', content_type="application/json") from None


async def delete_item(request: web.Request) -> web.Response:
    item_id = request.match_info["item_id"]
    deleted, failed = await remove_from_shelf(request.app, public_shelf.Removal.FILE, item_id)
    if not deleted:
        raise web.HTTPNotFound()
    await broadcast(request.app, {"type": "item_deleted", "itemId": item_id})
    return web.json_response({"ok": True, "cleanupFailed": failed})


async def delete_entry(request: web.Request) -> web.Response:
    _, failed = await remove_from_shelf(request.app, public_shelf.Removal.ENTRY, request.match_info["entry_id"])
    await broadcast(request.app, {"type": "shared_changed"})
    return web.json_response({"ok": True, "cleanupFailed": failed})


async def clear_items(request: web.Request) -> web.Response:
    body = await read_json(request)
    if body.get("confirm") is not True:
        return web.json_response({"error": "confirmation_required"}, status=400)
    deleted, failed = await remove_from_shelf(request.app, public_shelf.Removal.ALL_FILES)
    await broadcast(request.app, {"type": "items_cleared"})
    await broadcast(request.app, {"type": "shared_changed"})
    return web.json_response({"ok": True, "deleted": deleted, "cleanupFailed": failed})
