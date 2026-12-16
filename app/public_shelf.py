"""Public shelf schema, file projections and bounded history reads."""
from __future__ import annotations

import json
import logging
import sqlite3
from enum import Enum, auto
from pathlib import Path

from . import blob_store, history_search, storage_usage

LOG = logging.getLogger(__name__)
DATABASE = "lan-share.sqlite3"
UPLOADS = "uploads"
SAFE_PREVIEW_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif"})
PAGE_BYTES = 7 * 1024**2
# A single joined row shape for history pages and idempotent replays.
ENTRY_COLUMNS = "e.id AS entry_id, e.seq, e.kind, e.content, e.created_at AS entry_created_at, " \
                "f.id, f.original_name, f.stored_name, f.mime_type, f.size, f.sha256, f.created_at"
JOIN_FILES = "LEFT JOIN shared_items f ON f.id=e.file_id"


class Removal(Enum):
    FILE = auto()
    ENTRY = auto()
    ALL_FILES = auto()


def cleanup_files(fd, names) -> int:
    """Best-effort unlink of discarded originals or uncommitted upload bytes."""
    failed = 0
    for name in names:
        try:
            blob_store.remove_blob(fd, name)
        except (OSError, blob_store.UnsafeBlob) as error:
            failed += 1
            LOG.warning("public_file_cleanup_failed type=%s", type(error).__name__)
    return failed


class ClosingConnection(sqlite3.Connection):
    """Commit or roll back the transaction, then release SQLite descriptors."""

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class IdempotencyConflict(Exception):
    """An existing request key has a different content fingerprint."""


class EntryDeleted(Exception):
    """A matching request key points to an entry that was deleted."""


def prior_request(db, client_id, fingerprint):
    if client_id is None:
        return None
    row = db.execute("SELECT fingerprint, entry_id FROM shared_requests WHERE request_id=?",
                     (client_id,)).fetchone()
    if row is None:
        return None
    if row["fingerprint"] != fingerprint:
        raise IdempotencyConflict()
    if not db.execute("SELECT 1 FROM shared_entries WHERE id=?", (row["entry_id"],)).fetchone():
        raise EntryDeleted()
    return row["entry_id"]


def remember_file(db, item_id, created_at, client_id=None, fingerprint=None):
    db.execute("INSERT INTO shared_entries(id,kind,file_id,created_at) VALUES (?,'file',?,?)",
               (item_id, item_id, created_at))
    if client_id:
        db.execute("INSERT INTO shared_requests VALUES (?,?,?,?)", (client_id, fingerprint, item_id, created_at))


def read_note(db):
    row = db.execute("SELECT content, version, updated_at FROM shared_note WHERE singleton=1").fetchone()
    return {"content": row["content"], "version": row["version"], "updatedAt": row["updated_at"]}


