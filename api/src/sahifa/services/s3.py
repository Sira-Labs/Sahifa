"""Objects in an S3 bucket (spec 049, spec 051): signing and the few operations Sahifa needs.

The api stores an uploaded file with PUT, lists a prefix (ListObjectsV2), reads a backup
with GET and deletes an object; everything is signed with AWS Signature Version 4. The
location, its options and the `<PREFIX>_*` variables that hold the keys are the ones of
spec 032, so the api, the worker, the backup command and a source connection name the same
credentials. A key and a signature are never logged and never appear in an error message.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit
from xml.etree import ElementTree

import anyio
import httpx
from sahifa_core.connectors.remote import S3Access, parse
from sahifa_core.errors import UsageError

S3 = "s3://"
ALGORITHM = "AWS4-HMAC-SHA256"
SERVICE = "s3"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
CHUNK = 1024 * 1024
TIMEOUT = httpx.Timeout(60.0, connect=10.0)


class StorageError(Exception):
    """An S3 request failed. The message names the operation and the HTTP status, not a key."""


def _quote(value: str) -> str:
    return quote(value, safe="-_.~")


def _quote_path(key: str) -> str:
    return "/".join(_quote(part) for part in key.split("/"))


def _canonical_query(query: str) -> str:
    pairs = parse_qsl(query, keep_blank_values=True)
    return "&".join(f"{_quote(name)}={_quote(value)}" for name, value in sorted(pairs))


def _hmac(key: bytes, data: str) -> bytes:
    return hmac.new(key, data.encode(), hashlib.sha256).digest()


def signing_key(secret: str, date: str, region: str) -> bytes:
    """The key of one day in one region: the chain of HMACs SigV4 derives from the secret."""
    key = _hmac(("AWS4" + secret).encode(), date)
    key = _hmac(key, region)
    key = _hmac(key, SERVICE)
    return _hmac(key, "aws4_request")


def sign(
    method: str,
    url: str,
    *,
    access: S3Access,
    payload_hash: str,
    now: datetime | None = None,
) -> dict[str, str]:
    """The headers of one S3 request: host, x-amz-date, x-amz-content-sha256, Authorization
    (and x-amz-security-token for a session token). `url` already holds its encoded path and
    canonical query; `payload_hash` is the lowercase SHA-256 of the body, or of nothing."""
    if not access.key_id or not access.secret:
        raise StorageError("S3 access needs a key and a secret")
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    date = moment.strftime("%Y%m%d")
    parts = urlsplit(url)
    headers = {"host": parts.netloc, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    if access.session_token:
        headers["x-amz-security-token"] = access.session_token
    signed = sorted(headers)
    canonical_headers = "".join(f"{name}:{headers[name].strip()}\n" for name in signed)
    canonical = "\n".join(
        [
            method,
            parts.path or "/",
            _canonical_query(parts.query),
            canonical_headers,
            ";".join(signed),
            payload_hash,
        ]
    )
    scope = f"{date}/{access.region}/{SERVICE}/aws4_request"
    to_sign = "\n".join([ALGORITHM, amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    signature = hmac.new(
        signing_key(access.secret, date, access.region), to_sign.encode(), hashlib.sha256
    ).hexdigest()
    headers["authorization"] = (
        f"{ALGORITHM} Credential={access.key_id}/{scope}, SignedHeaders={';'.join(signed)}, "
        f"Signature={signature}"
    )
    return headers


@dataclass(frozen=True)
class S3Object:
    """One object under the upload prefix; `key` is relative to that prefix."""

    key: str
    size: int
    modified: datetime | None


def _text(node: ElementTree.Element, name: str) -> str | None:
    for child in node:
        if child.tag.rsplit("}", 1)[-1] == name:
            return child.text or ""
    return None


def _list_page(body: bytes) -> tuple[list[S3Object], str | None]:
    """(objects, next continuation token or None) of one ListObjectsV2 answer."""
    # The answer comes from the bucket we signed a request to; ElementTree resolves no external
    # entities and expat limits entity expansion against the "billion laughs" attack.
    parser = ElementTree.XMLParser()  # noqa: S314
    try:
        parser.feed(body)
        root = parser.close()
    except ElementTree.ParseError as e:
        raise StorageError("S3 list answered with something that is not XML") from e
    objects: list[S3Object] = []
    for node in root:
        if node.tag.rsplit("}", 1)[-1] != "Contents":
            continue
        key = _text(node, "Key")
        if key is None:
            continue
        size = int(_text(node, "Size") or 0)
        stamp = _text(node, "LastModified")
        modified = None
        if stamp:
            try:
                modified = datetime.fromisoformat(stamp).astimezone(UTC)
            except ValueError:
                modified = None
        objects.append(S3Object(key=key, size=size, modified=modified))
    truncated = (_text(root, "IsTruncated") or "").lower() == "true"
    token = _text(root, "NextContinuationToken")
    return objects, token if truncated and token else None


@dataclass(frozen=True)
class S3Uploads:
    """The configured bucket and prefix objects are written to: uploads (spec 049),
    backups (spec 051)."""

    bucket: str
    prefix: str  # without slashes, may be ""
    options: str  # the query of SAHIFA_UPLOADS_S3 or SAHIFA_BACKUP_S3 as given, may be ""
    access: S3Access

    @classmethod
    def from_url(cls, url: str, *, what: str = "uploads") -> S3Uploads:
        """Parse `SAHIFA_UPLOADS_S3` (or a backup location, `what="backups"`); raises
        `UsageError` for a location it cannot write to."""
        text = url.strip()
        if not text.startswith(S3):
            raise UsageError(f"{what} in S3 take an s3://bucket/prefix location")
        parsed = parse(text)
        if parsed.access is None:
            raise UsageError(f"{what} in S3 take an s3://bucket/prefix location")
        if any(ch in parsed.location for ch in "*?["):
            raise UsageError(f"{what} in S3 take a folder prefix, without *, ? or [")
        if parsed.iceberg or parsed.access.key_id is None or parsed.access.secret is None:
            prefix = dict(parse_qsl(urlsplit(text).query)).get("credentials")
            needed = f"{prefix}_ACCESS_KEY_ID and {prefix}_SECRET_ACCESS_KEY" if prefix else ""
            raise UsageError(
                f"{what} in S3 need credentials"
                + (f": set {needed}" if needed else ": name them with ?credentials=")
            )
        parts = urlsplit(parsed.location)
        bucket = parts.netloc
        prefix = parts.path.strip("/")
        return cls(bucket=bucket, prefix=prefix, options=urlsplit(text).query, access=parsed.access)

    @property
    def base(self) -> str:
        """`s3://bucket/prefix`, the location without its options."""
        return f"{S3}{self.bucket}" + (f"/{self.prefix}" if self.prefix else "")

    def location(self, key: str) -> str:
        """Where an object lies, without options: the key `names` of an upload uses."""
        return f"{self.base}/{key.lstrip('/')}"

    def stored(self, key: str) -> str:
        """The path kept in a connection's config: the location with the options."""
        return self.location(key) + (f"?{self.options}" if self.options else "")

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key.lstrip('/')}" if self.prefix else key.lstrip("/")

    def _folder_key(self, folder: str) -> str:
        """The full key prefix of one batch folder (relative to the base prefix)."""
        parts = [part for part in (self.prefix, folder.strip("/")) if part]
        return "/".join(parts) + "/" if parts else ""

    def _url(self, key: str, params: dict[str, str] | None = None) -> str:
        """The URL of one request: signed, already encoded, with its sorted query."""
        scheme = "https" if self.access.use_ssl else "http"
        host = self.access.endpoint or f"s3.{self.access.region}.amazonaws.com"
        if self.access.url_style == "vhost":
            netloc = f"{self.bucket}.{host}"
            path = "/" + _quote_path(key)
        else:
            netloc = host
            path = "/" + _quote(self.bucket) + (f"/{_quote_path(key)}" if key else "")
        query = "&".join(f"{_quote(n)}={_quote(v)}" for n, v in sorted((params or {}).items()))
        return f"{scheme}://{netloc}{path}" + (f"?{query}" if query else "")

    async def put_file(self, source: Path, key: str, digest: str) -> str:
        """Store one file under `key` with its SHA-256 as the payload hash; returns the path
        to keep in the connection's config."""
        url = self._url(self._key(key))
        headers = sign("PUT", url, access=self.access, payload_hash=digest)
        size = await anyio.to_thread.run_sync(lambda: source.stat().st_size)
        headers["content-length"] = str(size)

        async def body() -> AsyncIterator[bytes]:
            # The staging disk may be slow: open and read off the event-loop thread.
            with await anyio.to_thread.run_sync(lambda: source.open("rb")) as handle:
                while chunk := await anyio.to_thread.run_sync(handle.read, CHUNK):
                    yield chunk

        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                response = await client.put(url, headers=headers, content=body())
        except httpx.HTTPError as e:
            raise StorageError(f"S3 put failed ({type(e).__name__})") from e
        if response.status_code not in (200, 201, 204):
            raise StorageError(f"S3 put failed (HTTP {response.status_code})")
        return self.stored(key)

    async def list_objects(self, folder: str = "") -> list[S3Object]:
        """Every object under one batch folder (or the whole prefix), paged through."""
        wanted = self._folder_key(folder)
        found: list[S3Object] = []
        token: str | None = None
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                while True:
                    params = {"list-type": "2", "prefix": wanted}
                    if token:
                        params["continuation-token"] = token
                    url = self._url("", params)
                    headers = sign("GET", url, access=self.access, payload_hash=EMPTY_SHA256)
                    response = await client.get(url, headers=headers)
                    if response.status_code != 200:
                        raise StorageError(f"S3 list failed (HTTP {response.status_code})")
                    objects, token = _list_page(response.content)
                    for item in objects:
                        # Keys are reported relative to the base prefix (spec 049).
                        if self.prefix:
                            if not item.key.startswith(self.prefix + "/"):
                                continue
                            rest = item.key[len(self.prefix) + 1 :]
                        else:
                            rest = item.key
                        if wanted and not item.key.startswith(wanted):
                            continue
                        found.append(S3Object(key=rest, size=item.size, modified=item.modified))
                    if token is None:
                        return found
        except httpx.HTTPError as e:
            raise StorageError(f"S3 list failed ({type(e).__name__})") from e

    async def get_to_file(self, key: str, dest: Path) -> int:
        """GET one object into `dest` (spec 051: a backup); returns the bytes written."""
        url = self._url(self._key(key))
        headers = sign("GET", url, access=self.access, payload_hash=EMPTY_SHA256)
        size = 0
        try:
            async with (
                httpx.AsyncClient(timeout=TIMEOUT) as client,
                client.stream("GET", url, headers=headers) as response,
            ):
                if response.status_code != 200:
                    raise StorageError(f"S3 get failed (HTTP {response.status_code})")
                with dest.open("wb") as handle:
                    async for chunk in response.aiter_bytes(CHUNK):
                        handle.write(chunk)
                        size += len(chunk)
        except httpx.HTTPError as e:
            raise StorageError(f"S3 get failed ({type(e).__name__})") from e
        return size

    async def delete_objects(self, keys: list[str]) -> int:
        """Delete objects by their key (relative to the base prefix); returns the count."""
        deleted = 0
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                for key in keys:
                    url = self._url(self._key(key))
                    headers = sign("DELETE", url, access=self.access, payload_hash=EMPTY_SHA256)
                    response = await client.delete(url, headers=headers)
                    if response.status_code in (200, 204):
                        deleted += 1
                    elif response.status_code == 404:
                        continue
                    else:
                        raise StorageError(f"S3 delete failed (HTTP {response.status_code})")
        except httpx.HTTPError as e:
            raise StorageError(f"S3 delete failed ({type(e).__name__})") from e
        return deleted
