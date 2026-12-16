"""Attachment names, MIME handling and range-capable downloads for public attachments."""
import re
import unicodedata
from urllib.parse import quote, unquote

from aiohttp import web

from . import blob_store

CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
MIME_PATTERN = re.compile(r"^[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+$")


def media_type(value: str | None) -> str:
    mime = (value or "").split(";", 1)[0].strip().lower()
    if len(mime) <= 127 and MIME_PATTERN.fullmatch(mime):
        return mime
    return "application/octet-stream"


def clean_filename(value: str | None) -> str:
    name = unicodedata.normalize("NFKC", unquote(value or "未命名文件"))
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = CONTROL_CHARS.sub("", name).strip().strip(".")
    return (name or "未命名文件")[:200]


def content_disposition(kind: str, filename: str) -> str:
    ascii_name = filename.encode("ascii", "ignore").decode() or "download"
    ascii_name = ascii_name.replace('"', "'")
    return f'{kind}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'


class AttachmentResponse(web.FileResponse):
    """Keep the verified inode open through aiohttp's conditional/range send."""
    def __init__(self, source):
        self.source = source
        super().__init__(f"/dev/fd/{source.fileno()}")

    async def prepare(self, request):
        if self.source.closed:
            return await web.StreamResponse.prepare(self, request)
        try:
            return await super().prepare(request)
        finally:
            self.source.close()


def attachment_response(directory, name):
    try:
        with blob_store.attachment_directory(directory) as fd:
            return AttachmentResponse(blob_store.open_blob(fd, name))
    except (FileNotFoundError, NotADirectoryError, blob_store.UnsafeBlob):
        raise web.HTTPGone(text='{"error":"file_unavailable"}', content_type="application/json") from None