class PublicShelf:
    def __init__(self, root: Path):
        self.path = root / DATABASE
        self.uploads = root / UPLOADS

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10, factory=ClosingConnection)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
        except BaseException:
            connection.close()
            raise
        return connection

    def initialize(self) -> None:
        self.uploads.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS shared_note (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    content TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT OR IGNORE INTO shared_note(singleton, content, version, updated_at)
                VALUES (1, '', 0, '1970-01-01T00:00:00.000Z');

                CREATE TABLE IF NOT EXISTS shared_items (
                    id TEXT PRIMARY KEY,
                    original_name TEXT NOT NULL,
                    stored_name TEXT NOT NULL UNIQUE,
                    mime_type TEXT NOT NULL,
                    size INTEGER NOT NULL CHECK (size >= 0),
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_shared_items_created
                ON shared_items(created_at DESC);
                """
            )
            if 'sha256' not in {r[1] for r in db.execute('PRAGMA table_info(shared_items)')}:
                db.execute('ALTER TABLE shared_items ADD COLUMN sha256 TEXT')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS shared_entries (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL CHECK(kind IN ('text','file')),
                    file_id TEXT UNIQUE REFERENCES shared_items(id) ON DELETE CASCADE,
                    content TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shared_requests (
                    request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                    entry_id TEXT NOT NULL, created_at TEXT NOT NULL
                );
            ''')
            db.execute('BEGIN IMMEDIATE')
            db.execute('''INSERT OR IGNORE INTO shared_entries(id,kind,file_id,created_at)
                SELECT id,'file',id,created_at FROM shared_items f WHERE NOT EXISTS (SELECT 1 FROM shared_entries e WHERE e.file_id=f.id)
                ORDER BY created_at,id''')
            storage_usage.install_total(db, 'shared_items', 'size', '{row}.size')
            storage_usage.install_total(db, 'shared_entries', 'kind,content',
                "CASE WHEN {row}.kind='text' THEN length(CAST(coalesce({row}.content,'') AS BLOB)) ELSE 0 END")
            history_search.install(db)

    def file_payload(self, row: sqlite3.Row) -> dict:
        exists = blob_store.available(self.uploads, row["stored_name"])
        mime_type = row["mime_type"] or "application/octet-stream"
        item_id = row["id"]
        return {
            "id": item_id,
            "name": row["original_name"],
            "mimeType": mime_type,
            "size": row["size"],
            "sha256": row["sha256"] if "sha256" in row.keys() else None,
            "createdAt": row["created_at"],
            "available": exists,
            "isImage": mime_type in SAFE_PREVIEW_TYPES,
            "previewUrl": f"/api/items/{item_id}/preview" if exists and mime_type in SAFE_PREVIEW_TYPES else None,
            "downloadUrl": f"/api/items/{item_id}/download" if exists else None,
        }

    def upload_candidate(self, request_id):
        with self.connect() as db:
            return db.execute(f"""SELECT r.fingerprint, f.stored_name FROM shared_requests r
                LEFT JOIN shared_entries e ON e.id=r.entry_id {JOIN_FILES}
                WHERE r.request_id=?""", (request_id,)).fetchone()

    def replay_file(self, db, entry_id, verified_name):
        if verified_name is None:
            return None
        row = db.execute(f"""SELECT f.* FROM shared_entries e {JOIN_FILES}
            WHERE e.id=? AND e.kind='file' AND f.stored_name=?""", (entry_id, verified_name)).fetchone()
        if row is None:
            return None
        item = self.file_payload(row)
        return item if item["available"] else None

    def has_removal_target(self, scope: Removal, identifier: str) -> bool:
        """Look up a single deletion target without reserving the database for writing."""
        table = {Removal.ENTRY: "shared_entries", Removal.FILE: "shared_items"}[scope]
        with self.connect() as db:
            return db.execute(f"SELECT 1 FROM {table} WHERE id=?", (identifier,)).fetchone() is not None

    def remove(self, scope: Removal, identifier: str | None = None) -> tuple[int, int]:
        """Return removed file records and failed unlinks; tombstones outlive both."""
        with blob_store.attachment_directory(self.uploads) as fd:
            with self.connect() as db:
                # An independent SQLite writer cannot change the selection before DELETE.
                db.execute("BEGIN IMMEDIATE")
                if scope is Removal.ENTRY:
                    entry = db.execute("SELECT kind, file_id FROM shared_entries WHERE id=?",
                                       (identifier,)).fetchone()
                    if entry is None:
                        return 0, 0
                    if entry["kind"] == "text":
                        db.execute("DELETE FROM shared_entries WHERE id=?", (identifier,))
                        return 0, 0
                    identifier = entry["file_id"]

                # Clearing is an explicit operation. A missing ID can never select all files.
                where, params = ("", ()) if scope is Removal.ALL_FILES else (" WHERE id=?", (identifier,))
                names = [r[0] for r in db.execute("SELECT stored_name FROM shared_items" + where, params)]
                for name in names:
                    blob_store.inspect_blob(fd, name)
                if names:
                    db.execute("DELETE FROM shared_items" + where, params)
            return len(names), cleanup_files(fd, names)

    def snapshot(self, *, include_files=True):
        with self.connect() as db:
            state = {"note": read_note(db)}
            if include_files:
                rows = db.execute("SELECT id, original_name, stored_name, mime_type, size, sha256, created_at "
                                  "FROM shared_items ORDER BY created_at DESC, id DESC")
                state["items"] = [self.file_payload(row) for row in rows]
            return state

    def _entry_payload(self, row):
        if row["kind"] == "text":
            return {"id": row["entry_id"], "seq": row["seq"], "kind": "text",
                    "text": row["content"], "createdAt": row["entry_created_at"]}
        if row["id"] is None:
            return None
        return dict(self.file_payload(row), kind="file", seq=row["seq"], text=None)

    def entry(self, db, entry_id):
        row = db.execute(f"SELECT {ENTRY_COLUMNS} FROM shared_entries e {JOIN_FILES} WHERE e.id=?",
                         (entry_id,)).fetchone()
        return self._entry_payload(row) if row else None

    def feed_page(self, query, before, limit):
        with self.connect() as db:
            # Vocabulary lookup and page rows must see the same committed history.
            db.execute("BEGIN")
            match = history_search.candidates(db, query)
            if match == "":
                return b'{"entries":[],"nextBefore":null}'
            source = "shared_entries e"
            seq = "e.seq"
            args = []
            if match:
                source = "shared_search(?) hit CROSS JOIN shared_entries e ON e.seq=hit.rowid"
                seq = "hit.rowid"
                args.append(match)
            conditions = []
            if before is not None:
                conditions.append(seq + " < ?")
                args.append(before)
            if query:
                escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                conditions.append("(e.content LIKE ? ESCAPE '\\' OR f.original_name LIKE ? ESCAPE '\\')")
                args.extend(["%" + escaped + "%"] * 2)
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            rows = db.execute(f"""SELECT {ENTRY_COLUMNS} FROM {source} {JOIN_FILES}
                {where} ORDER BY {seq} DESC LIMIT ?""", [*args, limit + 1])
            # Encode one bounded page while the read snapshot is open.
            entries = []
            size = 128  # Allow for the envelope and cursor.
            last_seq = None
            more = False
            for row in rows:
                if len(entries) == limit:
                    more = True
                    break
                item = self._entry_payload(row)
                if item is None:
                    continue
                encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if entries and size + len(encoded) + 1 > PAGE_BYTES:
                    more = True
                    break
                entries.append(encoded)
                size += len(encoded) + 1
                last_seq = row["seq"]
        cursor = json.dumps(last_seq if more else None).encode("ascii")
        return b'{"entries":[' + b",".join(entries) + b'],"nextBefore":' + cursor + b"}"
