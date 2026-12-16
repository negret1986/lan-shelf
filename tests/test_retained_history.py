"""Read an archived delivery through the web volume lifecycle, without a device service."""
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from app import volume, web_runtime
from app.server import create_app


PRIVATE_ID = "a" * 32
PRIVATE_BYTES = b"historical private original"
PRIVATE_TABLES = ("devices", "pairings", "files", "transfers", "transfer_files", "recipients")
WEB = {"X-Lan-Share": "1"}


class RetainedHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        volume.enroll(self.root, initialize=True)
        self.database = self.root / "device_share.sqlite3"
        self.original = self.root / "device_uploads" / PRIVATE_ID
        self.original.write_bytes(PRIVATE_BYTES)
        stamp = "2020-01-01T00:00:00.000Z"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executemany("INSERT INTO devices VALUES (?,?,?,?,?,?,?,NULL)", [
                ("sender", "Mac", "macos", "fixture-sender-hash", 1, stamp, stamp),
                ("receiver", "Tablet", "android", "fixture-receiver-hash", 0, stamp, stamp),
            ])
            db.execute("INSERT INTO pairings VALUES (?,?,?,?)", ("fixture-invite-hash", stamp, stamp, "sender"))
            db.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?)", (
                PRIVATE_ID, "sender", "old-upload", "private.bin", "application/octet-stream",
                len(PRIVATE_BYTES), hashlib.sha256(PRIVATE_BYTES).hexdigest(), stamp,
            ))
            db.execute("INSERT INTO transfers VALUES (?,?,?,?,?,?,?,?)",
                       (17, "delivery", "sender", "old-send", "fixture-request-hash", "私有文字", 1, stamp))
            db.execute("INSERT INTO transfer_files VALUES (?,?,?)", ("delivery", PRIVATE_ID, 0))
            db.execute("INSERT INTO recipients VALUES (?,?,?,?,?)", ("delivery", "receiver", "received", stamp, 0))
            # Older backups have the delivery records and originals but predate quota counters.
            for event in ("insert", "delete", "update"):
                db.execute(f"DROP TRIGGER usage_files_{event}")
            db.execute("DROP TABLE storage_totals")

    def archived_rows(self):
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            return {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in PRIVATE_TABLES}

    async def upload(self, client, data):
        form = FormData()
        form.add_field("file", data, filename="public.bin", content_type="application/octet-stream")
        return await client.post("/api/items", headers=WEB, data=form)

    async def test_restart_and_clear_keep_delivery_receipt_and_private_bytes(self):
        expected = self.archived_rows()
        partial = self.original.parent / ("." + "b" * 32 + ".part")
        partial.write_bytes(b"unfinished private bytes")
        saved_partial = None
        for startup in range(2):
            async with TestClient(TestServer(create_app(self.root))) as client:
                self.assertEqual((await (await client.get("/api/shared")).json())["entries"], [])
                self.assertEqual((await (await client.get("/api/state")).json())["items"], [])
                async with client.ws_connect("/ws") as socket:
                    self.assertEqual((await socket.receive_json())["state"]["items"], [])
                self.assertEqual(self.database.stat().st_mode & 0o777, 0o600)
                self.assertEqual(self.original.parent.stat().st_mode & 0o777, 0o700)
                for path in (f"/api/items/{PRIVATE_ID}/download", f"/api/shared/files/{PRIVATE_ID}/download",
                             f"/api/v2/files/{PRIVATE_ID}/download"):
                    self.assertEqual((await client.get(path)).status, 404)
                if startup == 0:
                    self.assertEqual((await self.upload(client, b"public")).status, 201)
                    cleared = await client.post("/api/items/clear", headers=WEB, json={"confirm": True})
                    self.assertEqual(await cleared.json(), {"ok": True, "deleted": 1, "cleanupFailed": 0})
            self.assertEqual(self.archived_rows(), expected)
            self.assertEqual(self.original.read_bytes(), PRIVATE_BYTES)
            recovery = self.root / "upload_recovery" / "private"
            self.assertEqual(recovery.stat().st_mode & 0o777, 0o700)
            files = list(recovery.iterdir())
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_bytes(), b"unfinished private bytes")
            self.assertFalse(partial.exists())
            if startup == 0:
                saved_partial = files[0]
            else:
                self.assertEqual(files[0], saved_partial)

    async def test_old_private_bytes_reduce_room_for_public_text_and_files(self):
        total = len(PRIVATE_BYTES) + 7
        app = create_app(self.root, max_total_bytes=total)
        async with TestClient(TestServer(app)) as client:
            store = app[web_runtime.STORAGE]
            self.assertEqual(store.used_bytes(), len(PRIVATE_BYTES))
            self.assertEqual(store.upload_room(refresh=True), 7)
            text = {"text": "旧", "clientRequestId": "fixture-text-request"}
            self.assertEqual((await client.post("/api/shared/texts", headers=WEB, json=text)).status, 201)
            self.assertEqual((await self.upload(client, b"1234")).status, 201)
            self.assertEqual(store.upload_room(refresh=True), 0)
            health = await (await client.get("/health")).json()
            self.assertEqual((health["items"], health["usedBytes"]), (1, 4))
            rejected = await self.upload(client, b"x")
            self.assertEqual(rejected.status, 507)
            self.assertEqual((await rejected.json())["error"], "storage_limit_reached")
            more = {"text": "xy", "clientRequestId": "fixture-more-request"}
            self.assertEqual((await client.post("/api/shared/texts", headers=WEB, json=more)).status, 507)
            cleared = await client.post("/api/items/clear", headers=WEB, json={"confirm": True})
            self.assertEqual((await cleared.json())["deleted"], 1)
            self.assertEqual((await client.post("/api/shared/texts", headers=WEB, json=more)).status, 201)
            self.assertEqual(store.upload_room(refresh=True), 2)
        self.assertEqual(self.original.read_bytes(), PRIVATE_BYTES)
