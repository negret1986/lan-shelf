"use strict";

const WRITE_HEADERS = { "X-Lan-Share": "1" };

function createSourceId() {
  if (globalThis.crypto && typeof globalThis.crypto.randomUUID === "function") {
    return globalThis.crypto.randomUUID();
  }
  if (globalThis.crypto && typeof globalThis.crypto.getRandomValues === "function") {
    const values = globalThis.crypto.getRandomValues(new Uint32Array(4));
    return Array.from(values, (value) => value.toString(16).padStart(8, "0")).join("");
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
}

function storageGet(storage, key) {
  try { return globalThis[storage].getItem(key); } catch { return null; }
}
function storageSet(storage, key, value) {
  try { globalThis[storage].setItem(key, value); return true; } catch { return false; }
}
function storageRemove(storage, key) {
  try { globalThis[storage].removeItem(key); } catch {}
}
async function fetchWithTimeout(url, options = {}) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 60000);
  try {
    const response = await fetch(url, { ...options, signal: controller.signal });
    const body = await response.text();
    response.json = async () => JSON.parse(body);
    return response;
  }
  finally { window.clearTimeout(timer); }
}
function preserveNoteDraft() {
  return storageSet("localStorage", "lanShareDraft", elements.sharedNote.value);
}
const sourceId = storageGet("sessionStorage", "lanShareSourceId") || createSourceId();
storageSet("sessionStorage", "lanShareSourceId", sourceId);

const state = {
  note: { content: "", version: 0, updatedAt: null },
  feed: [], nextBefore: null, feedEpoch: 0, feedQuery: "", feedExpanded: false,
  dirty: false,
  saving: false,
  remoteConflict: null,
  socket: null,
  uploadLimitLabel: "",
  reconnectTimer: null,
  saveTimer: null,
  feedTimer: null,
};

const elements = {
  publicMessage: document.querySelector('#publicMessage'),
  publishMessage: document.querySelector('#publishMessage'),
  messageStatus: document.querySelector('#messageStatus'),
  sharedSearch: document.querySelector('#sharedSearch'),
  loadSharedMore: document.querySelector('#loadSharedMore'),
  connection: document.querySelector("#connection"),
  connectionText: document.querySelector("#connectionText"),
  clientCount: document.querySelector("#clientCount"),
  sharedNote: document.querySelector("#sharedNote"),
  saveState: document.querySelector("#saveState"),
  noteMeta: document.querySelector("#noteMeta"),
  copyNote: document.querySelector("#copyNote"),
  clearNote: document.querySelector("#clearNote"),
  conflict: document.querySelector("#conflict"),
  useRemote: document.querySelector("#useRemote"),
  keepLocal: document.querySelector("#keepLocal"),
  dropzone: document.querySelector("#dropzone"),
  fileInput: document.querySelector("#fileInput"),
  uploadQueue: document.querySelector("#uploadQueue"),
  uploadLimit: document.querySelector(".upload-limit"),
  itemsList: document.querySelector("#itemsList"),
  itemsSummary: document.querySelector("#itemsSummary"),
  clearAll: document.querySelector("#clearAll"),
  toastRegion: document.querySelector("#toastRegion"),
  emptyTemplate: document.querySelector("#emptyTemplate"),
  itemTemplate: document.querySelector("#itemTemplate"),
};

function setConnection(status, clients = null) {
  elements.connection.classList.remove("online", "offline");
  elements.connection.classList.add(status === "online" ? "online" : "offline");
  elements.connectionText.textContent = status === "online" ? "已实时连接" : status === "connecting" ? "正在连接" : "连接已断开";
  elements.clientCount.textContent = Number.isInteger(clients) ? `· ${clients} 个页面在线` : "";
}

function setSaveState(label, kind = "") {
  elements.saveState.textContent = label;
  elements.saveState.className = `save-state ${kind}`.trim();
}

function updateNoteMeta() {
  const count = elements.sharedNote.value.length;
  elements.noteMeta.textContent = `${count.toLocaleString("zh-CN")} 个字符${state.note.updatedAt ? ` · ${formatRelative(state.note.updatedAt)}` : ""}`;
}

