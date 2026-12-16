from __future__ import annotations
import hashlib
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch
from pathlib import Path
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from app import volume, volume_storage, web_runtime
from app.server import create_app


class SharedAreaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        volume.enroll(self.root, initialize=True)
        self.app=create_app(self.root,max_upload_bytes=1024,max_total_bytes=4096)
        self.client=TestClient(TestServer(self.app));await self.client.start_server()
        self.web={'X-Lan-Share':'1'}
    async def asyncTearDown(self):
        await self.client.close();self.tmp.cleanup()
    async def upload(self,path='/api/shared/files',data=b'public bytes',key=None,name='公共资料.txt'):
        form=FormData();form.add_field('file',data,filename=name,content_type='text/plain')
        h=dict(self.web);h['X-Client-File-Id']=key or str(uuid.uuid4())
        return await self.client.post(path,headers=h,data=form)
    async def text(self,text='共享文字',key=None):
        return await self.client.post('/api/shared/texts',headers=self.web,json={'clientRequestId':key or str(uuid.uuid4()),'text':text})
    async def test_posted_text_appears_in_shared_feed(self):
        created = await self.text()
        self.assertEqual(created.status, 201)
        entry = (await created.json())["entry"]
        page = await (await self.client.get("/api/shared")).json()
        self.assertEqual(page["entries"], [entry])

    async def test_shared_file_feed_and_both_download_routes_return_original(self):
        created = await self.upload()
        self.assertEqual(created.status, 201)
        item = (await created.json())["file"]
        page = await (await self.client.get("/api/shared")).json()
        entry = page["entries"][0]
        self.assertEqual(entry["id"], item["id"])
        self.assertEqual(entry["sha256"], hashlib.sha256(b"public bytes").hexdigest())
        self.assertEqual(entry["downloadUrl"], "/api/items/" + item["id"] + "/download")
        for path in (entry["downloadUrl"], "/api/shared/files/" + item["id"] + "/download"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.read(), b"public bytes")

    async def test_shared_upload_event_and_retry_return_same_item(self):
        key = uuid.uuid4().hex
        async with self.client.ws_connect("/ws?snapshot=paged") as socket:
            await socket.receive_json()  # hello
            await socket.receive_json()  # presence
            created = await self.upload(key=key)
            self.assertEqual(created.status, 201)
            item = (await created.json())["file"]
            event = await socket.receive_json(timeout=2)
            self.assertEqual(event, {"type": "item_added", "item": item})
            retry = await self.upload(key=key)
            self.assertEqual(retry.status, 200)
            self.assertEqual(await retry.json(), {"file": item})

    async def test_entry_delete_resolves_file_reference_and_preserves_missing_route_contracts(self):
        key = uuid.uuid4().hex
        item = (await (await self.upload(key=key)).json())["file"]
        entry_id = "historical-entry"
        with self.app[web_runtime.SHELF].connect() as db:
            db.execute("UPDATE shared_entries SET id=? WHERE file_id=?", (entry_id, item["id"]))
            db.execute("UPDATE shared_requests SET entry_id=? WHERE request_id=?", (entry_id, key))
        retry = await self.upload(key=key)
        self.assertEqual(retry.status, 200)
        self.assertEqual((await retry.json())["file"], item)
        entry_url = "/api/shared/entries/" + entry_id
        for _ in range(2):
            result = await self.client.delete(entry_url, headers=self.web)
            self.assertEqual(result.status, 200)
            self.assertEqual(await result.json(), {"ok": True, "cleanupFailed": 0})
        replay = await self.upload(key=key)
        self.assertEqual(replay.status, 410)
        self.assertEqual((await replay.json())["error"], "entry_deleted")
        self.assertFalse((self.root / "uploads" / item["id"]).exists())
        self.assertEqual((await self.client.delete("/api/items/" + item["id"], headers=self.web)).status, 404)

    async def test_text_idempotence_conflict_and_deleted_tombstone(self):
        key=str(uuid.uuid4());r=await self.text(key=key);entry=(await r.json())['entry']
        r=await self.text(key=key);self.assertEqual(r.status,200);self.assertEqual((await r.json())['entry']['id'],entry['id'])
        self.assertEqual((await self.text('changed',key=key)).status,409)
        for _ in range(2):self.assertEqual((await self.client.delete('/api/shared/entries/'+entry['id'],headers=self.web)).status,200)
        self.assertEqual((await self.text(key=key)).status,410)
    async def test_file_idempotence_across_routes_and_cleanup(self):
        key=str(uuid.uuid4());r=await self.upload(key=key);f=(await r.json())['file']
        r=await self.upload('/api/items',key=key);self.assertEqual(r.status,200);self.assertEqual((await r.json())['item'],f)
        self.assertEqual((await self.upload(data=b'changed',key=key)).status,409)
        await self.client.delete('/api/items/'+f['id'],headers=self.web)
        self.assertEqual((await self.upload(key=key)).status,410)
        self.assertEqual(list((self.root/'uploads').glob('.*.part')),[])
    async def test_legacy_upload_and_delete_join_unified_feed(self):
        form=FormData();form.add_field('file',b'legacy',filename='old.txt')
        r=await self.client.post('/api/items',headers=self.web,data=form);f=(await r.json())['item']
        r=await self.client.get('/api/shared');self.assertEqual((await r.json())['entries'][0]['id'],f['id'])
        await self.client.post('/api/items/clear',headers=self.web,json={'confirm':True})
        r=await self.client.get('/api/shared');self.assertEqual((await r.json())['entries'],[])
    async def test_clear_public_files_preserves_text_and_note(self):
        key = str(uuid.uuid4())
        public = (await (await self.upload(key=key)).json())['file']
        text = (await (await self.text()).json())['entry']
        await self.client.put('/api/shared/note', headers=self.web, json={'content':'保留便签','baseVersion':0})
        self.assertEqual((await self.client.post('/api/items/clear', headers=self.web, json={})).status, 400)
        self.assertEqual((await self.client.post('/api/items/clear', json={'confirm':True})).status, 403)
        async with self.client.ws_connect('/ws') as ws:
            await ws.receive_json(); await ws.receive_json()
            response = await self.client.post('/api/items/clear', headers=self.web, json={'confirm':True})
            self.assertEqual(await response.json(), {'ok':True, 'deleted':1, 'cleanupFailed':0})
            self.assertEqual((await ws.receive_json())['type'], 'items_cleared')
            self.assertEqual((await ws.receive_json())['type'], 'shared_changed')
        self.assertFalse((self.root/'uploads'/public['id']).exists())
        feed = await (await self.client.get('/api/shared')).json()
        self.assertEqual([x['id'] for x in feed['entries']], [text['id']])
        self.assertEqual((await (await self.client.get('/api/shared/note')).json())['note']['content'], '保留便签')
        self.assertEqual((await self.upload(key=key)).status, 410)
        response = await self.client.post('/api/items/clear', headers=self.web, json={'confirm':True})
        self.assertEqual((await response.json())['deleted'], 0)

    async def test_clear_reports_unremoved_original(self):
        public = (await (await self.upload()).json())['file']
        with patch('app.blob_store.remove_blob', side_effect=PermissionError('fixture')):
            response = await self.client.post('/api/items/clear', headers=self.web, json={'confirm':True})
        self.assertEqual((await response.json())['cleanupFailed'], 1)
        self.assertTrue((self.root/'uploads'/public['id']).exists())
    async def test_pagination_search_and_note_conflicts(self):
        ids=[]
        for text in ['alpha','beta','alpha two']:
            r=await self.text(text);ids.append((await r.json())['entry']['id'])
        r=await self.client.get('/api/shared?limit=2');p=await r.json();self.assertEqual([e['id'] for e in p['entries']],list(reversed(ids[1:])))
        r=await self.client.get('/api/shared?before='+str(p['nextBefore']));self.assertEqual((await r.json())['entries'][0]['id'],ids[0])
        r=await self.client.get('/api/shared?q=alpha');self.assertEqual(len((await r.json())['entries']),2)
        r=await self.client.put('/api/note',headers=self.web,json={'content':'便签','baseVersion':0});self.assertEqual(r.status,200)
        r=await self.client.put('/api/shared/note',headers=self.web,json={'content':'stale','baseVersion':0});self.assertEqual(r.status,409)
        r=await self.client.get('/api/shared/note');self.assertEqual((await r.json())['note']['content'],'便签')
    async def test_auth_and_input_boundaries(self):
        self.assertEqual((await self.client.post('/api/shared/texts',json={})).status,403)
        for body in [[],{}, {'text':' ','clientRequestId':str(uuid.uuid4())},{'text':'ok','clientRequestId':'../escape'}]:
            r=await self.client.post('/api/shared/texts',headers=self.web,json=body);self.assertEqual(r.status,400)
        for q in ['limit=0','before=-1','limit=abc']:
            self.assertEqual((await self.client.get('/api/shared?'+q)).status,400)
    async def test_public_text_counts_against_combined_quota(self):
        r=await self.text('a'*4000);self.assertEqual(r.status,201)
        self.assertEqual((await self.upload(data=b'a'*100)).status,507)
    async def test_old_database_backfill_preserves_note_and_files(self):
        root=self.root/'old';(root/'uploads').mkdir(parents=True);(root/'uploads/old-file').write_bytes(b'old')
        with sqlite3.connect(root/'lan-share.sqlite3') as db:
            db.executescript("CREATE TABLE shared_items(id TEXT PRIMARY KEY,original_name TEXT,stored_name TEXT UNIQUE,mime_type TEXT,size INTEGER,created_at TEXT); INSERT INTO shared_items VALUES('old-file','old.txt','old-file','text/plain',3,'2020-01-01T00:00:00Z'); CREATE TABLE shared_note(singleton INTEGER PRIMARY KEY,content TEXT,version INTEGER,updated_at TEXT); INSERT INTO shared_note VALUES(1,'kept',7,'2020-01-01T00:00:00Z');")
            db.executescript("""CREATE TABLE shared_entries(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, file_id TEXT UNIQUE REFERENCES shared_items(id) ON DELETE CASCADE,
                content TEXT, created_at TEXT NOT NULL);
                INSERT INTO shared_entries(id,kind,content,created_at) VALUES ('old-text','text','原有文字','date');""")
        volume_storage.VolumeStorage(root)
        volume.enroll(root)
        client=TestClient(TestServer(create_app(root)))
        await client.start_server()
        try:
            r=await client.get('/api/shared');entry=(await r.json())['entries'][0];self.assertEqual(entry['id'],'old-file');self.assertIsNone(entry['sha256'])
            r=await client.get('/api/shared/note');self.assertEqual((await r.json())['note']['version'],7)
            results = await (await client.get('/api/shared', params={'q':'Ld.T'})).json()
            self.assertEqual([row['id'] for row in results['entries']], ['old-file'])
            self.assertEqual((await (await client.get('/health')).json())['usedBytes'], 3)
            results = await (await client.get('/api/shared', params={'q':'有文'})).json()
            self.assertEqual([row['id'] for row in results['entries']], ['old-text'])
            self.assertEqual(client.server.app[web_runtime.STORAGE].public_used_bytes(), 3+len('原有文字'.encode()))
        finally:await client.close()
        create_app(root)
        with sqlite3.connect(root/'lan-share.sqlite3') as db:self.assertEqual(db.execute('SELECT count(*) FROM shared_entries').fetchone()[0],2)


