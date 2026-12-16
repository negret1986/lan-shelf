'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(process.env.LAN_SHARE_WEB_SOURCE || path.join(__dirname, '../app/static/app.js'), 'utf8');
function browser({ draft, blocked = false, fetch: fetcher = async () => ({ ok: true, json: async () => ({ entries: [], nextBefore: null }) }) } = {}) {
  const data = new Map(draft === undefined ? [] : [['lanShareDraft', draft]]);
  const storage = { getItem(k) { if (blocked) throw Error('storage denied'); return data.get(k) ?? null; }, setItem(k,v) { if (blocked) throw Error('storage denied'); data.set(k,v); }, removeItem(k) { if (blocked) throw Error('storage denied'); data.delete(k); } };
  const nodes = new Map();
  const documentEvents = new Map();
  function node() { return { value: '', textContent: '', hidden: true, disabled: false, listeners: new Map(), classList: {add(){},remove(){}}, addEventListener(k,v){this.listeners.set(k,v);}, append(){}, replaceChildren(){}, setAttribute(){}, querySelector(){return node();}, remove(){}, focus(){}, select(){} }; }
  const sockets = [], timers = new Map(); let id = 0;
  const context = vm.createContext({ console, URLSearchParams, AbortController, Map, Uint32Array, Date, Math, Intl, Number,
    sessionStorage: storage, localStorage: storage, fetch: async(...args)=>{
      const response=await fetcher(...args);
      if (!response.text) response.text=async()=>JSON.stringify(await response.json());
      return response;
    }, location: { protocol: 'http:', host: '127.0.0.1' }, navigator: {},
    document: {querySelector(s){if(!nodes.has(s)) nodes.set(s,node()); return nodes.get(s);}, createElement: node, addEventListener(k,v){documentEvents.set(k,v);}, body: node()},
    window: {confirm:()=>true, addEventListener(){}, setTimeout(cb){timers.set(++id,cb); return id;}, clearTimeout(i){timers.delete(i);}}, confirm:()=>true,
    setTimeout(cb){timers.set(++id,cb); return id;}, clearTimeout(i){timers.delete(i);},
    WebSocket: class {constructor(url){this.url=url;this.listeners=new Map();sockets.push(this);}addEventListener(k,v){this.listeners.set(k,v);}close(){}},
  });
  vm.runInContext(source,context);
  return {context,data,nodes,sockets,timers,documentEvents,eval: code=>vm.runInContext(code,context),async flush(){const callbacks=[...timers.values()];timers.clear();for(const cb of callbacks) await cb();await new Promise(r=>setImmediate(r));}};
}
test('file picker, drop and paste preserve the selected files in the common uploader', () => {
  const b = browser();
  const files = [{name:'first.png'}, {name:'second.txt'}];
  const batches = [];
  b.context.capture = batch => batches.push(Array.from(batch));
  b.eval('uploadFiles = capture');
  const picker = b.nodes.get('#fileInput');
  picker.files = files;
  picker.listeners.get('change')();
  b.nodes.get('#dropzone').listeners.get('drop')({dataTransfer: {files}, preventDefault() {}});
  b.documentEvents.get('paste')({clipboardData: {files}, preventDefault() {}});
  assert.deepEqual(batches, [files, files, files]);
});

