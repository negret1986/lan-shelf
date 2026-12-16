"""Storage contracts for the web-only server. All files and listeners are local fixtures."""
import asyncio
from contextlib import closing
import errno
import hashlib
import io
import os
from pathlib import Path
import stat
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from app import attachment_http, blob_store, server, volume, web_files, web_runtime


MiB = 1024 * 1024


class WebStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        volume.enroll(self.root, initialize=True)
        self.uploads = self.root / "uploads"
        await self.start_client()

    async def start_client(self):
        self.app = server.create_app(
            self.root, max_total_bytes=2 * MiB, max_upload_bytes=4 * MiB
        )
        self.client = TestClient(TestServer(self.app, host="127.0.0.1"))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def upload(self, data, *, key=None, name="fixture.bin", size_hint=None):
        form = FormData()
        if isinstance(data, bytes):
            data = io.BytesIO(data)
        form.add_field("file", data, filename=name, content_type="application/octet-stream")
        headers = {"X-Lan-Share": "1", "X-Client-File-Id": key or uuid.uuid4().hex}
        if size_hint is not None:
            headers["X-File-Size"] = str(size_hint)
        return await self.client.post("/api/shared/files", headers=headers, data=form)

    def assert_records(self, count, *, texts=0):
        with self.app[web_runtime.SHELF].connect() as db:
            for table, expected in (("shared_items", count), ("shared_entries", count + texts),
                                    ("shared_requests", count + texts)):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], expected, table)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(len(list(self.uploads.iterdir())), count)
        self.assertEqual(list(self.uploads.glob("*.part")), [])

    async def test_folder_names_are_only_display_names(self):
        for name, expected in [
            ("../文稿.txt", "文稿.txt"),
            (r"相册\旧照\照片.jpg", "照片.jpg"),
            ("相册／旧照／照片.jpg", "照片.jpg"),
            ("%2E%2E%2F文稿.txt", "文稿.txt"),
            ("..", "未命名文件"),
        ]:
            with self.subTest(name=name):
                self.assertEqual(attachment_http.clean_filename(name), expected)

        stored_names = []
        for folder in ("相册", "收藏"):
            raw = folder.encode()
            response = await self.upload(raw, name=f"{folder}/照片.jpg")
            self.assertEqual(response.status, 201)
            item = (await response.json())["file"]
            self.assertEqual(item["name"], "照片.jpg")
            with self.app[web_runtime.SHELF].connect() as db:
                stored = db.execute("SELECT stored_name FROM shared_items WHERE id=?", (item["id"],)).fetchone()[0]
            self.assertRegex(stored, r"^[0-9a-f]{32}$")
            stored_names.append(stored)
            download = await self.client.get(item["downloadUrl"])
            self.assertEqual(download.status, 200)
            self.assertEqual(await download.read(), raw)
        self.assertEqual(set(stored_names), {p.name for p in self.uploads.iterdir()})
        self.assertEqual(len(set(stored_names)), 2)

    async def test_interrupted_stream_cleans_up_and_can_retry(self):
        key = uuid.uuid4().hex
        prefix = b"p" * (MiB // 2)
        hold = asyncio.Event()

        async def paused_file():
            yield prefix
            await hold.wait()
            yield b"tail"

        async def wait_for_partial(writing):
            async with asyncio.timeout(5):
                while True:
                    sizes = [path.stat().st_size for path in self.uploads.glob("*.part")]
                    if (writing and any(sizes)) or (not writing and not sizes):
                        return
                    await asyncio.sleep(0.01)

        sending = asyncio.create_task(self.upload(paused_file(), key=key))
        try:
            await wait_for_partial(writing=True)
        finally:
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
            hold.set()
        await wait_for_partial(writing=False)
        self.assert_records(0)
        response = await self.upload(prefix + b"tail", key=key)
        self.assertEqual(response.status, 201)
        item = (await response.json())["file"]
        self.assertEqual(await (await self.client.get(item["downloadUrl"])).read(), prefix + b"tail")
        self.assert_records(1)

    async def test_no_space_syncing_file_or_directory_preserves_previous_upload(self):
        original = (await (await self.upload(b"keep")).json())["file"]
        real_fsync = os.fsync
        for fail_on_directory in (False, True):
            with self.subTest(directory=fail_on_directory):
                def sync(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode) == fail_on_directory:
                        raise OSError(errno.ENOSPC, "fixture volume full")
                    return real_fsync(fd)

                with patch.object(web_files.os, "fsync", side_effect=sync), self.assertLogs("app.server", "WARNING"):
                    response = await self.upload(b"uncommitted")
                self.assertEqual(response.status, 507)
                self.assertEqual((await response.json())["error"], "storage_unavailable")
                self.assert_records(1)
                self.assertEqual(await (await self.client.get(original["downloadUrl"])).read(), b"keep")

    async def test_sqlite_full_after_rename_rolls_back_file_and_history(self):
        original = (await (await self.upload(b"keep")).json())["file"]
        with self.app[web_runtime.SHELF].connect() as db:
            db.executescript("""
                CREATE TABLE fixture_space(bytes BLOB);
                CREATE TRIGGER fixture_fill BEFORE INSERT ON shared_entries BEGIN
                    INSERT INTO fixture_space VALUES (zeroblob(1048576));
                END;
            """)
        real_connect = self.app[web_runtime.SHELF].connect

        def fixed_size_db():
            db = real_connect()
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={pages}")
            return db

        key = uuid.uuid4().hex
        with patch.object(self.app[web_runtime.SHELF], "connect", side_effect=fixed_size_db), self.assertLogs("app.server", "WARNING"):
            response = await self.upload(b"new", key=key)
        self.assertEqual(response.status, 503)
        self.assertEqual((await response.json())["error"], "storage_unavailable")
        self.assert_records(1)
        self.assertEqual(await (await self.client.get(original["downloadUrl"])).read(), b"keep")
        with real_connect() as db:
            db.execute("DROP TRIGGER fixture_fill")
        self.assertEqual((await self.upload(b"new", key=key)).status, 201)
        self.assert_records(2)

    async def test_concurrent_public_retries_publish_one_original(self):
        key = uuid.uuid4().hex
        data = b"r" * (2 * MiB)
        responses = await asyncio.gather(self.upload(data, key=key), self.upload(data, key=key))
        self.assertCountEqual([r.status for r in responses], [200, 201])
        items = [(await r.json())["file"] for r in responses]
        self.assertEqual(items[0], items[1])
        self.assertEqual(items[0]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(await (await self.client.get(items[0]["downloadUrl"])).read(), data)
        self.assert_records(1)

    async def test_concurrent_public_files_cannot_overcommit_final_quota(self):
        data = b"q" * (MiB + 1)
        responses = await asyncio.gather(self.upload(data), self.upload(data))
        self.assertCountEqual([r.status for r in responses], [201, 507])
        denied = next(r for r in responses if r.status == 507)
        self.assertEqual((await denied.json())["error"], "storage_limit_reached")
        self.assert_records(1)
        health = await (await self.client.get("/health")).json()
        self.assertEqual(health["usedBytes"], len(data))

    async def test_retry_at_full_quota_can_confirm_existing_file(self):
        data = b"a" * (2 * MiB)
        key = uuid.uuid4().hex
        first = await self.upload(data, key=key)
        self.assertEqual(first.status, 201)
        with patch("app.blob_store.create_partial", side_effect=AssertionError("retry staged a second copy")):
            retry = await self.upload(data, key=key)
        self.assertEqual(retry.status, 200)
        self.assertEqual((await first.json())["file"], (await retry.json())["file"])
        self.assert_records(1)

    async def test_full_quota_rejects_new_file_before_reading_multipart(self):
        self.assertEqual((await self.upload(b"a" * (2 * MiB))).status, 201)
        with patch.object(web_files.web.Request, "multipart", side_effect=AssertionError("body read")):
            response = await self.upload(b"b" * (MiB // 4))
        self.assertEqual(response.status, 507)
        self.assertEqual((await response.json())["error"], "storage_limit_reached")
        self.assert_records(1)

    async def test_partial_capacity_checks_hint_and_actual_file_bytes(self):
        self.assertEqual((await self.upload(b"a" * (2 * MiB - 2))).status, 201)
        with patch.object(web_files.web.Request, "multipart", side_effect=AssertionError("body read")):
            response = await self.upload(b"123", size_hint=3)
        self.assertEqual(response.status, 507)
        for hint in (None, 1):
            with self.subTest(hint=hint):
                response = await self.upload(b"123", size_hint=hint)
                self.assertEqual(response.status, 507)
                self.assertEqual((await response.json())["error"], "storage_limit_reached")
                self.assert_records(1)
        self.assertEqual((await self.upload(b"12", size_hint=2)).status, 201)
        self.assert_records(2)

    async def test_disk_reserve_is_enforced_before_start_and_during_write(self):
        low = SimpleNamespace(free=web_files.UPLOAD_DISK_RESERVE)
        ample = SimpleNamespace(free=web_files.UPLOAD_DISK_RESERVE + MiB)
        key = uuid.uuid4().hex
        for samples in ([low], [ample, low]):
            with self.subTest(samples=samples), patch.object(web_files.shutil, "disk_usage", side_effect=samples):
                response = await self.upload(b"original", key=key)
                self.assertEqual(response.status, 507)
                self.assertEqual((await response.json())["error"], "disk_space_low")
                self.assert_records(0)
        self.assertEqual((await self.upload(b"original", key=key)).status, 201)

    async def test_inflight_bytes_protect_other_writes_and_release_on_cancel(self):
        hold = asyncio.Event()
        async def paused():
            yield b"x" * (7 * MiB // 4)
            await hold.wait()

        task = asyncio.create_task(self.upload(paused()))
        try:
            async with asyncio.timeout(5):
                while not any(p.stat().st_size >= 5 * MiB // 3 for p in self.uploads.glob("*.part")):
                    await asyncio.sleep(0.01)
            response = await self.upload(b"y" * MiB, size_hint=MiB)
            self.assertEqual(response.status, 507)
            response = await self.client.post("/api/shared/texts", headers={"X-Lan-Share": "1"},
                json={"clientRequestId": uuid.uuid4().hex, "text": "t" * 400_000})
            self.assertEqual(response.status, 507)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            hold.set()
        async with asyncio.timeout(5):
            while list(self.uploads.glob("*.part")):
                await asyncio.sleep(0.01)
        self.assertEqual((await self.upload(b"z" * (2 * MiB))).status, 201)
        self.assert_records(1)

    async def test_crash_after_rename_keeps_committed_data_and_recovers_only_orphan(self):
        kept = (await (await self.upload(b"old")).json())["file"]
        headers = {"X-Lan-Share": "1"}
        text_response = await self.client.post("/api/shared/texts", headers=headers,
            json={"clientRequestId": uuid.uuid4().hex, "text": "保留已发布的文字"})
        self.assertEqual(text_response.status, 201)
        entry = (await text_response.json())["entry"]
        note_response = await self.client.put("/api/shared/note", headers=headers,
            json={"content": "保留便签版本", "baseVersion": 0})
        self.assertEqual(note_response.status, 200)
        note = (await note_response.json())["note"]
        await self.client.close()
        # Exit the child inside the uncommitted public transaction. OS cleanup closes the
        # real SQLite handles and lease without running application finally blocks.
        child = """
import asyncio, os, sys
from unittest.mock import patch
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from app.server import create_app

async def crash():
    app = create_app(sys.argv[1])
    async with TestClient(TestServer(app, host="127.0.0.1")) as client:
        form = FormData()
        form.add_field("file", b"in flight", filename="fixture.bin", content_type="application/octet-stream")
        with patch("app.public_shelf.remember_file", side_effect=lambda *args: os._exit(73)):
            await client.post("/api/shared/files", data=form,
                              headers={"X-Lan-Share":"1", "X-Client-File-Id":sys.argv[2]})
asyncio.run(crash())
"""
        key = uuid.uuid4().hex
        result = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-B", "-c", child, str(self.root), key],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 73, result.stderr.decode())
        await self.start_client()
        self.assert_records(1, texts=1)
        with self.app[web_runtime.SHELF].connect() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        page = await (await self.client.get("/api/shared")).json()
        self.assertEqual(page["entries"][0], entry)
        self.assertEqual((await (await self.client.get("/api/shared/note")).json())["note"], note)
        self.assertEqual(await (await self.client.get(kept["downloadUrl"])).read(), b"old")
        self.assertEqual([p.read_bytes() for p in (self.root / "upload_recovery/public").iterdir()], [b"in flight"])
        self.assertEqual((await self.upload(b"in flight", key=key)).status, 201)
        self.assertEqual((await self.upload(b"in flight", key=key)).status, 200)
        self.assert_records(2, texts=1)

    async def test_literal_search_keeps_file_and_text_cursor_stable_during_insert(self):
        query = "50%_"

        async def post_text(value):
            response = await self.client.post(
                "/api/shared/texts", headers={"X-Lan-Share": "1"},
                json={"clientRequestId": uuid.uuid4().hex, "text": value},
            )
            self.assertEqual(response.status, 201)
            return (await response.json())["entry"]["id"]

        older = await post_text("文字 50%_")
        await post_text("文字 500x")
        file = (await (await self.upload(b"report", name="50%_报告.txt")).json())["file"]
        params = {"q": query, "limit": "1"}
        first = await (await self.client.get("/api/shared", params=params)).json()
        self.assertEqual([entry["id"] for entry in first["entries"]], [file["id"]])
        await post_text("新文字 50%_")
        second = await (await self.client.get("/api/shared", params={**params, "before": first["nextBefore"]})).json()
        self.assertEqual([entry["id"] for entry in second["entries"]], [older])
        self.assertIsNone(second["nextBefore"])

    async def test_first_page_work_stays_bounded_as_history_grows(self):
        # Count SQLite instructions on the actual feed query in batches of 100.
        # This protects ordinary browsing without assuming a particular CPU speed.
        real_connect = self.app[web_runtime.SHELF].connect
        operations = []
        for start, stop in ((0, 256), (256, 4096)):
            with real_connect() as db:
                db.executemany(
                    "INSERT INTO shared_entries(id,kind,content,created_at) VALUES (?,'text','内容',?)",
                    ((str(i), "2026-01-01") for i in range(start, stop)),
                )
            batches = 0

            def count_batch():
                nonlocal batches
                batches += 1
                return 0

            def measured_connect():
                db = real_connect()
                db.set_progress_handler(count_batch, 100)
                return db

            with patch.object(self.app[web_runtime.SHELF], "connect", side_effect=measured_connect):
                page = await (await self.client.get("/api/shared")).json()
            self.assertEqual([entry["id"] for entry in page["entries"]],
                             [str(i) for i in range(stop - 1, stop - 51, -1)])
            operations.append(batches)
        self.assertGreater(operations[0], 0)
        self.assertLessEqual(operations[1], operations[0] * 2)

    async def test_missing_deletes_and_health_return_while_writers_hold_both_locks(self):
        item = (await (await self.upload(b"removed")).json())["file"]
        headers = {"X-Lan-Share": "1"}
        entry_url = "/api/shared/entries/" + item["id"]
        self.assertEqual((await self.client.delete(entry_url, headers=headers)).status, 200)

        with self.app[web_runtime.SHELF].connect() as writer:
            writer.execute("BEGIN IMMEDIATE")
            async with self.app[web_runtime.WRITE_LOCK], asyncio.timeout(3):
                retry, missing_file, health = await asyncio.gather(
                    self.client.delete(entry_url, headers=headers),
                    self.client.delete("/api/items/" + item["id"], headers=headers),
                    self.client.get("/health"),
                )
                self.assertEqual(retry.status, 200)
                self.assertEqual(await retry.json(), {"ok": True, "cleanupFailed": 0})
                self.assertEqual(missing_file.status, 404)
                self.assertEqual(health.status, 200)
                self.assertEqual((await health.json())["items"], 0)

    async def test_pending_delete_allows_health_and_rechecks_original_after_writer_commits(self):
        item = (await (await self.upload(b"original mapping")).json())["file"]
        replacement = self.uploads / uuid.uuid4().hex
        replacement.write_bytes((self.uploads / item["id"]).read_bytes())
        shelf = self.app[web_runtime.SHELF]
        connect = shelf.connect
        loop = asyncio.get_running_loop()
        attempted_write = asyncio.Event()

        def trace(sql):
            if sql == "BEGIN IMMEDIATE":
                loop.call_soon_threadsafe(attempted_write.set)

        def traced_connect():
            db = connect()
            db.set_trace_callback(trace)
            return db

        async with asyncio.TaskGroup() as requests:
            with connect() as writer, patch.object(shelf, "connect", traced_connect):
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE shared_items SET stored_name=? WHERE id=?", (replacement.name, item["id"]))
                deletion = requests.create_task(self.client.delete(
                    "/api/shared/entries/" + item["id"], headers={"X-Lan-Share": "1"}))
                async with asyncio.timeout(3):
                    await attempted_write.wait()
                    health = await self.client.get("/health")
                    self.assertEqual(health.status, 200)
                    self.assertEqual((await health.json())["items"], 1)
                    self.assertFalse(deletion.done())
            # The writer committed the new mapping before the waiting deletion could acquire the lock.
        response = deletion.result()
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": True, "cleanupFailed": 0})
        self.assertFalse(replacement.exists())
        self.assertEqual((self.uploads / item["id"]).read_bytes(), b"original mapping")
        self.assertEqual((await self.client.get(item["downloadUrl"])).status, 404)

    async def test_clear_holds_write_transaction_from_selection_through_metadata_deletion(self):
        await self.upload(b"one original")
        shelf = self.app[web_runtime.SHELF]
        inspect = blob_store.inspect_blob
        attempts = []

        def inspect_with_competing_writer(fd, name):
            with closing(sqlite3.connect(shelf.path, timeout=0)) as other_writer:
                try:
                    other_writer.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as error:
                    attempts.append(error.sqlite_errorcode)
                else:
                    attempts.append(sqlite3.SQLITE_OK)
                    other_writer.rollback()
            return inspect(fd, name)

        with patch.object(blob_store, "inspect_blob", side_effect=inspect_with_competing_writer):
            result = await self.client.post("/api/items/clear", headers={"X-Lan-Share": "1"},
                                            json={"confirm": True})
        self.assertEqual(await result.json(), {"ok": True, "deleted": 1, "cleanupFailed": 0})
        # Admission sees the write lock; the subsequent physical unlink runs after commit.
        self.assertEqual(attempts, [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_OK])

    async def test_single_delete_warns_if_original_could_not_be_removed(self):
        for prefix in ("/api/items/", "/api/shared/entries/"):
            with self.subTest(route=prefix):
                original = (await (await self.upload(b"keep for recovery")).json())["file"]
                blob = self.uploads / original["id"]
                with patch("app.blob_store.remove_blob", side_effect=PermissionError("fixture file in use")), self.assertLogs("app.public_shelf", "WARNING"):
                    response = await self.client.delete(prefix + original["id"], headers={"X-Lan-Share": "1"})
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.json(), {"ok": True, "cleanupFailed": 1})
                self.assertEqual(blob.read_bytes(), b"keep for recovery")
                self.assertEqual((await self.client.get(original["downloadUrl"])).status, 404)
                self.assertEqual((await (await self.client.get("/api/shared")).json())["entries"], [])
        await self.client.close()
        await self.start_client()
        recovered = list((self.root / "upload_recovery/public").iterdir())
        self.assertEqual([p.read_bytes() for p in recovered], [b"keep for recovery"] * 2)

    async def test_retry_after_restore_reports_missing_original_and_preserves_history(self):
        key = uuid.uuid4().hex
        original = (await (await self.upload(b"restored", key=key)).json())["file"]
        await self.client.close()
        (self.uploads / original["id"]).rename(self.root / "omitted-from-restore.bin")
        await self.start_client()
        response = await self.upload(b"restored", key=key)
        self.assertEqual(response.status, 410)
        self.assertEqual(await response.json(), {"error": "file_unavailable"})
        self.assertEqual((await self.client.get(original["downloadUrl"])).status, 410)
        page = await (await self.client.get("/api/shared")).json()
        self.assertEqual([entry["id"] for entry in page["entries"]], [original["id"]])
        self.assertFalse(page["entries"][0]["available"])
        (self.uploads / original["id"]).write_bytes(b"changed!")
        damaged = await self.upload(b"restored", key=key)
        self.assertEqual(damaged.status, 410)
        self.assertEqual(await damaged.json(), {"error": "file_unavailable"})
        (self.root / "omitted-from-restore.bin").rename(self.uploads / original["id"])
        retry = await self.upload(b"restored", key=key)
        self.assertEqual(retry.status, 200)
        self.assertEqual((await retry.json())["file"], original)
        self.assertEqual(await (await self.client.get(original["downloadUrl"])).read(), b"restored")
        self.assert_records(1)