class ModuleEntrypointTest(unittest.TestCase):
    def test_production_module_exposes_web_and_retires_device_routes(self):
        import os, socket, subprocess, sys, time, urllib.error, urllib.request
        with tempfile.TemporaryDirectory() as folder:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1",0));port=listener.getsockname()[1]
            env=dict(os.environ,DATA_DIR=folder,PORT=str(port),LAN_SHARE_BIND_HOST="127.0.0.1")
            subprocess.run([sys.executable,"-m","app.volume","init"],env=env,check=True)
            process=subprocess.Popen([sys.executable,"-m","app.server"],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            try:
                result=None
                for _ in range(50):
                    if process.poll() is not None:self.fail(process.stderr.read().decode())
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/shared",timeout=1) as response:result=response.read()
                        break
                    except OSError:time.sleep(.1)
                self.assertIsNotNone(result)
                import json
                self.assertEqual(json.loads(result)['entries'],[])
                for method, path in [
                    ("GET", "/api/v2/devices"), ("GET", "/api/v2/shared"),
                    ("GET", "/api/v2/events"), ("POST", "/api/v2/pair"),
                ]:
                    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
                    with self.assertRaises(urllib.error.HTTPError) as response:
                        urllib.request.urlopen(request, timeout=1)
                    self.assertEqual(response.exception.code, 404)
            finally:
                process.terminate();process.communicate(timeout=5)