test('connection changes and a failed save expose readable status text', async () => {
  const b = browser({fetch: async () => { throw Error('offline'); }});
  const label = b.nodes.get('#connectionText');
  const connecting = label.textContent;
  b.sockets[0].listeners.get('open')();
  const online = label.textContent;
  b.sockets[0].listeners.get('close')();
  assert.ok(connecting && online && label.textContent);
  assert.equal(new Set([connecting, online, label.textContent]).size, 3);
  b.eval('elements.sharedNote.value="draft"; state.dirty=true');
  await b.eval('saveNote()');
  assert.match(b.nodes.get('#saveState').textContent, /失败/);
});
test('storage denied still initializes live connection',()=>{const b=browser({blocked:true});assert.equal(b.sockets.length,1);});
test('failed in-flight note preserves latest edit',async()=>{let reject;const b=browser({fetch:()=>new Promise((_,r)=>{reject=r;})});b.eval('elements.sharedNote.value="sent";state.dirty=true');const saving=b.eval('saveNote()');b.eval('elements.sharedNote.value="latest"');reject(Error('offline'));await saving;assert.equal(b.data.get('lanShareDraft'),'latest');});
test('successful note save removes obsolete draft',async()=>{const b=browser({draft:'old',fetch:async()=>({ok:true,status:200,json:async()=>({note:{content:'old',version:1}})})});await b.eval('saveNote()');assert.equal(b.data.has('lanShareDraft'),false);});
test('empty note draft is recoverable',()=>{const b=browser({draft:''});assert.equal(b.eval('state.dirty'),true);assert.equal(b.nodes.get('#sharedNote').value,'');});
test('offline delete reports failure without unhandled rejection',async()=>{const b=browser({fetch:async()=>{throw Error('offline');}});b.eval('state.feed=[{id:"x",name:"synthetic"}]');await b.eval('deleteItem("x")');await b.eval('deleteSharedEntry({id:"x"})');});
test('same burst of shared updates reads feed once',async()=>{let calls=0;const b=browser({fetch:async()=>{calls++;return {ok:true,json:async()=>({entries:[],nextBefore:null})};}});const onMessage=b.sockets[0].listeners.get('message');for(let i=0;i<10;i++) onMessage({data:JSON.stringify({type:'shared_changed'})});await b.flush();assert.equal(calls,1);});

test('new entries retain previously loaded historical window',async()=>{
  const entries=Array.from({length:101},(_,i)=>({id:String(101-i),seq:101-i,kind:'text',text:'synthetic'}));
  const b=browser({fetch:async(url)=>{const before=Number(new URL(url,'http://fixture').searchParams.get('before'))||Infinity;const available=entries.filter(x=>x.seq<before);const page=available.slice(0,50);return {ok:true,json:async()=>({entries:page,nextBefore:available.length>50?page.at(-1).seq:null})};}});
  b.context.URL=URL;
  b.context.seed=entries.slice(1);
  b.eval('state.feed=seed;state.feedQuery="";state.feedExpanded=true');
  await b.eval('refreshFeed()');
  assert.equal(b.eval('state.feed.length'),101);
  assert.equal(b.eval('state.feed.at(-1).seq'),1);
});
test('conflict choices wait for an in-flight save response',async()=>{
  let finish;const b=browser({fetch:()=>new Promise(r=>{finish=r;})});
  b.eval('state.dirty=true;elements.sharedNote.value="draft"');const saving=b.eval('saveNote()');
  b.eval('onRemoteNote({content:"remote",version:1},"other")');
  assert.equal(b.nodes.get('#keepLocal').disabled,true);
  assert.equal(b.nodes.get('#useRemote').disabled,true);
  finish({status:409,ok:false,json:async()=>({note:{content:'remote',version:1}})});await saving;
  assert.equal(b.nodes.get('#keepLocal').disabled,false);
});

test('note request timeout releases save state and retains draft',async()=>{
  const b=browser({fetch:(_,options)=>new Promise((_,reject)=>options.signal.addEventListener('abort',()=>reject(Error('timeout'))))});
  b.eval('state.dirty=true;elements.sharedNote.value="retained"');const saving=b.eval('saveNote()');await b.flush();await saving;
  assert.equal(b.eval('state.saving'),false);assert.equal(b.data.get('lanShareDraft'),'retained');assert.equal(b.nodes.get('#keepLocal').disabled,false);
});

