"""Exercise the history query, quota accounting, and paged web handshake locally."""
import asyncio
import statistics
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from app import history_search, public_shelf, server, volume, web_runtime


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        volume.enroll(self.root, initialize=True)
        self.app = server.create_app(self.root)
        self.client = TestClient(TestServer(self.app, host="127.0.0.1"))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    def texts(self, values):
        with self.app[web_runtime.SHELF].connect() as db:
            db.executemany("INSERT INTO shared_entries(id,kind,content,created_at) VALUES (?,'text',?,'date')", values)

    async def ids(self, query):
        response = await self.client.get("/api/shared", params={"q":query})
        self.assertEqual(response.status, 200)
        return [r["id"] for r in (await response.json())["entries"]]

    async def test_short_and_literal_queries_match_original_substring_semantics(self):
        samples = ['广Aß中文', '中', 'AbＣ', 'ß', 'ẞ', '中文\0尾部',
                   '斜\\线%_和 "引号"', '" OR *', '😀尾', 'xABC', '前缀AB']
        self.texts((str(i), text) for i, text in enumerate(samples))
        queries = set(samples)
        for sample in samples:
            for i in range(len(sample)):
                for length in (1, 2, 3, 4):
                    queries.add(sample[i:i+length])
        for query in sorted(queries | {'abc', 'AB', '缺席', '无命中记录'}):
            with self.subTest(query=query):
                literal = query.strip().replace('\\','\\\\').replace('%','\\%').replace('_','\\_')
                with self.app[web_runtime.SHELF].connect() as db:
                    expected = [r[0] for r in db.execute(
                        "SELECT id FROM shared_entries WHERE content LIKE ? ESCAPE '\\' ORDER BY seq DESC",
                        ('%'+literal+'%',))]
                self.assertEqual(await self.ids(query), expected)

    async def test_search_tracks_commits_rollbacks_renames_and_delete(self):
        self.texts([('old','首次记录')])
        with self.app[web_runtime.SHELF].connect() as db:
            db.execute("INSERT INTO shared_items(id,original_name,stored_name,mime_type,size,created_at) VALUES ('f','旧文件','f','text/plain',3,'date')")
            public_shelf.remember_file(db, 'f', 'date')
        with self.app[web_runtime.SHELF].connect() as db:
            db.execute("UPDATE shared_entries SET content='短文本' WHERE id='old'")
            db.execute("UPDATE shared_items SET original_name='新文件' WHERE id='f'")
        with self.app[web_runtime.SHELF].connect() as db:
            db.execute("DELETE FROM shared_items WHERE id='f'")
            db.execute("UPDATE shared_entries SET content='临时内容' WHERE id='old'")
            db.rollback()
        self.assertEqual(await self.ids('旧文件'), [])
        self.assertEqual(await self.ids('新文件'), ['f'])
        self.assertEqual(await self.ids('文本'), ['old'])
        self.assertEqual(await self.ids('临时'), [])
        self.assertEqual(self.app[web_runtime.STORAGE].public_used_bytes(), 3+len('短文本'.encode()))
        with self.app[web_runtime.SHELF].connect() as db:
            db.execute("DELETE FROM shared_items WHERE id='f'")
            db.execute("DELETE FROM shared_entries WHERE id='old'")
        self.assertEqual(await self.ids('文件'), [])
        self.assertEqual(self.app[web_runtime.STORAGE].public_used_bytes(), 0)

    async def measured_ids(self, query):
        shelf = self.app[web_runtime.SHELF]
        connect = shelf.connect
        batches = 0

        def step():
            nonlocal batches
            batches += 1
            return 0

        def instrument():
            db = connect()
            db.set_progress_handler(step, 10)
            return db

        with patch.object(shelf, "connect", side_effect=instrument):
            ids = await self.ids(query)
        self.assertGreater(batches, 0)
        return ids, batches

    async def test_indexed_misses_stay_bounded_as_history_grows(self):
        work = {}
        for start, stop in ((0, 256), (256, 8192)):
            self.texts((str(i), '共享历史记录'+str(i)) for i in range(start, stop))
            for query in ('未匹配目标', '缺席', '空'):
                ids, batches = await self.measured_ids(query)
                self.assertEqual(ids, [])
                if start:
                    self.assertLessEqual(batches, work[query]*2+10)
                work[query] = batches

    async def test_template_search_cost_and_old_file_and_text_matches(self):
        def title(number):
            return f"历史归档单-{number}-交接内容已经复核-备份材料"

        shelf = self.app[web_runtime.SHELF]
        with shelf.connect() as db:
            db.execute("INSERT INTO shared_items(id,original_name,stored_name,mime_type,size,created_at) "
                       "VALUES ('file',?,'old','text/plain',0,'date')", (title("T15") + ".txt",))
            public_shelf.remember_file(db, "file", "date")
        self.texts([("text", title("t15"))])
        self.texts((f"old-{i}", title("R13")) for i in range(12))
        expected = {"T15": ["text", "file"], "N09": [], "R13": [f"old-{i}" for i in reversed(range(12))]}
        small = {}
        for start, stop in ((0, 256), (256, 8192)):
            self.texts((str(i), title("F28") + str(i)) for i in range(start, stop))
            for number, ids in expected.items():
                with self.subTest(number=number, rows=stop):
                    result, work = await self.measured_ids(title(number))
                    self.assertEqual(result, ids)
                    if start:
                        self.assertLessEqual(work, 2 * small[number] + 10,
                                             "Use the identifying portion of the query to bound candidate reads")
                    small[number] = work

    async def test_common_template_does_not_count_entire_native_posting_lists(self):
        title = "文件交接-2023-校验完成-交付归档"
        await asyncio.to_thread(self.texts, ((str(i), f"{title} {i}") for i in range(65536)))
        shelf = self.app[web_runtime.SHELF]

        def cpu_costs():
            # FTS5 computes vocabulary frequencies inside native code. SQLite VM
            # step counts miss that cost. Both searches return the same 50 rows.
            queries = (title[:3], title)
            expected = shelf.feed_page(queries[0], None, 50)
            self.assertEqual(shelf.feed_page(title, None, 50), expected)
            samples = {query: [] for query in queries}
            for i in range(7):
                order = queries if i % 2 == 0 else reversed(queries)
                for query in order:
                    start = time.thread_time_ns()
                    page = shelf.feed_page(query, None, 50)
                    samples[query].append(time.thread_time_ns() - start)
                    self.assertEqual(page, expected)
            return [statistics.median(samples[query]) for query in queries]

        simple, full = await asyncio.to_thread(cpu_costs)
        self.assertLessEqual(full, 6 * simple,
                             "Bound native index work for frequent terms before returning the first page")

    async def test_common_short_prefix_still_paginates(self):
        self.texts((str(i), '查'+chr(0x5000+i)) for i in range(65))
        with self.app[web_runtime.SHELF].connect() as db:
            self.assertIsNone(history_search.candidates(db, '查'))
        page = await (await self.client.get('/api/shared',params={'q':'查','limit':'50'})).json()
        next_page = await (await self.client.get('/api/shared',params={'q':'查','before':page['nextBefore']})).json()
        self.assertEqual([r['id'] for r in page['entries']+next_page['entries']], [str(i) for i in reversed(range(65))])

    async def test_idle_service_allows_checkpoint_and_releases_database_on_shutdown(self):
        shelf = self.app[web_runtime.SHELF]
        self.texts([("latest", "checkpoint fixture")])
        self.assertEqual(await self.ids("checkpoint"), ["latest"])
        with shelf.connect() as db:
            db.execute("PRAGMA busy_timeout=0")
            self.assertEqual(tuple(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()), (0, 0, 0))
        await self.client.close()
        with shelf.connect() as db:
            db.execute("PRAGMA busy_timeout=0")
            self.assertEqual(db.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")

    async def test_upload_finishes_while_search_reader_holds_a_snapshot(self):
        self.texts([('earlier','等待中的搜索')])
        started = threading.Event()
        release = threading.Event()
        original = history_search.candidates
        def paused(db, query):
            db.execute("SELECT seq FROM shared_entries LIMIT 1").fetchone()
            started.set()
            if not release.wait(5):
                raise AssertionError("Search blocked the upload")
            return original(db, query)
        with patch.object(history_search, 'candidates', side_effect=paused):
            search = asyncio.create_task(self.ids('搜索'))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                form = FormData()
                form.add_field('file', b'new', filename='搜索.txt')
                async with asyncio.timeout(2):
                    response = await self.client.post('/api/items',data=form,headers={'X-Lan-Share':'1'})
                    self.assertEqual(response.status, 201)
                    file_id = (await response.json())['item']['id']
            finally:
                release.set()
                result = await search
        self.assertEqual(result, ['earlier'])
        self.assertEqual(await self.ids('搜索'), [file_id, 'earlier'])

    async def test_cancelled_disk_write_finishes_before_handle_is_closed(self):
        path = self.root / 'worker-fixture'
        started, release = threading.Event(), threading.Event()
        def paused_write(handle):
            started.set()
            if not release.wait(3):
                raise AssertionError('worker failed to settle')
            handle.write(b'complete')
        async def write():
            with path.open('wb') as handle:
                await web_runtime.storage_task(paused_write, handle)
        task = asyncio.create_task(write())
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(path.read_bytes(), b'complete')

    async def test_paged_hello_skips_attachment_inventory(self):
        shelf = self.app[web_runtime.SHELF]
        statements = []
        connect = shelf.connect

        def traced():
            db = connect()
            db.set_trace_callback(statements.append)
            return db

        with patch.object(shelf, 'connect', side_effect=traced):
            async with self.client.ws_connect('/ws?snapshot=paged') as socket:
                hello = await socket.receive_json()
                self.assertEqual(hello['type'], 'hello')
                self.assertEqual(set(hello['state']), {'note'})
        self.assertTrue(any("shared_note" in sql for sql in statements))
        self.assertFalse(any("shared_items" in sql for sql in statements))
