"""A small S3 test double for the upload tests (spec 049).

It speaks the few operations Sahifa uses over the S3 REST API: PUT, HEAD, GET (with `Range`),
DELETE and ListObjectsV2 (with a continuation token), in memory, served by `http.server` in a
thread on 127.0.0.1. It records the method and path of every request and the `Authorization`
header of each, and it does not verify signatures: the signing itself is compared with a
fixed reference signature in the tests.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape


@dataclass
class FakeObject:
    data: bytes
    modified: float  # seconds since the epoch


def _etag(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()  # an ETag of the test double, not a security hash


def _stamp(modified: float) -> str:
    return datetime.fromtimestamp(modified, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


@dataclass
class FakeS3:
    """One bucket in memory; `bucket` is its name, objects are keyed by bucket-relative key."""

    bucket: str
    host: str
    port: int
    objects: dict[str, FakeObject] = field(default_factory=dict)
    requests: list[tuple[str, str]] = field(default_factory=list)
    authorizations: list[str] = field(default_factory=list)
    headers_seen: list[dict[str, str]] = field(default_factory=list)
    fail_puts: bool = False
    page_size: int = 1000
    lock: threading.Lock = field(default_factory=threading.Lock)
    _server: ThreadingHTTPServer | None = None

    @property
    def endpoint(self) -> str:
        return f"http://{self.host}:{self.port}"

    def put(self, key: str, data: bytes, age_s: float = 0) -> None:
        """Seed an object (for the clean-up tests); `age_s` moves its Last-Modified back."""
        with self.lock:
            self.objects[key] = FakeObject(data=data, modified=time.time() - age_s)

    def age(self, key: str, seconds: float) -> None:
        with self.lock:
            self.objects[key].modified = time.time() - seconds

    def keys(self) -> list[str]:
        with self.lock:
            return sorted(self.objects)

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    fake: FakeS3


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeS3/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def s3(self) -> FakeS3:
        server: _Server = self.server  # type: ignore[assignment]
        return server.fake

    def log_message(self, format: str, *args: object) -> None:
        return  # quiet

    # -- helpers -------------------------------------------------------------------------------

    def _split(self) -> tuple[str, str, dict[str, list[str]]]:
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        query = parse_qs(parts.query, keep_blank_values=True)
        if path.startswith("/"):
            path = path[1:]
        bucket, _, key = path.partition("/")
        return bucket, key, query

    def _record(self) -> None:
        self.s3.requests.append((self.command, self.path))
        self.s3.authorizations.append(self.headers.get("Authorization", ""))
        self.s3.headers_seen.append({name.lower(): value for name, value in self.headers.items()})

    def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if body or "Content-Length" not in (headers or {}):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, code: str) -> None:
        body = (
            f'<?xml version="1.0" encoding="UTF-8"?><Error><Code>{code}</Code>'
            f"<Message>{code}</Message></Error>"
        ).encode()
        self._send(status, body, {"Content-Type": "application/xml"})

    def _object(self, key: str) -> FakeObject | None:
        with self.s3.lock:
            return self.s3.objects.get(key)

    # -- methods -------------------------------------------------------------------------------

    def do_PUT(self) -> None:
        self._record()
        bucket, key, _query = self._split()
        if self.s3.fail_puts:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._error(500, "InternalError")
            return
        if bucket != self.s3.bucket or not key:
            self._error(404, "NoSuchBucket")
            return
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else b""
        with self.s3.lock:
            self.s3.objects[key] = FakeObject(data=data, modified=time.time())
        etag = hashlib.md5(data).hexdigest()
        self._send(200, b"", {"ETag": f'"{etag}"'})

    def do_HEAD(self) -> None:
        self._record()
        _bucket, key, _query = self._split()
        item = self._object(key)
        if item is None:
            self._send(404, b"", {"Content-Length": "0"})
            return
        etag = hashlib.md5(item.data).hexdigest()
        self._send(
            200,
            b"",
            {
                "Content-Length": str(len(item.data)),
                "ETag": f'"{etag}"',
                "Content-Type": "application/octet-stream",
            },
        )

    def do_GET(self) -> None:
        self._record()
        bucket, key, query = self._split()
        if bucket != self.s3.bucket:
            self._error(404, "NoSuchBucket")
            return
        if "list-type" in query:
            self._list(query)
            return
        item = self._object(key)
        if item is None:
            self._error(404, "NoSuchKey")
            return
        etag = hashlib.md5(item.data).hexdigest()
        total = len(item.data)
        wanted = self.headers.get("Range")
        if wanted and wanted.startswith("bytes="):
            first, _, last = wanted[len("bytes=") :].partition("-")
            start = int(first) if first else 0
            end = int(last) if last else total - 1
            end = min(end, total - 1)
            chunk = item.data[start : end + 1]
            self._send(
                206,
                chunk,
                {
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "ETag": f'"{etag}"',
                    "Content-Type": "application/octet-stream",
                },
            )
            return
        self._send(200, item.data, {"ETag": f'"{etag}"', "Content-Type": "application/octet-stream"})

    def _list(self, query: dict[str, list[str]]) -> None:
        prefix = (query.get("prefix") or [""])[0]
        token = (query.get("continuation-token") or [""])[0]
        start = int(token) if token.isdigit() else 0
        with self.s3.lock:
            matching = sorted(k for k in self.s3.objects if k.startswith(prefix))
            page = matching[start : start + self.s3.page_size]
            rows = [(k, self.s3.objects[k]) for k in page]
        truncated = start + self.s3.page_size < len(matching)
        contents = "".join(
            "<Contents>"
            f"<Key>{escape(key)}</Key>"
            f"<LastModified>{_stamp(obj.modified)}</LastModified>"
            f'<ETag>"{_etag(obj.data)}"</ETag>'
            f"<Size>{len(obj.data)}</Size><StorageClass>STANDARD</StorageClass></Contents>"
            for key, obj in rows
        )
        next_token = (
            f"<NextContinuationToken>{start + self.s3.page_size}</NextContinuationToken>" if truncated else ""
        )
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Name>{escape(self.s3.bucket)}</Name><Prefix>{escape(prefix)}</Prefix>"
            f"<KeyCount>{len(rows)}</KeyCount><MaxKeys>{self.s3.page_size}</MaxKeys>"
            f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>{next_token}{contents}"
            "</ListBucketResult>"
        ).encode()
        self._send(200, body, {"Content-Type": "application/xml"})

    def do_DELETE(self) -> None:
        self._record()
        bucket, key, _query = self._split()
        if bucket != self.s3.bucket:
            self._error(404, "NoSuchBucket")
            return
        with self.s3.lock:
            self.s3.objects.pop(key, None)
        self._send(204, b"", {"Content-Length": "0"})


def start_fake_s3(bucket: str = "lake", page_size: int = 1000) -> FakeS3:
    """Start the double on a free port of 127.0.0.1; call `close()` when done."""
    fake = FakeS3(bucket=bucket, host="127.0.0.1", port=0, page_size=page_size)
    server = _Server((fake.host, 0), _Handler)
    server.fake = fake
    fake.port = server.server_address[1]
    fake._server = server
    threading.Thread(target=server.serve_forever, name="fake-s3", daemon=True).start()
    return fake