test('new remote conflict survives a successful older in-flight note response',async()=>{
  let finish;const b=browser({fetch:()=>new Promise(r=>{finish=r;})});
  b.eval('elements.sharedNote.value="unresolved-local";state.dirty=true;state.note={content:"initial",version:0}');
  const saving=b.eval('saveNote()');
  b.eval('onRemoteNote({content:"new-remote",version:2},"other")');
  finish({status:200,ok:true,json:async()=>({note:{content:'unresolved-local',version:1}})});
  await saving;
  assert.equal(b.eval('state.remoteConflict.version'),2);
  assert.equal(b.eval('state.dirty'),true);
  assert.equal(b.data.get('lanShareDraft'),'unresolved-local');
  assert.equal(b.nodes.get('#saveState').textContent,'需要选择版本');
});

test('older HTTP conflict snapshot cannot replace a newer websocket conflict',async()=>{
  let finish;const b=browser({fetch:()=>new Promise(r=>{finish=r;})});
  b.eval('elements.sharedNote.value="unresolved-local";state.dirty=true');
  const saving=b.eval('saveNote()');
  b.eval('onRemoteNote({content:"new-remote",version:2},"other")');
  finish({status:409,ok:false,json:async()=>({note:{content:'old-remote',version:1}})});
  await saving;
  assert.equal(b.eval('state.remoteConflict.version'),2);
  assert.equal(b.eval('state.remoteConflict.content'),'new-remote');
  assert.equal(b.data.get('lanShareDraft'),'unresolved-local');
});

test('offline clear reports failure without unhandled rejection',async()=>{
  const b=browser({fetch:async()=>{throw Error('offline');}});
  await b.nodes.get('#clearAll').listeners.get('click')();
});

test('cancelling file, text and bulk deletion sends no write request', async () => {
  const writes = [];
  const prompts = [];
  const b = browser({fetch: async (url, options) => {
    if (options?.method && options.method !== 'GET') writes.push(url);
    return {ok: true, json: async () => ({entries: [], nextBefore: null})};
  }});
  b.context.confirm = b.context.window.confirm = message => { prompts.push(message); return false; };
  b.eval('state.feed=[{id:"f",kind:"file",name:"fixture.txt"}]');
  await b.eval('deleteItem("f")');
  await b.eval('deleteSharedEntry({id:"t",kind:"text"})');
  await b.nodes.get('#clearAll').listeners.get('click')();
  assert.equal(prompts.length, 3);
  assert.match(prompts[0], /fixture\.txt/);
  assert.match(prompts[2], /未加载/);
  assert.match(prompts[2], /搜索/);
  assert.deepEqual(writes, []);
});

test('byte-bounded pages retain history opened through load-more after a new entry',async()=>{
  let entries=Array.from({length:8},(_,i)=>({id:String(8-i),seq:8-i,kind:'text',text:'synthetic'}));
  const b=browser({fetch:async(url)=>{
    const before=Number(new URL(url,'http://fixture').searchParams.get('before'))||Infinity;
    const available=entries.filter(x=>x.seq<before);const page=available.slice(0,4);
    return {ok:true,json:async()=>({entries:page,nextBefore:available.length>4?page.at(-1).seq:null})};
  }});
  await b.eval('refreshFeed()');
  assert.equal(b.eval('state.feed.length'),4);
  await b.eval('refreshFeed(true)');
  assert.equal(b.eval('state.feed.length'),8);
  entries=[{id:'9',seq:9,kind:'text',text:'new-entry'},...entries];
  await b.eval('refreshFeed()');
  assert.equal(b.eval('state.feed.length'),9);
  assert.equal(b.eval('state.feed.at(-1).seq'),1);
});

