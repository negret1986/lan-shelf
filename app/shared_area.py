"""HTTP handlers for the shared history, text entries and versioned note."""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid

from aiohttp import web

from . import public_shelf
from .volume_storage import utc_now
from .web_runtime import MAX_TEXT_CHARS, SHELF, STORAGE, WRITE_LOCK, broadcast, read_json, request_id, storage_task


async def api_state(request: web.Request) -> web.Response:
    body = await asyncio.to_thread(lambda: json.dumps(request.app[SHELF].snapshot()))
    return web.Response(text=body, content_type="application/json")


async def update_note(request: web.Request) -> web.Response:
    body = await read_json(request)
    content = body.get("content")
    base_version = body.get("baseVersion")
    source_id = str(body.get("sourceId") or "")[:80]
    if not isinstance(content, str) or type(base_version) is not int or not 0 <= base_version <= 2**63 - 1:
        return web.json_response({"error": "invalid_note"}, status=400)
    try:
        content.encode("utf-8")
        source_id.encode("utf-8")
    except UnicodeEncodeError:
        return web.json_response({"error": "invalid_note"}, status=400)
    if len(content) > MAX_TEXT_CHARS:
        return web.json_response({"error": "note_too_large", "maxChars": MAX_TEXT_CHARS}, status=413)

    async with request.app[WRITE_LOCK]:
        with request.app[SHELF].connect() as connection:
            current = public_shelf.read_note(connection)
            if base_version != current["version"]:
                return web.json_response({"error": "version_conflict", "note": current}, status=409)
            if content == current["content"]:
                return web.json_response({"note": current})
            updated = {
                "content": content,
                "version": current["version"] + 1,
                "updatedAt": utc_now(),
            }
            connection.execute(
                "UPDATE shared_note SET content = ?, version = ?, updated_at = ? WHERE singleton = 1",
                (updated["content"], updated["version"], updated["updatedAt"]),
            )
    await broadcast(request.app, {"type": "note_updated", "note": updated, "sourceId": source_id})
    return web.json_response({"note": updated})


async def feed(request):
    try:
        limit = int(request.query.get("limit", "50"))
        before = int(request.query["before"]) if "before" in request.query else None
        if not 1 <= limit <= 100 or before is not None and not 1 <= before <= 2**63 - 1:
            raise ValueError()
    except ValueError:
        return web.json_response({"error": "invalid_pagination"}, status=400)
    query = request.query.get("q", "").strip()
    if len(query) > 200:
        return web.json_response({"error": "invalid_query"}, status=400)
    body = await asyncio.to_thread(request.app[SHELF].feed_page, query, before, limit)
    return web.Response(body=body, content_type="application/json")


async def post_text(request):
    body = await read_json(request)
    text = body.get("text")
    client_id = request_id(body.get("clientRequestId"))
    if not client_id or not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
        return web.json_response({"error": "invalid_text"}, status=400)
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError:
        return web.json_response({"error": "invalid_text"}, status=400)
    fingerprint = hashlib.sha256(b"text\0" + encoded).hexdigest()
    app = request.app
    async with app[WRITE_LOCK]:
        result, status = await storage_task(save_text, app, client_id, fingerprint, text, len(encoded))
    if status == 201:
        await broadcast(app, {'type':'shared_changed'})
    return web.json_response(result, status=status)


def save_text(app, client_id, fingerprint, text, size):
    store = app[STORAGE]
    with store.connect(write=True), app[SHELF].connect() as db:
        prior = public_shelf.prior_request(db, client_id, fingerprint)
        if prior:
            return {'entry': app[SHELF].entry(db, prior)}, 200
        if size > store.upload_room(refresh=True):
            return {'error': 'storage_limit_reached'}, 507
        entry_id = uuid.uuid4().hex
        created = utc_now()
        db.execute("INSERT INTO shared_entries(id,kind,content,created_at) VALUES (?,'text',?,?)",
                   (entry_id, text, created))
        db.execute('INSERT INTO shared_requests VALUES (?,?,?,?)', (client_id, fingerprint, entry_id, created))
        entry = app[SHELF].entry(db, entry_id)
    store.quota_changed()
    return {'entry': entry}, 201


async def note(request):
    return web.json_response(request.app[SHELF].snapshot(include_files=False))