function formatRelative(value) {
  const timestamp = Date.parse(value);
  if (!Number.isFinite(timestamp)) return "刚刚更新";
  const seconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (seconds < 45) return "刚刚更新";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前更新`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前更新`;
  return new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(timestamp);
}

function formatBytes(bytes, { exact = false } = {}) {
  if (bytes === 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const value = bytes / 1024 ** index;
  if (exact && !Number.isInteger(value * 10)) return `${bytes.toLocaleString("zh-CN")} B`;
  return `${value.toLocaleString("zh-CN", { maximumFractionDigits: index === 0 ? 0 : 1 })} ${units[index]}`;
}

function toast(message, kind = "") {
  const node = document.createElement("div");
  node.className = `toast ${kind}`.trim();
  node.textContent = message;
  elements.toastRegion.append(node);
  window.setTimeout(() => node.remove(), 3200);
}

function applyNote(note, { flash = false } = {}) {
  if (note.version < state.note.version) return;
  state.note = note;
  elements.sharedNote.value = note.content;
  state.dirty = false;
  storageRemove("localStorage", "lanShareDraft");
  updateNoteMeta();
  setSaveState("已同步", "saved");
  if (flash) {
    elements.sharedNote.classList.add("remote-flash");
    window.setTimeout(() => elements.sharedNote.classList.remove("remote-flash"), 450);
  }
}

function showNoteConflict(note) {
  if (!state.remoteConflict || note.version >= state.remoteConflict.version) state.remoteConflict = note;
  state.dirty = true;
  window.clearTimeout(state.saveTimer);
  preserveNoteDraft();
  elements.conflict.hidden = false;
  setSaveState("需要选择版本", "error");
}

async function saveNote({ force = false } = {}) {
  if (state.saving || (state.remoteConflict && !force) || (!state.dirty && !force)) return;
  state.saving = true;
  elements.keepLocal.disabled = true;
  elements.useRemote.disabled = true;
  setSaveState("正在保存");
  const content = elements.sharedNote.value;
  try {
    const response = await fetchWithTimeout("/api/note", {
      method: "PUT",
      headers: { ...WRITE_HEADERS, "Content-Type": "application/json" },
      body: JSON.stringify({ content, baseVersion: state.note.version, sourceId }),
    });
    const payload = await response.json();
    if (response.status === 409) {
      showNoteConflict(payload.note);
      return;
    }
    if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
    // A newer WebSocket snapshot may arrive before this HTTP response.
    if (state.remoteConflict && state.remoteConflict.version > payload.note.version) {
      if (payload.note.version >= state.note.version) state.note = payload.note;
      showNoteConflict(state.remoteConflict);
      return;
    }
    if (payload.note.version < state.note.version) {
      showNoteConflict(state.note);
      return;
    }
    state.note = payload.note;
    state.remoteConflict = null;
    elements.conflict.hidden = true;
    state.dirty = elements.sharedNote.value !== content;
    updateNoteMeta();
    setSaveState(state.dirty ? "有新修改" : "已同步", state.dirty ? "" : "saved");
    if (state.dirty) { preserveNoteDraft(); scheduleSave(); }
    else storageRemove("localStorage", "lanShareDraft");
  } catch (error) {
    const preserved = preserveNoteDraft();
    setSaveState(preserved ? "保存失败，本机草稿已保留" : "保存失败，请复制草稿后重试", "error");
  } finally {
    state.saving = false;
    elements.keepLocal.disabled = false;
    elements.useRemote.disabled = false;
  }
}

function scheduleSave() {
  window.clearTimeout(state.saveTimer);
  state.saveTimer = window.setTimeout(() => saveNote(), 350);
}

function onRemoteNote(note, messageSourceId) {
  if (note.version < state.note.version || (state.remoteConflict && note.version < state.remoteConflict.version)) return;
  if (messageSourceId === sourceId) {
    state.note = note;
    updateNoteMeta();
    return;
  }
  if (state.dirty || state.saving) {
    showNoteConflict(note);
    return;
  }
  applyNote(note, { flash: true });
}

function renderItems({ newItemId = null } = {}) {
  elements.itemsList.replaceChildren();
  elements.itemsList.setAttribute("aria-busy", "false");
  elements.clearAll.hidden = false;
  const totalBytes = state.feed.reduce((sum, item) => sum + (item.size || 0), 0);
  elements.itemsSummary.textContent = state.feed.length
    ? `已显示 ${state.feed.length} 条 · ${formatBytes(totalBytes)}`
    : "";
  if (state.feed.length === 0) {
    elements.itemsList.append(elements.emptyTemplate.content.cloneNode(true));
    return;
  }
  for (const item of state.feed) {
    if (item.kind === 'text') {
      const row = document.createElement('article'); row.className = 'shared-item shared-text';
      const content = document.createElement('div'); content.className = 'shared-text-body';
      const body = document.createElement('pre'); body.textContent = item.text;
      const meta = document.createElement('small'); meta.textContent = `文字 · ${formatRelative(item.createdAt)}`;
      const actions = document.createElement('div'); actions.className = 'button-row';
      const copy = document.createElement('button'); copy.className = 'button quiet'; copy.textContent = '复制文字'; copy.onclick = () => copyValue(item.text);
      const remove = document.createElement('button'); remove.className = 'text-action'; remove.textContent = '删除'; remove.onclick = () => deleteSharedEntry(item);
      content.append(body, meta); actions.append(copy, remove); row.append(content, actions); elements.itemsList.append(row); continue;
    }
    const fragment = elements.itemTemplate.content.cloneNode(true);
    const root = fragment.querySelector(".shared-item");
    const preview = fragment.querySelector(".item-preview");
    const image = fragment.querySelector("img");
    const glyph = fragment.querySelector(".file-glyph");
    const name = fragment.querySelector(".item-name");
    const meta = fragment.querySelector(".item-meta");
    const download = fragment.querySelector(".download-link");
    const remove = fragment.querySelector(".delete-item");
    root.dataset.itemId = item.id;
    if (item.id === newItemId) root.classList.add("new-item");
    if (!item.available) root.classList.add("unavailable");
    name.textContent = item.name;
    name.href = item.downloadUrl || "#";
    meta.textContent = `${formatBytes(item.size)} · ${formatRelative(item.createdAt)}${item.available ? "" : " · 文件缺失"}`;
    download.href = item.downloadUrl || "#";
    download.setAttribute("download", item.name);
    remove.dataset.itemId = item.id;
    remove.setAttribute("aria-label", `删除 ${item.name}`);
    if (item.isImage && item.previewUrl) {
      image.src = item.previewUrl;
      image.alt = item.name;
      glyph.hidden = true;
      preview.href = item.previewUrl;
    } else {
      image.hidden = true;
      preview.href = item.downloadUrl || "#";
    }
    if (!item.available) {
      preview.removeAttribute("href");
      name.removeAttribute("href");
      download.setAttribute("aria-disabled", "true");
      download.removeAttribute("href");
    }
    elements.itemsList.append(fragment);
  }
}

function scheduleFeedRefresh() {
  window.clearTimeout(state.feedTimer);
  state.feedTimer = window.setTimeout(() => refreshFeed(), 75);
}

function connectWebSocket() {
  window.clearTimeout(state.reconnectTimer);
  setConnection("connecting");
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(`${protocol}//${location.host}/ws?snapshot=paged`);
  state.socket = socket;
  socket.addEventListener("open", () => setConnection("online"));
  socket.addEventListener("message", (event) => {
    let message;
    try { message = JSON.parse(event.data); } catch { return; }
    if (message.type === "hello") {
      const bytes = message.maxUploadBytes;
      state.uploadLimitLabel = Number.isSafeInteger(bytes) && bytes >= 0 ? formatBytes(bytes, { exact: true }) : "";
      elements.uploadLimit.textContent = state.uploadLimitLabel ? `单个文件最大 ${state.uploadLimitLabel}` : "";
      elements.uploadLimit.hidden = !state.uploadLimitLabel;
      if (!state.dirty) applyNote(message.state.note);
      else onRemoteNote(message.state.note, null);
      scheduleFeedRefresh();
      setConnection("online", message.clients);
    } else if (["shared_changed", "item_added", "item_deleted", "items_cleared"].includes(message.type)) {
      scheduleFeedRefresh();
    } else if (message.type === "presence") {
      setConnection("online", message.clients);
    } else if (message.type === "note_updated") {
      onRemoteNote(message.note, message.sourceId);
    }
  });
  socket.addEventListener("close", () => {
    setConnection("offline");
    state.reconnectTimer = window.setTimeout(connectWebSocket, 1800);
  });
  socket.addEventListener("error", () => socket.close());
}

function uploadFile(file, requestId = createSourceId()) {
  return new Promise((resolve) => {
    const row = document.createElement("div");
    row.className = "upload-row";
    row.innerHTML = "<strong></strong><span>准备上传</span><div class=\"progress-track\"><i></i></div>";
    row.querySelector("strong").textContent = file.name;
    const label = row.querySelector("span");
    const progress = row.querySelector("i");
    elements.uploadQueue.prepend(row);
    const request = new XMLHttpRequest();
    request.open("POST", "/api/shared/files");
    request.responseType = "json";
    request.setRequestHeader("X-Client-File-Id", requestId);
    request.setRequestHeader("X-File-Size", String(file.size));
    request.setRequestHeader("X-Lan-Share", "1");
    request.upload.addEventListener("progress", (event) => {
      if (!event.lengthComputable) return;
      const percent = Math.min(99, Math.round((event.loaded / event.total) * 100));
      progress.style.width = `${percent}%`;
      label.textContent = `${percent}%`;
    });
    const offerRetry = () => {
      if (row.querySelector('button')) return;
      const retry = document.createElement('button'); retry.className = 'button quiet'; retry.textContent = '重试上传';
      retry.onclick = () => { row.remove(); uploadFile(file, requestId); }; row.append(retry);
    };
    request.addEventListener("load", () => {
      const success = request.status >= 200 && request.status < 300;
      const fileInfo = request.response?.file;
      const error = request.response?.error;
      if (success && fileInfo?.available === true && fileInfo.downloadUrl) {
        progress.style.width = "100%";
        label.textContent = "共享区已保存";
        scheduleFeedRefresh();
        window.setTimeout(() => row.remove(), 1600);
        resolve(true);
      } else {
        row.classList.add("failed");
        if (error === "file_unavailable" || (success && fileInfo?.available === false)) {
          label.textContent = "原文件缺失或不完整，请恢复原件或重新选择文件发布";
        } else if (error === "storage_limit_reached") {
          label.textContent = "共享区剩余配额不足，请释放空间后重试";
        } else if (error === "disk_space_low") {
          label.textContent = "NAS 可用空间不足，请释放空间后重试";
        } else if (request.status === 507) {
          label.textContent = "存储暂不可写，请检查 NAS 可用空间后重试";
        } else if (request.status === 410) {
          label.textContent = "原记录已删除，请重新选择文件发布";
        } else if (request.status === 413) {
          label.textContent = state.uploadLimitLabel
            ? `文件超过 ${state.uploadLimitLabel}` : "文件超过服务允许的单文件大小";
        } else {
          label.textContent = success ? "未能确认文件已保存，请重试" : "上传失败";
        }
        if (request.status !== 410 && request.status !== 413) offerRetry();
        toast(`${file.name} 上传失败`, "error");
        resolve(false);
      }
    });
    request.addEventListener("error", () => {
      row.classList.add("failed");
      label.textContent = "网络中断";
      offerRetry();
      toast(`${file.name} 上传中断`, "error");
      resolve(false);
    });
    const form = new FormData();
    form.append("file", file, file.name);
    request.send(form);
  });
}

async function uploadFiles(files) {
  const queue = Array.from(files);
  for (const file of queue) await uploadFile(file);
  elements.fileInput.value = "";
}

async function copyText() {
  const value=elements.sharedNote.value;
  if (!value) return toast("共享便签是空的");
  return copyValue(value);
}

async function deleteItem(itemId) {
  const item = state.feed.find((candidate) => candidate.id === itemId);
  if (!item || !window.confirm(`从共享架删除“${item.name}”？\n\n这个操作会删除服务器上的文件。`)) return;
  try {
    const response = await fetchWithTimeout(`/api/items/${itemId}`, { method: "DELETE", headers: WRITE_HEADERS });
    if (!response.ok) throw new Error("delete");
    const result = await response.json();
    if (result.cleanupFailed) {
      window.alert("记录已移除，原件清理失败。请检查 NAS 服务日志。");
    } else {
      toast("文件已删除");
    }
  } catch { return toast("删除结果未确认，请刷新后检查", "error"); }
  scheduleFeedRefresh();
}

elements.sharedNote.addEventListener("input", () => {
  state.dirty = true;
  preserveNoteDraft();
  setSaveState("有新修改");
  updateNoteMeta();
  scheduleSave();
});
elements.sharedNote.addEventListener("blur", () => saveNote());
elements.copyNote.addEventListener("click", copyText);
elements.clearNote.addEventListener("click", () => {
  if (!elements.sharedNote.value || !window.confirm("清空共享文字？")) return;
  elements.sharedNote.value = "";
  state.dirty = true;
  updateNoteMeta();
  saveNote();
});
elements.useRemote.addEventListener("click", () => {
  if (!state.remoteConflict) return;
  applyNote(state.remoteConflict, { flash: true });
  state.remoteConflict = null;
  elements.conflict.hidden = true;
  storageRemove("localStorage", "lanShareDraft");
});
elements.keepLocal.addEventListener("click", () => {
  if (!state.remoteConflict) return;
  state.note = state.remoteConflict;
  state.remoteConflict = null;
  elements.conflict.hidden = true;
  state.dirty = true;
  saveNote({ force: true });
});
elements.dropzone.addEventListener("click", () => elements.fileInput.click());
elements.fileInput.addEventListener("change", () => uploadFiles(elements.fileInput.files));
for (const eventName of ["dragenter", "dragover"]) {
  elements.dropzone.addEventListener(eventName, (event) => {
    event.preventDefault();
    elements.dropzone.classList.add("dragging");
  });
}
for (const eventName of ["dragleave", "drop"]) {
  elements.dropzone.addEventListener(eventName, (event) => {
    event.preventDefault();
    elements.dropzone.classList.remove("dragging");
  });
}
elements.dropzone.addEventListener("drop", (event) => uploadFiles(event.dataTransfer.files));
document.addEventListener("paste", (event) => {
  const files = Array.from(event.clipboardData?.files || []);
  if (files.length) {
    event.preventDefault();
    uploadFiles(files);
  }
});
elements.itemsList.addEventListener("click", (event) => {
  const button = event.target.closest(".delete-item");
  if (button) deleteItem(button.dataset.itemId);
});
elements.clearAll.addEventListener("click", async () => {
  if (!window.confirm("清空公共共享区里已保存的全部图片和文件？\n\n包括未加载或搜索结果之外的文件，将从服务器删除，无法撤销。文字和原有设备传输记录会保留。")) return;
  elements.clearAll.disabled = true;
  try {
    const response = await fetchWithTimeout("/api/items/clear", {
      method: "POST",
      headers: { ...WRITE_HEADERS, "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: true }),
    });
    if (!response.ok) throw new Error("clear");
    const result = await response.json();
    if (result.cleanupFailed) {
      window.alert(`已移除 ${result.deleted} 条文件记录，但有 ${result.cleanupFailed} 个原文件未能删除，请检查 NAS 服务日志。`);
    } else {
      toast(result.deleted ? `已清空 ${result.deleted} 个文件` : "没有需要清空的文件");
    }
    scheduleFeedRefresh();
  } catch { toast("清空结果未确认，请刷新后检查", "error"); }
  finally { elements.clearAll.disabled = false; }
});
window.addEventListener("beforeunload", () => {
  if (state.dirty) preserveNoteDraft();
});

const localDraft = storageGet("localStorage", "lanShareDraft");
if (localDraft !== null) {
  elements.sharedNote.value = localDraft;
  state.dirty = true;
  setSaveState("发现未发送的本机草稿");
  updateNoteMeta();
}
connectWebSocket();


async function refreshFeed(append = false) {
  if (append && state.nextBefore == null) return;
  const epoch = ++state.feedEpoch;
  const query = elements.sharedSearch.value.trim();
  if (append && query !== state.feedQuery) append = false;
  const wasExpanded = query === state.feedQuery && state.feedExpanded;
  // Preserve the history already opened by the user when a new entry arrives.
  const oldest = !append && wasExpanded
    ? state.feed.reduce((value, entry) => Math.min(value, entry.seq || Infinity), Infinity) : null;
  const params = new URLSearchParams({limit:'50', q:query});
  if (append) params.set('before', state.nextBefore);
  elements.loadSharedMore.disabled = true;
  try {
    const entries = [];
    let nextBefore;
    do {
      const response = await fetchWithTimeout('/api/shared?' + params);
      if (!response.ok) throw new Error('feed');
      const page = await response.json();
      if (epoch !== state.feedEpoch) return;
      entries.push(...page.entries);
      nextBefore = page.nextBefore;
      if (append || oldest == null || nextBefore == null || nextBefore <= oldest || !page.entries.length) break;
      params.set('before', nextBefore);
    } while (true);
    state.feed = append ? [...new Map([...state.feed, ...entries].map(x => [x.id,x])).values()] : entries;
    state.feedExpanded = append || wasExpanded;
    state.feedQuery = query;
    state.nextBefore = nextBefore;
    renderItems(); elements.loadSharedMore.hidden = nextBefore == null;
  } catch { if (epoch === state.feedEpoch) elements.itemsSummary.textContent = '读取共享内容失败，请刷新重试'; }
  finally { if (epoch === state.feedEpoch) elements.loadSharedMore.disabled = false; }
}

async function copyValue(value) {
  try { await navigator.clipboard.writeText(value); toast('文字已复制'); }
  catch {
    const area = document.createElement('textarea'); area.value = value; area.className = 'copy-fallback';
    document.body.append(area); area.focus(); area.select();
    let ok = false; try { ok = document.execCommand('copy'); } catch {}
    if (ok) { area.remove(); toast('文字已复制'); }
    else { toast('请按 Ctrl+C 复制已选文字'); area.addEventListener('blur', () => area.remove(), {once:true}); }
  }
}

async function deleteSharedEntry(item) {
  if (!confirm('从公共共享区删除这条文字？其他设备也将不再看到它。')) return;
  try {
    const response = await fetchWithTimeout('/api/shared/entries/'+encodeURIComponent(item.id), {method:'DELETE',headers:WRITE_HEADERS});
    if (!response.ok) throw new Error('delete');
  } catch { return toast('删除失败，请重试','error'); }
  scheduleFeedRefresh();
}
let messageRequest = null;
try { messageRequest = JSON.parse(storageGet('localStorage', 'lanShareMessageDraft') || 'null'); } catch {}
if (messageRequest?.text) elements.publicMessage.value = messageRequest.text;
elements.publicMessage.addEventListener('input', () => {
  messageRequest = {clientRequestId:createSourceId(),text:elements.publicMessage.value};
  try { storageSet('localStorage', 'lanShareMessageDraft',JSON.stringify(messageRequest)); } catch {}
});
elements.publishMessage.addEventListener('click', async () => {
  const value = elements.publicMessage.value;
  if (!value.trim()) return toast('先输入要发布的文字');
  if (!messageRequest || messageRequest.text !== value) messageRequest = {clientRequestId:createSourceId(),text:value};
  const sending = {...messageRequest};
  elements.publishMessage.disabled = true; elements.messageStatus.textContent = '正在发布';
  try {
    const r = await fetchWithTimeout('/api/shared/texts',{method:'POST',headers:{...WRITE_HEADERS,'Content-Type':'application/json'},body:JSON.stringify(sending)});
    if (!r.ok) throw new Error('publish');
    if (elements.publicMessage.value === value) {
      elements.publicMessage.value = ''; messageRequest = null;
      try { storageRemove('localStorage', 'lanShareMessageDraft'); } catch {}
    }
    elements.messageStatus.textContent = '共享区已保存'; refreshFeed();
  } catch { elements.messageStatus.textContent = '发布失败，草稿保留，可再次点击重试'; }
  finally { elements.publishMessage.disabled = false; }
});
elements.loadSharedMore.addEventListener('click', () => refreshFeed(true));
let sharedSearchTimer;
elements.sharedSearch.addEventListener('input', () => { clearTimeout(sharedSearchTimer); sharedSearchTimer=setTimeout(() => refreshFeed(),200); });