async function uploadResult(status, response, b = browser()) {
  const headers = new Map();
  const makeElement = b.context.document.createElement;
  const label = makeElement();
  const progress = {style: {}};
  b.context.document.createElement = (tag) => {
    const element = makeElement();
    if (tag === 'div') {
      element.querySelector = (selector) => {
        if (selector === 'span') return label;
        if (selector === 'i') return progress;
        if (selector === 'button') return null;
        return makeElement();
      };
    }
    return element;
  };
  b.nodes.get('#uploadQueue').prepend = () => {};
  b.context.FormData = class { append() {} };
  b.context.XMLHttpRequest = class {
    constructor() { this.status = status; this.response = response; this.upload = makeElement(); }
    open() {}
    setRequestHeader(name, value) { headers.set(name, value); }
    addEventListener(name, fn) { this[name] = fn; }
    send() { this.load(); }
  };
  const saved = await b.eval('uploadFile({name:"文件.txt", size:123})');
  assert.equal(headers.get('X-File-Size'), '123');
  return {saved, label: label.textContent};
}

test('upload shows saved only for a confirmed downloadable file', async () => {
  const success = {saved: true, label: '共享区已保存'};
  const file = {available: true, downloadUrl: '/api/items/fixture/download'};
  for (const status of [200, 201]) {
    assert.deepEqual(await uploadResult(status, {file}), success);
  }
  for (const [status, body, message] of [
    [410, {error: 'file_unavailable'}, /原文件缺失/],
    [200, {file: {available: false, downloadUrl: null}}, /原文件缺失/],
    [200, null, /未能确认/],
    [410, {error: 'entry_deleted'}, /原记录已删除/],
  ]) {
    const result = await uploadResult(status, body);
    assert.equal(result.saved, false);
    assert.match(result.label, message);
  }
});

test('upload distinguishes full quota and low NAS disk space', async () => {
  for (const [error, message] of [['storage_limit_reached', /配额不足/], ['disk_space_low', /可用空间不足/]]) {
    const result = await uploadResult(507, {error});
    assert.equal(result.saved, false);
    assert.match(result.label, message);
  }
});

test('upload hint and 413 use the connected server limit, including an older greeting', async () => {
  for (const [limit, hint, error] of [
    [2048, '单个文件最大 2 KB', '文件超过 2 KB'],
    [1535, '单个文件最大 1,535 B', '文件超过 1,535 B'],
    [undefined, '', '文件超过服务允许的单文件大小'],
  ]) {
    const b = browser();
    b.sockets[0].listeners.get('message')({data: JSON.stringify({
      type: 'hello', clients: 1, state: {note: {content: '', version: 0}}, maxUploadBytes: limit,
    })});
    const label = b.nodes.get('.upload-limit');
    assert.equal(label.textContent, hint);
    assert.equal(label.hidden, !hint);
    assert.deepEqual(await uploadResult(413, null, b), {saved: false, label: error});
  }
});

test('browser reconnects with a paged feed and fetches its first page', async () => {
  const urls = [];
  const b = browser({fetch: async url => {
    urls.push(url);
    return {ok:true, json:async () => ({entries:[], nextBefore:null})};
  }});
  const socket = b.sockets[0];
  assert.equal(new URL(socket.url).searchParams.get('snapshot'), 'paged');
  socket.listeners.get('message')({data:JSON.stringify({
    type:'hello', clients:1, state:{note:{content:'', version:0}}
  })});
  await b.flush();
  assert.equal(urls.length, 1);
  assert.equal(new URL(urls[0], 'http://fixture').searchParams.get('limit'), '50');
});

test('single deletion distinguishes original cleanup failure from complete removal', async () => {
  for (const cleanupFailed of [1, 0]) {
    const messages = [];
    const b = browser({fetch: async () => ({ok:true, json:async () => ({ok:true, cleanupFailed})})});
    b.context.window.alert = message => messages.push(message);
    b.nodes.get('#toastRegion').append = node => messages.push(node.textContent);
    b.eval('state.feed=[{id:"x",name:"合成附件"}]');
    await b.eval('deleteItem("x")');
    assert.deepEqual(messages, [cleanupFailed ? '记录已移除，原件清理失败。请检查 NAS 服务日志。' : '文件已删除']);
  }
});
