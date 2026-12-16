"""Storage shared by the web shelf and retained device history."""
from __future__ import annotations

import fcntl
import logging
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from . import blob_store, public_shelf, storage_usage

LOG = logging.getLogger(__name__)
DATABASE = "device_share.sqlite3"
UPLOADS = "device_uploads"
DEFAULT_MAX_UPLOAD = 10 * 1024**3
DEFAULT_MAX_TOTAL = 100 * 1024**3


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@contextmanager
def recovery_directory(parent, name):
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    with blob_store.child_directory(parent, name) as child:
        if os.fstat(child).st_dev != os.fstat(parent).st_dev:
            raise RuntimeError("Upload recovery must stay on the data volume")
        os.fchmod(child, 0o700)
        yield child


class VolumeStorage:
    """Own the retained database, shared write budget and data-directory lease."""

    def __init__(self, data_dir: str | Path, *, max_upload: int = DEFAULT_MAX_UPLOAD, max_total: int = DEFAULT_MAX_TOTAL):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / DATABASE
        self.uploads = self.data_dir / UPLOADS
        self.max_upload, self.max_total = max_upload, max_total
        self.staged_bytes = 0
        self._committed_bytes = None
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.uploads.mkdir(mode=0o700, exist_ok=True)
        with blob_store.attachment_directory(self.uploads) as fd:
            os.fchmod(fd, 0o700)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.fchmod(descriptor, 0o600)
        os.close(descriptor)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, platform TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE, can_manage INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, revoked_at TEXT
                );
                CREATE TABLE IF NOT EXISTS pairings (
                    code_hash TEXT PRIMARY KEY, expires_at TEXT NOT NULL, used_at TEXT,
                    created_by TEXT REFERENCES devices(id)
                );
                CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES devices(id),
                    client_file_id TEXT, name TEXT NOT NULL, mime_type TEXT NOT NULL,
                    size INTEGER NOT NULL CHECK(size >= 0), sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL, UNIQUE(owner_id, client_file_id)
                );
                CREATE TABLE IF NOT EXISTS transfers (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                    sender_id TEXT NOT NULL REFERENCES devices(id), client_request_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL, text TEXT, auto_clipboard INTEGER NOT NULL,
                    created_at TEXT NOT NULL, UNIQUE(sender_id, client_request_id)
                );
                CREATE TABLE IF NOT EXISTS transfer_files (
                    transfer_id TEXT NOT NULL REFERENCES transfers(id), file_id TEXT NOT NULL REFERENCES files(id),
                    position INTEGER NOT NULL, PRIMARY KEY(transfer_id, file_id)
                );
                CREATE TABLE IF NOT EXISTS recipients (
                    transfer_id TEXT NOT NULL REFERENCES transfers(id), device_id TEXT NOT NULL REFERENCES devices(id),
                    status TEXT NOT NULL DEFAULT 'pending', updated_at TEXT NOT NULL,
                    position INTEGER NOT NULL, PRIMARY KEY(transfer_id, device_id)
                );
                CREATE INDEX IF NOT EXISTS idx_recipients_device_status ON recipients(device_id, status, transfer_id);
                CREATE INDEX IF NOT EXISTS idx_files_owner ON files(owner_id);
                CREATE INDEX IF NOT EXISTS idx_transfer_files_file ON transfer_files(file_id);
                CREATE INDEX IF NOT EXISTS idx_transfers_sender_seq ON transfers(sender_id, seq);
            """)
            db.execute("BEGIN IMMEDIATE")
            storage_usage.install_total(db, "files", "size", "{row}.size")
        self.path.chmod(0o600)

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def used_bytes(self) -> int:
        with self.connect() as db:
            return db.execute("SELECT bytes FROM storage_totals WHERE source='files'").fetchone()[0]

    def public_used_bytes(self) -> int:
        public_path = self.data_dir / public_shelf.DATABASE
        if not public_path.is_file():
            return 0
        db = sqlite3.connect(public_path, timeout=10)
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_totals'").fetchone():
                return db.execute("SELECT SUM(bytes) FROM storage_totals").fetchone()[0]
            # Older public databases may predate the transactional quota counters.
            total = db.execute("SELECT COALESCE(SUM(size),0) FROM shared_items").fetchone()[0]
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_entries'").fetchone():
                total += db.execute("SELECT COALESCE(SUM(length(CAST(content AS BLOB))),0) FROM shared_entries WHERE kind='text'").fetchone()[0]
            return total
        finally:
            db.close()

    def upload_room(self, *, refresh: bool = False) -> int:
        """Logical bytes available to new writes, including concurrent web uploads."""
        committed = self._committed_bytes
        if refresh or committed is None:
            committed = self.public_used_bytes() + self.used_bytes()
            self._committed_bytes = committed
        return self.max_total - committed - self.staged_bytes

    def cached_upload_room(self) -> int | None:
        committed = self._committed_bytes
        return None if committed is None else self.max_total - committed - self.staged_bytes

    def quota_changed(self) -> None:
        self._committed_bytes = None

    @contextmanager
    def lease(self, shelf: public_shelf.PublicShelf):
        """Hold the historical lock name across recovery and all subsequent serving."""
        fd = os.open(self.data_dir / ".device_share.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("The device data directory already has a running server") from None
            with self.connect() as db:
                committed_ids = {row[0] for row in db.execute("SELECT id FROM files")}
            with shelf.connect() as db:
                public_names = {row[0] for row in db.execute("SELECT stored_name FROM shared_items")}
            recovered = 0
            unsafe = 0

            with blob_store.directory(self.data_dir) as root:
                for label, folder, committed in [
                    ("private", self.uploads.name, committed_ids),
                    ("public", shelf.uploads.name, public_names),
                ]:
                    with blob_store.child_directory(root, folder) as source:
                        for name in committed:
                            try:
                                blob_store.inspect_blob(source, name)
                            except blob_store.UnsafeBlob:
                                unsafe += 1
                        for name in os.listdir(source):
                            if name in committed or not re.fullmatch(r"(?:[0-9a-f]{32}|\.[0-9a-f]{32}\.part)", name):
                                continue
                            try:
                                if not blob_store.inspect_blob(source, name):
                                    continue
                            except blob_store.UnsafeBlob:
                                unsafe += 1
                                continue
                            with recovery_directory(root, "upload_recovery") as recovery:
                                with recovery_directory(recovery, label) as dest:
                                    os.rename(name, f"{name}.{uuid.uuid4().hex}", src_dir_fd=source, dst_dir_fd=dest)
                                    os.fsync(dest)
                            recovered += 1
            if unsafe:
                LOG.warning("unsafe_restored_attachments count=%d; inspect the restored volume", unsafe)
            if recovered:
                LOG.info("upload_recovery preserved_uncommitted=%d", recovered)
            yield
        finally:
            os.close(fd)
