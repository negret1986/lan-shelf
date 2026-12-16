"""Check or explicitly enroll an existing LAN Share data volume before serving."""
import argparse
import fcntl
import os
import re
import sqlite3
import stat
import uuid
from contextlib import closing
from pathlib import Path

from . import blob_store, public_shelf, volume_storage

MARKER = ".lan-share-volume"
DATABASES = {
    public_shelf.DATABASE: {"shared_note": "singleton,content,version,updated_at",
                          "shared_items": "id,original_name,stored_name,mime_type,size,created_at"},
    volume_storage.DATABASE: {"devices": "id,token_hash", "files": "id,owner_id,size,sha256",
                             "transfers": "seq,id,sender_id"},
}
FOLDERS = (public_shelf.UPLOADS, volume_storage.UPLOADS)


def expected_id():
    return os.environ.get("LAN_SHARE_VOLUME_ID", "lan-share-local")


def identity_bytes(identity):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identity):
        raise ValueError("Invalid LAN_SHARE_VOLUME_ID")
    return (identity + "\n").encode("ascii")


def check_layout(root):
    # Check existing names before SQLite initialization or directory chmod.
    for name in FOLDERS + ("upload_recovery",):
        path = root / name
        if os.path.lexists(path) and not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError(f"Unsafe data directory: {name}")
    for name in DATABASES:
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = root / (name + suffix)
            if os.path.lexists(path):
                blob_store.check_regular(path.lstat())


def check_databases(root):
    check_layout(root)
    for folder in FOLDERS:
        if not (root / folder).is_dir():
            raise ValueError(f"Missing attachment directory: {folder}")
    for name in DATABASES:
        if not (root / name).is_file():
            raise ValueError(f"Missing database: {name}")
    for name, tables in DATABASES.items():
        uri = (root / name).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            found = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, columns in tables.items():
                if table not in found:
                    raise ValueError(f"Incorrect database schema: {name}")
                db.execute(f"SELECT {columns} FROM {table} LIMIT 0")


def check_volume(root, identity):
    expected = identity_bytes(identity)
    with blob_store.directory(root) as fd, blob_store.open_blob(fd, MARKER) as marker:
        if marker.read(len(expected) + 1) != expected:
            raise ValueError("Volume identity mismatch")
    check_databases(root)


def enroll(root, identity=None, *, initialize=False):
    identity = expected_id() if identity is None else identity
    root = Path(root)
    expected = identity_bytes(identity)
    if initialize:
        root.mkdir(parents=True, exist_ok=True)
    with blob_store.directory(root) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if initialize:
            if os.listdir(fd):
                raise ValueError("Initialization requires an empty directory")
            public_shelf.PublicShelf(root).initialize()
            volume_storage.VolumeStorage(root)
        if os.path.lexists(root / MARKER):
            check_volume(root, identity)
            return
        check_databases(root)
        temporary = f".volume-{uuid.uuid4().hex}.tmp"
        with blob_store.create_partial(fd, temporary) as marker:
            try:
                marker.write(expected)
                marker.flush()
                os.fsync(marker.fileno())
                os.replace(temporary, MARKER, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            finally:
                try:
                    os.unlink(temporary, dir_fd=fd)
                except FileNotFoundError:
                    pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("check", "adopt", "init"))
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("DATA_DIR", "/data")))
    parser.add_argument("--id", default=expected_id())
    args = parser.parse_args()
    try:
        if args.operation == "check":
            check_volume(args.data_dir, args.id)
        else:
            enroll(args.data_dir, args.id, initialize=args.operation == "init")
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"Volume check failed: {error}\n")


if __name__ == "__main__":
    main()
