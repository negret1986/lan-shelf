"""Filesystem operations on a single attachment directory (Linux and macOS)."""
import errno
import os
import stat
from contextlib import contextmanager


class UnsafeBlob(ValueError):
    pass


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def directory(path):
    fd = os.open(path, DIR_FLAGS)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def child_directory(parent_fd, name):
    fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def attachment_directory(path):
    with directory(path.parent) as root, child_directory(root, path.name) as fd:
        yield fd


def check_name(name):
    if (not isinstance(name, str) or name in ("", ".", "..") or
            "/" in name or "\\" in name or "\x00" in name or len(os.fsencode(name)) > 255):
        raise UnsafeBlob("Invalid attachment storage name")


def check_regular(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UnsafeBlob("Attachment must be a regular file with a single link")


def inspect_blob(fd, name):
    check_name(name)
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    check_regular(info)
    return True


def available(path, name):
    try:
        with attachment_directory(path) as fd:
            return inspect_blob(fd, name)
    except (UnsafeBlob, OSError):
        return False


def open_blob(fd, name):
    if not inspect_blob(fd, name):
        raise FileNotFoundError(name)
    try:
        raw = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise UnsafeBlob("Attachment is a symbolic link") from error
        raise
    try:
        check_regular(os.fstat(raw))
        return os.fdopen(raw, "rb")
    except BaseException:
        os.close(raw)
        raise


def create_partial(fd, name):
    return os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=fd), "wb")


def publish(directory_path, fd, partial, final):
    # A long upload can outlive a renamed storage directory. Publish only into the
    # directory still attached at the configured location.
    with attachment_directory(directory_path) as current:
        if not os.path.samestat(os.fstat(fd), os.fstat(current)):
            raise OSError(errno.ESTALE, "Attachment directory changed during upload")
    if not inspect_blob(fd, partial):
        raise FileNotFoundError(partial)
    os.replace(partial, final, src_dir_fd=fd, dst_dir_fd=fd)


def remove_blob(fd, name):
    if inspect_blob(fd, name):
        os.unlink(name, dir_fd=fd)
