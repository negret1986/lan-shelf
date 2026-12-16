from __future__ import annotations

import json
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from aiohttp import FormData, WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from app import volume, web_runtime
from app.server import create_app


class LanShareServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        volume.enroll(self.temp_dir.name, initialize=True)
        app = create_app(self.temp_dir.name, max_upload_bytes=1024, max_total_bytes=4096)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.temp_dir.cleanup()

    async def test_initial_state_and_security_headers(self) -> None:
        response = await self.client.get("/api/state")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        payload = await response.json()
        self.assertEqual(payload["note"]["content"], "")
        self.assertEqual(payload["note"]["version"], 0)
        self.assertEqual(payload["items"], [])

    async def test_page_hides_the_synced_note_and_exposes_the_public_editor(self) -> None:
        class Controls(HTMLParser):
            def __init__(self):
                super().__init__()
                self.parents = []
                self.controls = {}

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                hidden = "hidden" in attrs or any(parent[1] for parent in self.parents)
                if "id" in attrs:
                    self.controls[attrs["id"]] = (hidden, attrs)
                if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input",
                               "link", "meta", "param", "source", "track", "wbr"}:
                    self.parents.append((tag, hidden))

            def handle_endtag(self, tag):
                if self.parents and self.parents[-1][0] == tag:
                    self.parents.pop()

        page = Controls()
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        page.feed(await response.text())
        for name, hidden in (("sharedNote", True), ("publicMessage", False)):
            actual_hidden, attributes = page.controls[name]
            self.assertEqual(actual_hidden, hidden, name)
            self.assertEqual(int(attributes["maxlength"]), web_runtime.MAX_TEXT_CHARS)
        self.assertEqual(page.controls["connection"][1]["role"], "status")

    async def test_writes_require_custom_header(self) -> None:
        response = await self.client.put("/api/note", json={"content": "test", "baseVersion": 0})
        self.assertEqual(response.status, 403)

    async def test_paged_hello_advertises_the_enforced_upload_limit(self) -> None:
        async with self.client.ws_connect("/ws?snapshot=paged") as socket:
            hello = await socket.receive_json()
            self.assertEqual(hello["maxUploadBytes"], 1024)
        async with self.client.ws_connect("/ws") as socket:
            legacy = await socket.receive_json()
            self.assertEqual(set(legacy), {"type", "state", "clients"})
        for size, status in [(1024, 201), (1025, 413)]:
            form = FormData()
            form.add_field("file", b"x" * size, filename="limit.bin")
            result = await self.client.post("/api/items", data=form, headers={"X-Lan-Share": "1"})
            self.assertEqual(result.status, status)

    async def test_note_update_broadcast_and_conflict_protection(self) -> None:
        socket = await self.client.ws_connect("/ws")
        hello = await socket.receive_json()
        self.assertEqual(hello["type"], "hello")
        await socket.receive_json()  # presence

        response = await self.client.put(
            "/api/note",
            headers={"X-Lan-Share": "1"},
            json={"content": "来自 Mac", "baseVersion": 0, "sourceId": "mac"},
        )
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["note"]["version"], 1)
        message = await socket.receive_json()
        self.assertEqual(message["type"], "note_updated")
        self.assertEqual(message["note"]["content"], "来自 Mac")

        conflict = await self.client.put(
            "/api/note",
            headers={"X-Lan-Share": "1"},
            json={"content": "过期客户端", "baseVersion": 0, "sourceId": "phone"},
        )
        self.assertEqual(conflict.status, 409)
        conflict_payload = await conflict.json()
        self.assertEqual(conflict_payload["note"]["content"], "来自 Mac")
        await socket.close()

    async def test_upload_preview_download_and_delete(self) -> None:
        form = FormData()
        form.add_field("file", b"image-content", filename="截图.png", content_type="image/png")
        response = await self.client.post("/api/items", headers={"X-Lan-Share": "1"}, data=form)
        self.assertEqual(response.status, 201)
        item = (await response.json())["item"]
        self.assertEqual(item["name"], "截图.png")
        self.assertTrue(item["isImage"])
        self.assertTrue(item["available"])

        preview = await self.client.get(item["previewUrl"])
        self.assertEqual(preview.status, 200)
        self.assertEqual(preview.content_type, "image/png")
        self.assertEqual(await preview.read(), b"image-content")

        download = await self.client.get(item["downloadUrl"])
        self.assertEqual(download.status, 200)
        self.assertEqual(download.content_type, "application/octet-stream")
        self.assertIn("attachment", download.headers["Content-Disposition"])

        deleted = await self.client.delete(
            f"/api/items/{item['id']}", headers={"X-Lan-Share": "1"}
        )
        self.assertEqual(deleted.status, 200)
        state = await (await self.client.get("/api/state")).json()
        self.assertEqual(state["items"], [])

    async def test_upload_limit_leaves_no_partial_file(self) -> None:
        form = FormData()
        form.add_field("file", b"x" * 1500, filename="too-large.bin")
        response = await self.client.post("/api/items", headers={"X-Lan-Share": "1"}, data=form)
        self.assertEqual(response.status, 413)
        upload_dir = Path(self.temp_dir.name) / "uploads"
        self.assertEqual(list(upload_dir.iterdir()), [])

    async def test_non_object_json_is_rejected_without_changing_data(self) -> None:
        for body in ([], None, "text", 42):
            for method, url in ((self.client.put, "/api/note"), (self.client.post, "/api/items/clear")):
                with self.subTest(body=body, url=url):
                    response = await method(
                        url, headers={"X-Lan-Share": "1", "Content-Type": "application/json"},
                        data=json.dumps(body),
                    )
                    self.assertEqual(response.status, 400)
        state = await (await self.client.get("/api/state")).json()
        self.assertEqual(state["note"]["version"], 0)
        self.assertEqual(state["items"], [])

    async def test_clear_requires_explicit_confirmation(self) -> None:
        response = await self.client.post(
            "/api/items/clear", headers={"X-Lan-Share": "1"}, json={"confirm": False}
        )
        self.assertEqual(response.status, 400)

    async def test_restart_preserves_note_file_and_repeat_save(self) -> None:
        headers = {"X-Lan-Share": "1"}
        response = await self.client.put("/api/note", headers=headers,
                                         json={"content": "持久化验收", "baseVersion": 0})
        self.assertEqual(response.status, 200)
        note = (await response.json())["note"]
        form = FormData()
        content = b"persistent-file-fixture"
        form.add_field("file", content, filename="fixture.bin")
        response = await self.client.post("/api/items", headers=headers, data=form)
        self.assertEqual(response.status, 201)
        item = (await response.json())["item"]

        await self.client.close()
        self.client = TestClient(TestServer(create_app(self.temp_dir.name)))
        await self.client.start_server()
        state = await (await self.client.get("/api/state")).json()
        self.assertEqual(state["note"], note)
        self.assertEqual(state["items"][0]["id"], item["id"])
        self.assertEqual(await (await self.client.get(item["downloadUrl"])).read(), content)
        response = await self.client.put("/api/note", headers=headers,
                                         json={"content": note["content"], "baseVersion": note["version"]})
        self.assertEqual((await response.json())["note"], note)


if __name__ == "__main__":
    unittest.main()
