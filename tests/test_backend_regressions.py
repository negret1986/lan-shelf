from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer
from app import public_shelf, volume, volume_storage, web_runtime
from app import server as s


class BackendRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        volume.enroll(self.root, initialize=True)
        self.app = s.create_app(self.root)
        self.store = self.app[web_runtime.STORAGE]
        self.web = {'X-Lan-Share': '1'}
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def upload(self, key=None, name='回归.bin', data=b'original', path='/api/items', extra=False):
        form = FormData()
        form.add_field('file', data, filename=name, content_type='application/octet-stream')
        if extra:
            form.add_field('file', b'second', filename='second.bin')
        headers = dict(self.web)
        if key:
            headers['X-Client-File-Id'] = key
        return await self.client.post(path, headers=headers, data=form)

    async def test_failed_metadata_commit_preserves_originals_for_all_delete_routes(self):
        class FailingCommit(public_shelf.ClosingConnection):
            def __exit__(self, *args):
                if not self.total_changes:
                    return super().__exit__(*args)
                try:
                    self.rollback()
                    raise sqlite3.OperationalError('fixture commit failure')
                finally:
                    self.close()

        def failing_connection():
            db = sqlite3.connect(self.app[web_runtime.SHELF].path, factory=FailingCommit)
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            return db

        for route in ['legacy', 'shared', 'clear']:
            with self.subTest(route=route):
                item = (await (await self.upload()).json())['item']
                original = self.root / 'uploads' / item['id']
                with patch.object(self.app[web_runtime.SHELF], 'connect', side_effect=failing_connection), self.assertLogs('app.server', level='WARNING'):
                    if route == 'clear':
                        response = await self.client.post('/api/items/clear', headers=self.web, json={'confirm': True})
                    else:
                        prefix = '/api/items/' if route == 'legacy' else '/api/shared/entries/'
                        response = await self.client.delete(prefix + item['id'], headers=self.web)
                self.assertEqual(response.status, 503)
                self.assertEqual(original.read_bytes(), b'original')
                with self.app[web_runtime.SHELF].connect() as db:
                    self.assertIsNotNone(db.execute('SELECT id FROM shared_items WHERE id=?', (item['id'],)).fetchone())
                    self.assertIsNotNone(db.execute('SELECT id FROM shared_entries WHERE file_id=?', (item['id'],)).fetchone())

    async def test_cleanup_failure_keeps_bytes_after_user_confirmed_metadata_deletion(self):
        item = (await (await self.upload()).json())['item']
        original = self.app[web_runtime.SHELF].uploads / item['id']
        with patch('app.blob_store.remove_blob', side_effect=PermissionError('fixture cleanup permission failure')), self.assertLogs('app.public_shelf', level='WARNING'):
            response = await self.client.delete('/api/items/' + item['id'], headers=self.web)
        self.assertEqual(response.status, 200)
        self.assertEqual(original.read_bytes(), b'original')
        with self.app[web_runtime.SHELF].connect() as db:
            self.assertIsNone(db.execute('SELECT id FROM shared_items WHERE id=?', (item['id'],)).fetchone())

    async def test_websocket_rejects_foreign_and_null_origins_and_accepts_own_origin(self):
        for origin in ['http://attacker.invalid', 'null', str(self.client.make_url('/')) + 'path']:
            with self.subTest(origin=origin), self.assertRaises(WSServerHandshakeError) as error:
                await self.client.ws_connect('/ws', headers={'Origin': origin})
            self.assertEqual(error.exception.status, 403)
        origin = str(self.client.make_url('/')).rstrip('/')
        for headers in [{'Origin': origin}, {}]:
            socket = await self.client.ws_connect('/ws', headers=headers)
            self.assertEqual((await socket.receive_json())['type'], 'hello')
            await socket.close()

    async def test_public_database_connections_close_on_success_and_failure(self):
        captured = []
        real_connect = self.app[web_runtime.SHELF].connect
        def capture():
            connection = real_connect()
            captured.append(connection)
            return connection
        with patch.object(self.app[web_runtime.SHELF], 'connect', side_effect=capture):
            for path in ['/health', '/api/state', '/api/shared', '/api/shared/note']:
                await (await self.client.get(path)).read()
            await (await self.client.delete('/api/items/missing', headers=self.web)).read()
        for connection in captured:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute('SELECT 1')

    async def test_shared_pages_fit_actual_wire_budget_and_keep_all_long_unicode_entries(self):
        expected = []
        with self.app[web_runtime.SHELF].connect() as db:
            for character in ['汉', '汉', '汉', '汉', '汉', '汉', '😀', '\x00', '\x00']:
                entry_id = uuid.uuid4().hex
                expected.append(entry_id)
                db.execute("INSERT INTO shared_entries(id,kind,content,created_at) VALUES (?,'text',?,?)", (entry_id, character * 500_000, volume_storage.utc_now()))
        found, cursor, pages = [], None, 0
        while True:
            url = '/api/shared?limit=100' + ('&before=' + str(cursor) if cursor else '')
            raw = await (await self.client.get(url)).read()
            self.assertLessEqual(len(raw), 7 * 1024**2)
            page = json.loads(raw)
            found.extend(entry['id'] for entry in page['entries'])
            cursor = page['nextBefore']
            pages += 1
            if cursor is None:
                break
            self.assertLess(pages, 10)
        self.assertEqual(found, list(reversed(expected)))
        self.assertGreater(pages, 1)

    async def test_public_json_boundaries_return_client_errors_without_changing_note(self):
        deep = '[' * 10_000 + '0' + ']' * 10_000
        for path, method in [('/api/note', 'put'), ('/api/items/clear', 'post'), ('/api/shared/texts', 'post')]:
            for data, status in [(deep, 400), (' ' * (8 * 1024**2 + 1), 413)]:
                response = await getattr(self.client, method)(path, headers={**self.web, 'Content-Type': 'application/json'}, data=io.BytesIO(data.encode('utf-8')))
                self.assertEqual(response.status, status)
                self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        for changes in [{'content': '\ud800'}, {'sourceId': '\ud800'}, {'baseVersion': False}, {'baseVersion': -1}]:
            response = await self.client.put('/api/note', headers=self.web, json={'content': 'safe', 'baseVersion': 0, **changes})
            self.assertEqual(response.status, 400)
        note = (await (await self.client.get('/api/shared/note')).json())['note']
        self.assertEqual(note['version'], 0)
        self.assertEqual(note['content'], '')

    async def test_bad_multipart_and_multiple_public_files_leave_no_metadata_or_blobs(self):
        response = await self.client.post('/api/items', headers={**self.web, 'Content-Type': 'multipart/form-data'}, data=b'bad')
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())['error'], 'invalid_multipart')
        self.assertEqual((await self.upload(extra=True)).status, 400)
        nested = (b'--x\r\nContent-Type: multipart/mixed; boundary=y\r\nContent-Disposition: form-data; name="file"\r\n\r\n--y\r\nContent-Disposition: attachment; filename="nested.bin"\r\n\r\nbytes\r\n--y--\r\n--x--\r\n')
        response = await self.client.post('/api/items', headers={**self.web, 'Content-Type': 'multipart/form-data; boundary=x'}, data=nested)
        self.assertEqual(response.status, 400)
        self.assertEqual(list((self.root / 'uploads').iterdir()), [])
        self.assertEqual((await (await self.client.get('/api/shared')).json())['entries'], [])

    async def test_shared_error_codes_and_int64_pagination(self):
        for before in ['9223372036854775808', '999999999999999999999999']:
            response = await self.client.get('/api/shared?before=' + before)
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())['error'], 'invalid_pagination')
        self.assertEqual((await self.client.get('/api/shared?before=9223372036854775807')).status, 200)
        response = await self.client.post('/api/shared/texts', headers=self.web, json={'clientRequestId': '../bad', 'text': 'valid'})
        self.assertEqual((await response.json())['error'], 'invalid_request_id')
        key = str(uuid.uuid4())
        item = (await (await self.upload(key=key, path='/api/shared/files')).json())['file']
        conflict = await self.upload(key=key, data=b'changed', path='/api/shared/files')
        self.assertEqual(conflict.status, 409)
        self.assertEqual((await conflict.json())['error'], 'idempotency_conflict')
        await self.client.delete('/api/shared/entries/' + item['id'], headers=self.web)
        deleted = await self.upload(key=key, path='/api/shared/files')
        self.assertEqual(deleted.status, 410)
        self.assertEqual((await deleted.json())['error'], 'entry_deleted')

    async def test_legacy_state_and_websocket_retain_file_sha256(self):
        item = (await (await self.upload()).json())['item']
        state = await (await self.client.get('/api/state')).json()
        self.assertEqual(state['items'][0]['sha256'], item['sha256'])
        socket = await self.client.ws_connect('/ws')
        self.assertEqual((await socket.receive_json())['state']['items'][0]['sha256'], item['sha256'])
        await socket.close()

    async def test_default_feed_includes_largest_legal_sqlite_sequence(self):
        with self.app[web_runtime.SHELF].connect() as db:
            db.execute("INSERT INTO shared_entries(seq,id,kind,content,created_at) VALUES (?,?, 'text',?,?)", (2**63 - 1, 'last-sequence', 'retained', volume_storage.utc_now()))
        page = await (await self.client.get('/api/shared')).json()
        self.assertEqual(page['entries'][0]['id'], 'last-sequence')
        self.assertIsNone(page['nextBefore'])

    async def test_startup_preserves_public_private_orphans_and_releases_directory_lease(self):
        item = (await (await self.upload()).json())['item']
        await self.client.close()
        samples = []
        for folder in [self.root / 'uploads', self.store.uploads]:
            for name in [uuid.uuid4().hex, '.' + uuid.uuid4().hex + '.part']:
                data = b'preserved-' + name.encode()
                (folder / name).write_bytes(data)
                samples.append(data)
        self.app = s.create_app(self.root)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        recovery = self.root / 'upload_recovery'
        self.assertEqual(recovery.stat().st_mode & 0o777, 0o700)
        self.assertCountEqual([path.read_bytes() for path in recovery.rglob('*') if path.is_file()], samples)
        self.assertEqual((self.root / 'uploads' / item['id']).read_bytes(), b'original')
        duplicate = TestClient(TestServer(s.create_app(self.root)))
        try:
            with self.assertRaisesRegex(RuntimeError, 'already has a running server'):
                await duplicate.start_server()
        finally:
            await duplicate.close()
        self.assertEqual((self.root / 'uploads' / item['id']).read_bytes(), b'original')
        await self.client.close()
        self.app = s.create_app(self.root)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.assertCountEqual([path.read_bytes() for path in recovery.rglob('*') if path.is_file()], samples)

    async def test_startup_recovery_failure_releases_lease_and_keeps_unmoved_bytes(self):
        await self.client.close()
        orphan = self.root / 'uploads' / uuid.uuid4().hex
        orphan.write_bytes(b'fault-scene')
        failed = TestClient(TestServer(s.create_app(self.root)))
        try:
            with patch('app.volume_storage.os.rename', side_effect=OSError('fixture recovery failed')):
                with self.assertRaises(OSError):
                    await failed.start_server()
        finally:
            await failed.close()
        self.assertEqual(orphan.read_bytes(), b'fault-scene')
        self.app = s.create_app(self.root)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        saved = [path.read_bytes() for path in (self.root / 'upload_recovery').rglob('*') if path.is_file()]
        self.assertEqual(saved, [b'fault-scene'])

    async def test_recovery_refuses_symlink_destination_without_moving_bytes(self):
        await self.client.close()
        orphan = self.root / 'uploads' / uuid.uuid4().hex
        orphan.write_bytes(b'kept-on-data-volume')
        outside = self.root / 'outside'
        outside.mkdir(mode=0o755)
        (self.root / 'upload_recovery').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, 'Unsafe data directory'):
            s.create_app(self.root)
        self.assertEqual(orphan.read_bytes(), b'kept-on-data-volume')
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(outside.stat().st_mode & 0o777, 0o755)

    async def test_public_notification_timeout_does_not_delay_other_sockets(self):
        delivered = asyncio.Event()
        class Slow:
            closed = False
            async def send_str(self, value):
                await asyncio.sleep(10)
        class Fast:
            closed = False
            async def send_str(self, value):
                delivered.set()
        slow, fast = Slow(), Fast()
        self.app[web_runtime.CLIENTS].update({slow, fast})
        with patch('app.web_runtime.NOTIFY_TIMEOUT', 0.05), self.assertLogs('app.web_runtime', level='WARNING'):
            task = asyncio.create_task(web_runtime.broadcast(self.app, {'type': 'changed'}))
            await asyncio.wait_for(delivered.wait(), timeout=0.02)
            await task
        self.assertNotIn(slow, self.app[web_runtime.CLIENTS])
        self.app[web_runtime.CLIENTS].clear()


if __name__ == '__main__':
    unittest.main()
