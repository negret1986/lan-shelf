"""Fail-closed startup and attachment containment using disposable data only."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from app import attachment_http, blob_store, server, volume, web_runtime


class VolumeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.identity = "isolated-store"

    def rejected_start(self, root):
        env = dict(os.environ, DATA_DIR=str(root), LAN_SHARE_VOLUME_ID=self.identity,
                   LAN_SHARE_BIND_HOST="127.0.0.1", PORT="0")
        result = subprocess.run([sys.executable, "-B", "-m", "app.server"],
                                env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Data volume rejected before startup", result.stderr)

    def test_missing_empty_and_unrelated_marked_directory_refused(self):
        missing = self.base / "absent"
        self.rejected_start(missing)
        self.assertFalse(missing.exists())
        empty = self.base / "empty"
        empty.mkdir()
        self.rejected_start(empty)
        self.assertEqual(list(empty.iterdir()), [])
        other = self.base / "other"
        volume.enroll(other, "different-store", initialize=True)
        snapshot = {p.name: p.read_bytes() for p in other.iterdir() if p.is_file()}
        self.rejected_start(other)
        self.assertEqual({p.name: p.read_bytes() for p in other.iterdir() if p.is_file()}, snapshot)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            volume.enroll(other, self.identity)
        with self.assertRaisesRegex(ValueError, "empty directory"):
            volume.enroll(other, self.identity, initialize=True)

    def test_marker_cannot_replace_either_database(self):
        root = self.base / "enrolled"
        volume.enroll(root, self.identity, initialize=True)
        for name in volume.DATABASES:
            with self.subTest(name=name):
                db = root / name
                saved = self.base / name
                db.rename(saved)
                self.rejected_start(root)
                self.assertFalse(db.exists())
                with sqlite3.connect(db) as wrong:
                    wrong.execute("CREATE TABLE unrelated(value INTEGER)")
                self.rejected_start(root)
                db.unlink()
                saved.rename(db)
        volume.check_volume(root, self.identity)

    def test_explicit_adoption_preserves_legacy_data(self):
        root = self.base / "existing"
        volume.enroll(root, self.identity, initialize=True)
        (root / volume.MARKER).unlink()
        with sqlite3.connect(root / "lan-share.sqlite3") as db:
            db.execute("UPDATE shared_note SET content='历史文字',version=7")
        original = root / "uploads" / "原件.bin"
        original.write_bytes(b"original")
        self.rejected_start(root)
        volume.enroll(root, self.identity)
        volume.enroll(root, self.identity)
        volume.check_volume(root, self.identity)
        self.assertEqual(original.read_bytes(), b"original")
        with sqlite3.connect(root / "lan-share.sqlite3") as db:
            self.assertEqual(db.execute("SELECT content,version FROM shared_note").fetchone(), ("历史文字", 7))

    def test_linked_attachment_directory_refused_before_initialization(self):
        root = self.base / "linked"
        volume.enroll(root, self.identity, initialize=True)
        outside = self.base / "unrelated"
        outside.mkdir(mode=0o750)
        mode = outside.stat().st_mode
        (root / "device_uploads").rmdir()
        (root / "device_uploads").symlink_to(outside, target_is_directory=True)
        self.rejected_start(root)
        self.assertEqual(outside.stat().st_mode, mode)
        self.assertEqual(list(outside.iterdir()), [])


class RestoredAttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "data"
        volume.enroll(self.root, initialize=True)
        self.app = server.create_app(self.root)
        self.client = TestClient(TestServer(self.app, host="127.0.0.1"))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()
        self.directory = self.root / "uploads"
        self.headers = {"X-Lan-Share": "1"}
        self.outside = self.base / "kept.bin"
        self.outside.write_bytes(b"must stay outside")

    async def upload(self, key=None):
        data = FormData()
        data.add_field("file", b"public original", filename="original.png", content_type="image/png")
        response = await self.client.post("/api/shared/files", data=data,
            headers={**self.headers, "X-Client-File-Id": key or uuid.uuid4().hex})
        return response

    async def test_untrusted_restored_names_are_unavailable_and_preserved_for_review(self):
        response = await self.upload()
        self.assertEqual(response.status, 201)
        item = (await response.json())["file"]
        second = (await (await self.upload()).json())["file"]
        original = self.directory / item["id"]
        link = self.directory / "linked.bin"
        link.symlink_to(self.outside)
        hardlink = self.directory / "hardlinked.bin"
        os.link(self.outside, hardlink)
        for name in (str(self.outside), os.path.relpath(self.outside, self.directory), link.name, hardlink.name):
            with self.subTest(name=name):
                with self.app[web_runtime.SHELF].connect() as db:
                    db.execute("UPDATE shared_items SET stored_name=? WHERE id=?", (name, item["id"]))
                page = await (await self.client.get("/api/shared")).json()
                entry = next(e for e in page["entries"] if e["id"] == item["id"])
                self.assertFalse(entry["available"])
                self.assertIsNone(entry["downloadUrl"])
                self.assertIsNone(entry["previewUrl"])
                for url in (item["downloadUrl"], item["previewUrl"], "/api/shared/files/"+item["id"]+"/download"):
                    r = await self.client.get(url)
                    self.assertEqual(r.status, 410)
                    self.assertNotIn(self.outside.read_bytes(), await r.read())
                for prefix in ("/api/items/", "/api/shared/entries/"):
                    self.assertEqual((await self.client.delete(prefix + item["id"], headers=self.headers)).status, 409)
                clear = await self.client.post("/api/items/clear", headers=self.headers, json={"confirm": True})
                self.assertEqual(clear.status, 409)
                with self.app[web_runtime.SHELF].connect() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM shared_items").fetchone()[0], 2)
                self.assertTrue(link.is_symlink())
                self.assertEqual(original.read_bytes(), b"public original")
                self.assertEqual((self.directory/second["id"]).read_bytes(), b"public original")
                self.assertEqual(self.outside.read_bytes(), b"must stay outside")

    async def test_retry_cannot_confirm_an_external_copy_with_identical_content(self):
        key = uuid.uuid4().hex
        item = (await (await self.upload(key)).json())["file"]
        original = self.directory / item["id"]
        original.replace(self.outside)
        original.symlink_to(self.outside)
        retry = await self.upload(key)
        self.assertEqual(retry.status, 410)
        self.assertEqual((await retry.json())["error"], "file_unavailable")
        self.assertEqual(self.outside.read_bytes(), b"public original")

    async def test_redirected_upload_directory_will_not_accept_a_new_file(self):
        holding = self.base / "unrelated"
        holding.mkdir()
        self.directory.rename(self.root / "saved-uploads")
        self.directory.symlink_to(holding, target_is_directory=True)
        response = await self.upload()
        self.assertGreaterEqual(response.status, 400)
        self.assertEqual(list(holding.iterdir()), [])
        with self.app[web_runtime.SHELF].connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM shared_items").fetchone()[0], 0)

    async def test_legacy_name_ranges_conditional_requests_and_delete(self):
        item = (await (await self.upload()).json())["file"]
        legacy = "原件 01.旧版"
        (self.directory / item["id"]).rename(self.directory / legacy)
        with self.app[web_runtime.SHELF].connect() as db:
            db.execute("UPDATE shared_items SET stored_name=? WHERE id=?", (legacy, item["id"]))
        head = await self.client.head(item["downloadUrl"])
        self.assertEqual(head.status, 200)
        self.assertEqual(head.headers["Content-Length"], str(len(b"public original")))
        sliced = await self.client.get(item["downloadUrl"], headers={"Range": "bytes=1-3"})
        self.assertEqual(sliced.status, 206)
        self.assertEqual(await sliced.read(), b"ubl")
        unchanged = await self.client.get(item["downloadUrl"], headers={"If-None-Match": head.headers["ETag"]})
        self.assertEqual(unchanged.status, 304)
        self.assertEqual((await self.client.delete("/api/items/"+item["id"], headers=self.headers)).status, 200)
        self.assertFalse((self.directory/legacy).exists())

    async def test_response_uses_already_open_inode_if_leaf_changes_before_send(self):
        item = (await (await self.upload()).json())["file"]
        original = self.directory / item["id"]
        make_response = attachment_http.attachment_response
        def select_then_replace(directory, name):
            response = make_response(directory, name)
            original.rename(self.directory / "renamed.bin")
            original.symlink_to(self.outside)
            return response
        with patch.object(attachment_http, "attachment_response", select_then_replace):
            r = await self.client.get(item["downloadUrl"])
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), b"public original")

    def test_filename_contract_excludes_separators_and_special_entries(self):
        for name in (None, "", ".", "..", "相册/照片", r"相册\照片", "旧\x00名"):
            with self.subTest(name=name), self.assertRaises(blob_store.UnsafeBlob):
                blob_store.check_name(name)
        blob_store.check_name("旧照片 01.png")

    def test_rotated_directory_cannot_publish_an_inflight_file(self):
        with blob_store.attachment_directory(self.directory) as fd:
            with blob_store.create_partial(fd, "fixture.part") as target:
                target.write(b"pending")
            holding = self.base / "previous-directory"
            self.directory.rename(holding)
            self.directory.mkdir()
            with self.assertRaises(OSError):
                blob_store.publish(self.directory, fd, "fixture.part", "fixture.bin")
            blob_store.remove_blob(fd, "fixture.part")
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertEqual(list(holding.iterdir()), [])
