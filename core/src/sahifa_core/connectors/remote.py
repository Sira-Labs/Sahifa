"""Objects on S3, Iceberg tables (spec 032) and Delta tables (spec 057) as DuckDB sources: what
a source string means, and where its credentials come from.

A source names where the data is and, at most, which environment variables hold the keys. It
never holds a key: `s3://lake/raw/*.parquet?credentials=SALES` reads `SALES_ACCESS_KEY_ID` and
`SALES_SECRET_ACCESS_KEY` from the environment of the process that scans.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

from ..errors import UsageError

S3 = "s3://"
ICEBERG = "iceberg:"
DELTA = "delta:"
S3_ALIASES = ("s3a://", "s3n://")
# Settings a source may carry after `?`. None of them is a secret.
OPTIONS = frozenset({"credentials", "region", "endpoint", "url_style", "use_ssl"})
URL_STYLES = ("path", "vhost")
DEFAULT_CREDENTIALS = "AWS"
DEFAULT_REGION = "us-east-1"
ENV_PREFIX = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
HOST = re.compile(r"[A-Za-z0-9.\-]+(:\d{1,5})?")
BUCKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-_]{1,254}")
REGION = re.compile(r"[a-z0-9\-]{1,40}")
# `?` starts the options of a source, so it cannot be part of a pattern here.
GLOB_CHARS = "*["


@dataclass(frozen=True)
class S3Access:
    """How one source reaches S3. `key_id` and `secret` are None for a public bucket."""

    key_id: str | None
    secret: str | None
    session_token: str | None
    region: str
    endpoint: str | None
    url_style: str | None
    use_ssl: bool


@dataclass(frozen=True)
class RemoteSource:
    """One source as typed, taken apart: the location without its options, whether it is an
    Iceberg or a Delta table, and the S3 access it needs (None for a table in a local folder)."""

    location: str
    iceberg: bool
    access: S3Access | None
    delta: bool = False

    @property
    def scope(self) -> str:
        """The part of S3 this source's keys are used for: the whole bucket for an Iceberg
        table (its metadata says where the data files lie), the folder of a Delta table (its
        files lie under it), else the location up to the last `/` before a pattern."""
        bucket, slash, _ = self.location[len(S3) :].partition("/")
        if self.iceberg or not slash:
            return f"{S3}{bucket}/"
        if self.delta:
            return self.location.rstrip("/") + "/"
        fixed = self.location
        for ch in GLOB_CHARS:
            fixed = fixed.split(ch, 1)[0]
        if fixed.endswith("/") or fixed == self.location:
            return fixed
        return fixed.rsplit("/", 1)[0] + "/"

    @property
    def scopes(self) -> list[str]:
        """The scope as DuckDB matches it. An Iceberg table written by Spark or Hadoop names
        its files as `s3a://` or `s3n://`; they are the same bucket and need the same keys."""
        if not self.iceberg:
            return [self.scope]
        return [self.scope, *(alias + self.scope[len(S3) :] for alias in S3_ALIASES)]


def shown(raw: str) -> str:
    """A source as an error may repeat it: without its options and without a login in it."""
    plain = raw.split("?", 1)[0].split("#", 1)[0]
    head, sep, rest = plain.partition("://")
    if not sep:
        return plain
    host, slash, path = rest.partition("/")
    return f"{head}://{host.rsplit('@', 1)[-1]}{slash}{path}"


def is_remote(raw: str) -> bool:
    """Whether a source is one this module handles: an S3 location, an Iceberg table or a
    Delta table."""
    return raw.startswith((S3, ICEBERG, DELTA))


def _flag(name: str, value: str) -> bool:
    if value.lower() in ("true", "1", "yes"):
        return True
    if value.lower() in ("false", "0", "no"):
        return False
    raise UsageError(f"{name} must be true or false")


def _endpoint(value: str) -> tuple[str, bool | None]:
    """An endpoint as host[:port], and whether its scheme asked for TLS (None without one)."""
    secure: bool | None = None
    if "://" in value:
        scheme, value = value.split("://", 1)
        if scheme not in ("http", "https"):
            raise UsageError("an S3 endpoint is http or https")
        secure = scheme == "https"
    value = value.rstrip("/")
    if not HOST.fullmatch(value):
        raise UsageError("an S3 endpoint is a host name with an optional port")
    return value, secure


def s3_access(options: Mapping[str, str], env: Mapping[str, str]) -> S3Access:
    """The access of one S3 source from its options and the environment.

    Keys come from `<PREFIX>_ACCESS_KEY_ID`, `<PREFIX>_SECRET_ACCESS_KEY` and, when set,
    `<PREFIX>_SESSION_TOKEN`, with the prefix `AWS` unless `credentials=` names another.
    Without both keys the bucket is read as a public one; one key without the other is a
    mistake and said so. Region and endpoint come from the options, then `<PREFIX>_REGION` or
    `AWS_DEFAULT_REGION` and `<PREFIX>_ENDPOINT_URL`."""
    prefix = options.get("credentials", DEFAULT_CREDENTIALS)
    if not ENV_PREFIX.fullmatch(prefix):
        raise UsageError("credentials= names the prefix of environment variables: capital letters, digits, _")
    key_id = env.get(f"{prefix}_ACCESS_KEY_ID", "").strip() or None
    secret = env.get(f"{prefix}_SECRET_ACCESS_KEY", "").strip() or None
    if (key_id is None) != (secret is None):
        missing = f"{prefix}_SECRET_ACCESS_KEY" if secret is None else f"{prefix}_ACCESS_KEY_ID"
        raise UsageError(f"{missing} is not set: S3 access needs both keys, or neither for a public bucket")
    if "credentials" in options and key_id is None:
        raise UsageError(f"{prefix}_ACCESS_KEY_ID and {prefix}_SECRET_ACCESS_KEY are not set")
    region = (
        options.get("region")
        or env.get(f"{prefix}_REGION")
        or env.get("AWS_DEFAULT_REGION")
        or DEFAULT_REGION
    )
    if not REGION.fullmatch(region):
        raise UsageError("region is an S3 region such as eu-central-1")
    endpoint, secure = None, None
    raw_endpoint = options.get("endpoint") or env.get(f"{prefix}_ENDPOINT_URL", "").strip()
    if raw_endpoint:
        endpoint, secure = _endpoint(raw_endpoint)
    url_style = options.get("url_style")
    if url_style is not None and url_style not in URL_STYLES:
        raise UsageError(f"url_style is one of {', '.join(URL_STYLES)}")
    use_ssl = (
        _flag("use_ssl", options["use_ssl"])
        if "use_ssl" in options
        else (secure if secure is not None else True)
    )
    return S3Access(
        key_id=key_id,
        secret=secret,
        session_token=env.get(f"{prefix}_SESSION_TOKEN", "").strip() or None if key_id else None,
        region=region,
        endpoint=endpoint,
        # A custom endpoint (MinIO, Ceph) usually serves buckets as paths.
        url_style=url_style or ("path" if endpoint else None),
        use_ssl=use_ssl,
    )


def parse(raw: str, env: Mapping[str, str] | None = None) -> RemoteSource:
    """Take a source apart; raises `UsageError` for what it cannot be."""
    env = os.environ if env is None else env
    iceberg = raw.startswith(ICEBERG)
    delta = raw.startswith(DELTA)
    rest = raw.removeprefix(ICEBERG) if iceberg else raw.removeprefix(DELTA)
    table = "a Delta table" if delta else "an Iceberg table"
    if not rest.startswith(S3):
        if not (iceberg or delta) or "://" in rest:
            raise UsageError(f"not an S3 location or {table}: {shown(raw)}")
        if not rest:
            needs = "the table's folder" if delta else "the table's folder or its metadata file"
            raise UsageError(f"{DELTA if delta else ICEBERG} needs {needs}")
        if "?" in rest:
            raise UsageError(f"{table} in a local folder takes no options")
        _one_folder(rest, delta)
        return RemoteSource(location=rest, iceberg=iceberg, access=None, delta=delta)
    try:
        parts = urlsplit(rest)
    except ValueError as e:
        raise UsageError("an S3 location is s3://bucket/path") from e
    options = dict(parse_qsl(parts.query, keep_blank_values=True))
    unknown = sorted(set(options) - OPTIONS)
    if unknown:
        raise UsageError(f"unknown option {unknown[0]!r}; a source takes {', '.join(sorted(OPTIONS))}")
    if not BUCKET.fullmatch(parts.netloc) or parts.fragment:
        raise UsageError("an S3 location is s3://bucket/path; a pattern may stand in the path only")
    location = f"{S3}{parts.netloc}{parts.path}"
    _one_folder(location, delta)
    if delta and not parts.path.strip("/"):
        raise UsageError("delta: needs the table's folder, not a bucket alone")
    return RemoteSource(location=location, iceberg=iceberg, access=s3_access(options, env), delta=delta)


def _one_folder(location: str, delta: bool) -> None:
    """A Delta table is one folder (spec 057), named as it is. DuckDB would read `*` or `[` in
    its location as a pattern; the Delta reader turns `%20` into a space where the listing
    that checks the folder does not, and `\\` is an escape to that listing: with either, one
    folder would be checked and another read."""
    if not delta:
        return
    if any(ch in location for ch in GLOB_CHARS):
        raise UsageError("a Delta table is one folder; its location takes no * or [")
    if "%" in location or "\\" in location or any(not ch.isprintable() for ch in location):
        raise UsageError("a Delta table's location takes no %, no \\ and no control characters")


def table_folder(location: str) -> str:
    """The folder of an Iceberg table, also when the source names a metadata file inside it."""
    folder = location.rstrip("/")
    head, _, leaf = folder.rpartition("/")
    if leaf.endswith(".metadata.json") and head.endswith("/metadata"):
        return head[: -len("/metadata")]
    return folder


def table_name(location: str) -> str:
    """The name of an Iceberg table from where it lies: its folder."""
    return table_folder(location).rsplit("/", 1)[-1] or "table"


def delta_name(location: str) -> str:
    """The name of a Delta table: the last part of its folder, whatever it is called (a
    folder named like an Iceberg metadata file is still the table's own folder)."""
    return location.rstrip("/").rsplit("/", 1)[-1] or "table"


# `v12.metadata.json` (written without a catalog) and `00012-<uuid>.metadata.json` (written by
# a catalog), each also compressed (`v12.gz.metadata.json`).
METADATA_FILE = re.compile(r"(?:v(\d+)|(\d+)-[^/]+?)(?:\.[a-z0-9]+)?\.metadata\.json")


def newest_metadata(files: list[str]) -> str | None:
    """Of a table's metadata files the one with the highest version, by number and not by
    spelling (`v10` is newer than `v9`). None when that cannot be told: a name of another
    form, or two files with the highest version (a commit that failed left one behind)."""
    versions: list[tuple[int, str]] = []
    for file in files:
        match = METADATA_FILE.fullmatch(file.rsplit("/", 1)[-1])
        if match is None:
            return None
        versions.append((int(match[1] or match[2]), file))
    if not versions:
        return None
    top = max(v for v, _ in versions)
    newest = [file for v, file in versions if v == top]
    return newest[0] if len(newest) == 1 else None
