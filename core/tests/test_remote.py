"""S3 and Iceberg sources (spec 032) and Delta sources (spec 057), against a local S3 server."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import duckdb
import pytest

from sahifa_core.connectors import open_source
from sahifa_core.connectors.remote import (
    RemoteSource,
    delta_name,
    is_remote,
    newest_metadata,
    parse,
    s3_access,
    shown,
    table_name,
)
from sahifa_core.errors import SourceError, UsageError
from sahifa_core.scan import ScanOptions, run_scan

KEY_ID = "AKIASAHIFATESTKEY"
SECRET = "test-" * 4 + "value"  # made up for the local server
PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")


@pytest.fixture(scope="module")
def s3() -> Iterator[str]:
    """A local S3 server with the bucket `lake`; yields `host:port`. The keys of the test
    are in `LAKE_*`, so nothing here leans on the machine's own AWS settings."""
    import boto3
    from moto.server import ThreadedMotoServer

    patch = pytest.MonkeyPatch()
    for name in PROXIES:  # the server is on this machine
        patch.delenv(name, raising=False)
    for name in [n for n in os.environ if n.startswith("AWS_")]:
        patch.delenv(name)
    server = ThreadedMotoServer(port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    endpoint = f"{host}:{port}"
    patch.setenv("LAKE_ACCESS_KEY_ID", KEY_ID)
    patch.setenv("LAKE_SECRET_ACCESS_KEY", SECRET)
    patch.setenv("LAKE_ENDPOINT_URL", f"http://{endpoint}")
    client = boto3.client(
        "s3",
        endpoint_url=f"http://{endpoint}",
        aws_access_key_id=KEY_ID,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
    )
    client.create_bucket(Bucket="lake")
    try:
        yield endpoint
    finally:
        server.stop()
        patch.undo()


@pytest.fixture(scope="module")
def shop_on_s3(s3: str, shop: Path) -> str:
    """The faulty shop's files as objects under `s3://lake/shop/`."""
    import boto3

    client = boto3.client(
        "s3",
        endpoint_url=f"http://{s3}",
        aws_access_key_id=KEY_ID,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
    )
    for f in sorted(shop.iterdir()):
        if f.is_file():
            client.upload_file(str(f), "lake", f"shop/{f.name}")
    client.put_object(Bucket="lake", Key="shop/README.md", Body=b"not data")
    return "s3://lake/shop/?credentials=LAKE"


@pytest.fixture(scope="module")
def orders_table(s3: str, shop: Path, tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    """The shop's orders as an Iceberg table on S3 and as a local Parquet file with the
    same rows; returns the table's location and the file."""
    from pyiceberg.catalog.sql import SqlCatalog

    folder = tmp_path_factory.mktemp("orders")
    parquet = folder / "orders.parquet"
    source = next(f for f in sorted(shop.iterdir()) if f.stem == "orders")
    con = duckdb.connect()
    reader = "read_parquet" if source.suffix == ".parquet" else "read_csv"
    con.execute(f"COPY (SELECT * FROM {reader}('{source}')) TO '{parquet}' (FORMAT parquet)")
    rows = con.sql(f"SELECT * FROM read_parquet('{parquet}')").to_arrow_table()
    catalog = SqlCatalog(
        "test",
        uri=f"sqlite:///{folder}/catalog.db",
        warehouse="s3://lake/warehouse",
        **{
            "s3.endpoint": f"http://{s3}",
            "s3.access-key-id": KEY_ID,
            "s3.secret-access-key": SECRET,
            "s3.region": "us-east-1",
            "s3.path-style-access": "true",
        },
    )
    catalog.create_namespace("shop")
    table = catalog.create_table("shop.orders", schema=rows.schema)
    table.append(rows)
    return table.location(), parquet


# -- what a source string means ---------------------------------------------------------------


def test_remote_sources_are_recognised() -> None:
    assert is_remote("s3://lake/raw/a.parquet")
    assert is_remote("iceberg:s3://lake/warehouse/shop/orders")
    assert is_remote("iceberg:/data/warehouse/orders")
    assert not is_remote("/data/orders.parquet")
    assert not is_remote("postgresql://host/db")


def test_keys_come_from_the_named_variables() -> None:
    env = {"SALES_ACCESS_KEY_ID": "id", "SALES_SECRET_ACCESS_KEY": "s", "SALES_SESSION_TOKEN": "t"}
    src = parse("s3://lake/raw/*.parquet?credentials=SALES&region=eu-central-1", env)
    assert src == RemoteSource(location="s3://lake/raw/*.parquet", iceberg=False, access=src.access)
    assert src.access is not None
    assert (src.access.key_id, src.access.secret, src.access.session_token) == ("id", "s", "t")
    assert src.access.region == "eu-central-1"
    assert src.access.endpoint is None and src.access.use_ssl


def test_default_variables_are_the_aws_ones() -> None:
    env = {"AWS_ACCESS_KEY_ID": "id", "AWS_SECRET_ACCESS_KEY": "s", "AWS_DEFAULT_REGION": "eu-west-1"}
    access = parse("s3://lake/a.csv", env).access
    assert access is not None and access.key_id == "id" and access.region == "eu-west-1"


def test_no_keys_means_a_public_bucket() -> None:
    access = parse("s3://open-data/a.csv", {}).access
    assert access is not None and access.key_id is None and access.secret is None
    assert access.region == "us-east-1"


@pytest.mark.parametrize(
    ("source", "env", "said"),
    [
        ("s3://lake/a.csv", {"AWS_ACCESS_KEY_ID": "id"}, "AWS_SECRET_ACCESS_KEY is not set"),
        ("s3://lake/a.csv", {"AWS_SECRET_ACCESS_KEY": "s"}, "AWS_ACCESS_KEY_ID is not set"),
        ("s3://lake/a.csv?credentials=SALES", {}, "SALES_ACCESS_KEY_ID and SALES_SECRET_ACCESS_KEY"),
        ("s3://lake/a.csv?credentials=sales", {}, "capital letters"),
        ("s3://lake/a.csv?secret=abc", {}, "unknown option 'secret'"),
        ("s3://lake/a.csv?key_id=abc", {}, "unknown option 'key_id'"),
        ("s3://lake/a.csv?url_style=odd", {}, "url_style is one of"),
        ("s3://lake/a.csv?use_ssl=maybe", {}, "use_ssl must be true or false"),
        ("s3://lake/a.csv?region=EU 1", {}, "region is an S3 region"),
        ("iceberg:/data/orders?credentials=LAKE", {}, "takes no options"),
        ("s3://lake/a.csv?endpoint=ftp://host", {}, "http or https"),
        ("s3://lake/a.csv?endpoint=host/path'", {}, "host name"),
        ("s3:///a.csv", {}, "s3://bucket/path"),
        ("s3://la*ke/a.csv", {}, "s3://bucket/path"),
        ("s3://[lake/a.csv", {}, "s3://bucket/path"),
        ("iceberg:", {}, "needs the table's folder"),
        ("iceberg:gs://lake/t", {}, "not an S3 location or an Iceberg table"),
    ],
)
def test_a_wrong_source_is_said_plainly(source: str, env: dict[str, str], said: str) -> None:
    with pytest.raises(UsageError, match=said):
        parse(source, env)


@pytest.mark.parametrize(
    "source",
    [
        "s3://lake/a.csv?secret=TOPSECRETVALUE",
        "s3://lake/a.csv?use_ssl=TOPSECRETVALUE",
        "s3://lake/a.csv?region=TOPSECRETVALUE",
        "s3://lake/a.csv?url_style=TOPSECRETVALUE",
        "s3://lake/a.csv?endpoint=TOPSECRETVALUE://host",
        "s3://lake/a.csv?endpoint=host/TOPSECRETVALUE",
        "s3://lake/a.csv?credentials=TOPSECRETVALUE!",
        "iceberg:/data/orders?secret=TOPSECRETVALUE",
    ],
)
def test_a_refused_option_is_not_repeated(source: str) -> None:
    with pytest.raises(UsageError) as e:
        parse(source, {})
    assert "TOPSECRETVALUE" not in str(e.value)


def test_the_newest_metadata_file_is_told_by_number() -> None:
    hadoop = [f"s3://lake/t/metadata/v{n}.metadata.json" for n in (1, 9, 10, 2)]
    assert newest_metadata(hadoop) == "s3://lake/t/metadata/v10.metadata.json"
    catalog = ["/t/metadata/00009-b.metadata.json", "/t/metadata/00010-a.metadata.json"]
    assert newest_metadata(catalog) == "/t/metadata/00010-a.metadata.json"
    assert newest_metadata(["/t/metadata/v3.gz.metadata.json"]) == "/t/metadata/v3.gz.metadata.json"
    assert newest_metadata(["/t/metadata/00002-a.metadata.json", "/t/metadata/00002-b.metadata.json"]) is None
    assert newest_metadata(["/t/metadata/v1.metadata.json", "/t/metadata/odd.metadata.json"]) is None
    assert newest_metadata([]) is None


def test_endpoint_sets_path_style_and_tls() -> None:
    plain = s3_access({"endpoint": "http://minio:9000"}, {})
    assert (plain.endpoint, plain.url_style, plain.use_ssl) == ("minio:9000", "path", False)
    secure = s3_access({}, {"AWS_ENDPOINT_URL": "https://s3.example.org/"})
    assert (secure.endpoint, secure.url_style, secure.use_ssl) == ("s3.example.org", "path", True)
    chosen = s3_access({"endpoint": "minio:9000", "url_style": "vhost", "use_ssl": "false"}, {})
    assert (chosen.url_style, chosen.use_ssl) == ("vhost", False)


@pytest.mark.parametrize(
    ("source", "scope"),
    [
        ("s3://lake/raw/a.parquet", "s3://lake/raw/a.parquet"),
        ("s3://lake/raw/", "s3://lake/raw/"),
        ("s3://lake/raw/*.parquet", "s3://lake/raw/"),
        ("s3://lake/raw/2026-*/part-*.parquet", "s3://lake/raw/"),
        ("s3://lake/ra*", "s3://lake/"),
        ("s3://lake", "s3://lake/"),
        ("iceberg:s3://lake/warehouse/shop/orders", "s3://lake/"),
        ("iceberg:s3://lake/warehouse/shop/orders/metadata/00001-a.metadata.json", "s3://lake/"),
    ],
)
def test_keys_are_scoped_to_the_source(source: str, scope: str) -> None:
    assert parse(source, {}).scope == scope


@pytest.mark.parametrize(
    ("location", "name"),
    [
        ("s3://lake/warehouse/shop/orders", "orders"),
        ("s3://lake/warehouse/shop/orders/", "orders"),
        ("s3://lake/warehouse/shop/orders/metadata/00002-abc.metadata.json", "orders"),
        ("/data/warehouse/customers", "customers"),
    ],
)
def test_an_iceberg_table_is_named_after_its_folder(location: str, name: str) -> None:
    assert table_name(location) == name


def test_a_table_written_with_s3a_paths_gets_the_same_keys() -> None:
    table = parse("iceberg:s3://lake/warehouse/shop/orders", {})
    assert table.scopes == ["s3://lake/", "s3a://lake/", "s3n://lake/"]
    assert parse("s3://lake/raw/*.csv", {}).scopes == ["s3://lake/raw/"]


def test_a_login_in_a_refused_source_is_not_repeated() -> None:
    assert shown("https://user:hunter2@host/x.csv?sig=abc") == "https://host/x.csv"
    assert shown("s3://lake/raw/a@b.csv?credentials=X") == "s3://lake/raw/a@b.csv"
    for source in ("iceberg:https://user:hunter2@host/tbl", "https://user:hunter2@host/x.csv"):
        with pytest.raises(UsageError) as e:
            open_source(source)
        assert "hunter2" not in str(e.value)


def test_other_remote_stores_are_refused() -> None:
    with pytest.raises(UsageError, match="only S3"):
        open_source("gs://bucket/a.parquet")
    with pytest.raises(UsageError, match="only S3"):
        open_source("https://example.org/a.csv?token=abc")


# -- reading ---------------------------------------------------------------------------------


def test_a_prefix_lists_its_data_files(shop_on_s3: str, shop: Path) -> None:
    local = sorted(f.stem for f in shop.iterdir() if f.is_file())
    with open_source(shop_on_s3) as src:
        assets = src.list_assets()
        assert sorted(a.name for a in assets) == local  # README.md is not data
        assert {a.kind for a in assets} == {"file"}
        access = src.access_report()
    assert access.verdict == "unknown" and access.readable == len(local)
    assert "s3:GetObject" in (access.advice or "")


def test_a_pattern_and_a_single_object(shop_on_s3: str, shop: Path) -> None:
    suffix = next(f.suffix for f in sorted(shop.iterdir()) if f.stem == "orders")
    with open_source(f"s3://lake/shop/ord*{suffix}?credentials=LAKE") as src:
        assert [a.name for a in src.list_assets()] == ["orders"]
    with open_source(f"s3://lake/shop/orders{suffix}?credentials=LAKE") as src:
        assert [a.name for a in src.list_assets()] == ["orders"]


def test_a_public_object_is_read_without_keys(s3: str) -> None:
    import boto3

    client = boto3.client(
        "s3",
        endpoint_url=f"http://{s3}",
        aws_access_key_id=KEY_ID,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
    )
    client.put_object(Bucket="lake", Key="open/cities.csv", Body=b"id,city\n1,Berlin\n", ACL="public-read")
    client.put_object(Bucket="lake", Key="closed/cities.csv", Body=b"id,city\n1,Berlin\n")
    with open_source(f"s3://lake/open/cities.csv?endpoint=http://{s3}") as src:  # no AWS_* keys are set
        assert [a.name for a in src.list_assets()] == ["cities"]
    with pytest.raises(SourceError, match="cannot read s3://lake/closed/cities"):
        open_source(f"s3://lake/closed/cities.csv?endpoint=http://{s3}")


def test_the_shop_on_s3_scans_like_the_local_shop(shop_on_s3: str, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    report = run_scan(shop_on_s3, ScanOptions(sample_rows=0, now=shop_now))
    assert findings_of(report) == findings_of(shop_report)
    assert report.score == shop_report.score


def findings_of(report) -> list[tuple[str, str, int]]:  # type: ignore[no-untyped-def]
    return sorted((f.check_id, f.asset, f.failed) for f in report.findings)


def test_an_iceberg_table_on_s3_scans_like_a_local_parquet_file(  # type: ignore[no-untyped-def]
    orders_table: tuple[str, Path], shop_now
) -> None:
    location, parquet = orders_table
    options = ScanOptions(sample_rows=0, now=shop_now)
    remote = run_scan(f"iceberg:{location}?credentials=LAKE", options)
    local = run_scan(str(parquet), options)
    assert [a.ref.name for a in remote.assets] == ["orders"]
    assert remote.assets[0].population == local.assets[0].population
    assert findings_of(remote) == findings_of(local)
    assert findings_of(remote), "the faulty orders have findings"
    assert remote.score == local.score


def test_an_iceberg_table_by_its_metadata_file(orders_table: tuple[str, Path], s3: str) -> None:
    import boto3

    location, parquet = orders_table
    client = boto3.client(
        "s3",
        endpoint_url=f"http://{s3}",
        aws_access_key_id=KEY_ID,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
    )
    prefix = location.removeprefix("s3://lake/") + "/metadata/"
    keys = [o["Key"] for o in client.list_objects_v2(Bucket="lake", Prefix=prefix)["Contents"]]
    newest = sorted(k for k in keys if k.endswith(".metadata.json"))[-1]
    with open_source(f"iceberg:s3://lake/{newest}?credentials=LAKE") as src:
        (asset,) = src.list_assets()
        assert (asset.name, asset.kind) == ("orders", "table")
        rows = src.query(f"SELECT count(*) FROM {src.dialect.ident('orders')}")
    assert (
        rows[0][0]
        == duckdb.connect().execute(f"SELECT count(*) FROM read_parquet('{parquet}')").fetchone()[0]
    )


def test_a_local_iceberg_table_is_read(tmp_path: Path) -> None:
    """A table written to a local folder, data files and all: its rows are read."""
    import pyarrow as pa
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog(
        "local", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}/warehouse"
    )
    catalog.create_namespace("shop")
    rows = pa.table({"id": pa.array(range(40), pa.int64()), "city": pa.array(["Berlin", "Paris"] * 20)})
    table = catalog.create_table("shop.cities", schema=rows.schema)
    table.append(rows)
    table.append(rows)  # a second version: the newest holds both appends
    folder = table.location().removeprefix("file://")
    with open_source(f"iceberg:{folder}") as src:
        (asset,) = src.list_assets()
        assert (asset.name, asset.kind) == ("cities", "table")
        ident = src.dialect.ident("cities")
        assert src.query(f"SELECT count(*), count(DISTINCT city) FROM {ident}")[0] == (80, 2)


def test_a_local_iceberg_table(orders_table: tuple[str, Path], s3: str, tmp_path: Path) -> None:
    """The table's files copied from S3 into a folder: read at the newest version, its folder
    checked like other files; a second metadata file of the same version is not guessed at."""
    location, _ = orders_table
    client = _client(s3)
    prefix = location.removeprefix("s3://lake/") + "/"
    folder = tmp_path / "orders"
    for item in client.list_objects_v2(Bucket="lake", Prefix=prefix)["Contents"]:
        target = folder / item["Key"].removeprefix(prefix)
        target.parent.mkdir(parents=True, exist_ok=True)
        client.download_file("lake", item["Key"], str(target))
    newest = sorted((folder / "metadata").glob("*.metadata.json"))[-1]
    with open_source(f"iceberg:{folder}") as src:
        (asset,) = src.list_assets()
        assert (asset.name, asset.kind) == ("orders", "table")
        report = src.access_report()
        assert report.verdict == "can_write" and "S3" not in (report.reason or "")
    with pytest.raises(SourceError, match="no Iceberg table at"):
        open_source(f"iceberg:{tmp_path / 'missing'}")
    number = newest.name.split("-", 1)[0]
    (newest.parent / f"{number}-left-behind.metadata.json").write_bytes(newest.read_bytes())
    with pytest.raises(UsageError, match="cannot tell the newest version"):
        open_source(f"iceberg:{folder}")
    with open_source(f"iceberg:{newest}") as src:
        assert [a.name for a in src.list_assets()] == ["orders"]


def test_files_and_tables_scan_together(shop_on_s3: str, orders_table: tuple[str, Path], shop: Path) -> None:
    location, _ = orders_table
    suffix = next(f.suffix for f in sorted(shop.iterdir()) if f.stem == "customers")
    sources = [f"s3://lake/shop/customers{suffix}?credentials=LAKE", f"iceberg:{location}?credentials=LAKE"]
    with open_source(sources) as src:
        assert sorted((a.name, a.kind) for a in src.list_assets()) == [
            ("customers", "file"),
            ("orders", "table"),
        ]


def test_two_sources_with_one_name_are_refused(orders_table: tuple[str, Path]) -> None:
    location, _ = orders_table
    with pytest.raises(UsageError, match="both be called 'orders'"):
        open_source([f"iceberg:{location}?credentials=LAKE", f"iceberg:{location}/?credentials=LAKE"])


def test_nothing_found_and_wrong_type(s3: str) -> None:
    with pytest.raises(UsageError, match="no CSV, Parquet or JSON objects"):
        open_source("s3://lake/empty/?credentials=LAKE")
    with pytest.raises(UsageError, match="unsupported file type"):
        open_source("s3://lake/shop/README.md?credentials=LAKE")
    with pytest.raises(SourceError, match="cannot read"):
        open_source("s3://lake/shop/missing.parquet?credentials=LAKE")


def _client(endpoint: str):  # type: ignore[no-untyped-def]
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=f"http://{endpoint}",
        aws_access_key_id=KEY_ID,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
    )


def test_sources_in_one_place_cannot_name_different_keys(
    shop_on_s3: str, s3: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTHER_ACCESS_KEY_ID", "AKIAOTHERKEY")
    monkeypatch.setenv("OTHER_SECRET_ACCESS_KEY", "another-secret-for-the-test")
    monkeypatch.setenv("OTHER_ENDPOINT_URL", f"http://{s3}")
    for second in ("s3://lake/shop/*.csv?credentials=OTHER", "s3://lake/?credentials=OTHER"):
        with pytest.raises(UsageError, match="different credentials or settings"):
            open_source([shop_on_s3, second])
    _client(s3).put_object(Bucket="lake", Key="same/cities.csv", Body=b"id,city\n1,Berlin\n")
    with open_source([shop_on_s3, "s3://lake/same/?credentials=LAKE"]) as src:  # the same keys: fine
        assert "cities" in [a.name for a in src.list_assets()]


def test_s3a_paths_are_read_with_the_tables_keys(orders_table: tuple[str, Path]) -> None:
    location, _ = orders_table
    with open_source(f"iceberg:{location}?credentials=LAKE") as src:
        key = src.query(f"SELECT file FROM glob({src.dialect.literal('s3a://lake/warehouse/**/*.parquet')})")
    assert key, "a path spelled s3a:// is reached with the table's keys and endpoint"


def test_an_object_named_like_a_file_type_is_not_one(s3: str) -> None:
    client = _client(s3)
    client.put_object(Bucket="lake", Key="types/csv", Body=b"id\n1\n")
    client.put_object(Bucket="lake", Key="types/cities.csv", Body=b"id,city\n1,Berlin\n")
    with pytest.raises(UsageError, match="unsupported file type: csv"):
        open_source("s3://lake/types/csv?credentials=LAKE")
    with open_source("s3://lake/types/?credentials=LAKE") as src:
        assert [a.name for a in src.list_assets()] == ["cities"]


def test_names_that_differ_only_in_case(s3: str) -> None:
    client = _client(s3)
    client.put_object(Bucket="lake", Key="case/a.csv", Body=b"id\n1\n")
    client.put_object(Bucket="lake", Key="case/A.csv", Body=b"id\n1\n2\n")
    with open_source("s3://lake/case/?credentials=LAKE") as src:  # the second gets its type as well
        assert sorted(a.name for a in src.list_assets()) == ["A", "a_csv"]
        assert src.query(f"SELECT count(*) FROM {src.dialect.ident('a_csv')}")[0][0] == 1
    client.put_object(Bucket="lake", Key="case2/a.csv", Body=b"id\n1\n")
    client.put_object(Bucket="lake", Key="case2/A.json", Body=b'{"id": 1}\n')
    with open_source("s3://lake/case2/?credentials=LAKE") as src:
        assert sorted(a.name for a in src.list_assets()) == ["A", "a_csv"]


def test_a_listed_name_is_never_read_as_a_pattern_or_as_settings(s3: str) -> None:
    client = _client(s3)
    client.put_object(Bucket="lake", Key="pat/orders1.csv", Body=b"id\n1\n")
    client.put_object(Bucket="lake", Key="pat/orders[1].csv", Body=b"id\n1\n2\n")
    with pytest.raises(UsageError, match="cannot be read by name") as e:
        open_source("s3://lake/pat/?credentials=LAKE")
    assert "orders[1]" not in str(e.value)
    with open_source("s3://lake/pat/orders1*?credentials=LAKE") as src:  # narrowed: fine
        assert [a.name for a in src.list_assets()] == ["orders1"]
    hostile = "orders.csv?s3_endpoint=127.0.0.1:9&s3_use_ssl=false&s3_region=x.csv"
    client.put_object(Bucket="lake", Key=f"evil/{hostile}", Body=b"id\n1\n")
    client.put_object(Bucket="lake", Key="evil/cities.csv", Body=b"id\n1\n")
    with pytest.raises(UsageError, match="cannot be read by name") as e:
        open_source("s3://lake/evil/?credentials=LAKE")
    assert "s3_endpoint" not in str(e.value)
    with open_source("s3://lake/evil/cities.csv?credentials=LAKE") as src:
        assert [a.name for a in src.list_assets()] == ["cities"]


def test_names_beyond_ascii_keep_their_case(s3: str) -> None:
    client = _client(s3)
    client.put_object(Bucket="lake", Key="umlaut/Ärzte.csv", Body=b"id\n1\n")
    client.put_object(Bucket="lake", Key="umlaut/ärzte.csv", Body=b"id\n1\n2\n")
    with open_source("s3://lake/umlaut/?credentials=LAKE") as src:
        assert sorted(a.name for a in src.list_assets()) == ["Ärzte", "ärzte"]
        assert src.query(f"SELECT count(*) FROM {src.dialect.ident('ärzte')}")[0][0] == 2


def test_a_writable_local_file_is_still_reported(shop_on_s3: str, tmp_path: Path) -> None:
    local = tmp_path / "local.csv"
    local.write_text("id\n1\n")
    with open_source([str(local), shop_on_s3]) as src:
        assert src.access_report().verdict == "can_write"


def test_hostile_object_names_stay_data(s3: str) -> None:
    import boto3

    client = boto3.client(
        "s3",
        endpoint_url=f"http://{s3}",
        aws_access_key_id=KEY_ID,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
    )
    name = "o'rders\"; DROP TABLE x; --"
    client.put_object(Bucket="lake", Key=f"odd/{name}.csv", Body=b"id,city\n1,Berlin\n2,Paris\n")
    with open_source("s3://lake/odd/?credentials=LAKE") as src:
        (asset,) = src.list_assets()
        assert asset.name == name
        assert src.query(f"SELECT count(*) FROM {src.dialect.ident(name)}")[0][0] == 2


def test_the_secret_reaches_no_log_and_no_error(
    s3: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(SourceError) as missing:
        open_source("s3://lake/shop/missing.parquet?credentials=LAKE")
    monkeypatch.setenv("LAKE_ENDPOINT_URL", "http://127.0.0.1:9")  # nothing listens there
    with pytest.raises((SourceError, UsageError)) as unreachable:
        open_source("s3://lake/shop/?credentials=LAKE")
    said = f"{missing.value} {unreachable.value} {caplog.text}"
    assert SECRET not in said and KEY_ID not in said


def test_a_remote_object_takes_its_name_from_names(s3: str) -> None:
    """Spec 049: an upload on S3 keeps its original file name through `names`, although the
    object is stored under a random token."""
    import boto3

    client = boto3.client(
        "s3",
        endpoint_url=f"http://{s3}",
        aws_access_key_id=KEY_ID,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
    )
    client.put_object(Bucket="lake", Key="uploads/batch1/9f0c.csv", Body=b"id,name\n1,x\n2,y\n")
    location = "s3://lake/uploads/batch1/9f0c.csv"
    with open_source([location + "?credentials=LAKE"], names={location: "orders"}) as src:
        (asset,) = src.list_assets()
        assert asset.name == "orders" and asset.kind == "file"
        assert src.query(f"SELECT count(*) FROM {src.dialect.ident(asset.name)}")[0][0] == 2


# -- Delta tables (spec 057) ------------------------------------------------------------------


def _delta_options(endpoint: str) -> dict[str, str]:
    """How the Delta writer of the tests reaches the local S3 server."""
    return {
        "AWS_ACCESS_KEY_ID": KEY_ID,
        "AWS_SECRET_ACCESS_KEY": SECRET,
        "AWS_ENDPOINT_URL": f"http://{endpoint}",
        "AWS_REGION": "us-east-1",
        "AWS_ALLOW_HTTP": "true",
        "AWS_S3_ALLOW_UNSAFE_RENAME": "true",
    }


@pytest.fixture(scope="module")
def orders_delta(s3: str, orders_table: tuple[str, Path]) -> tuple[str, Path]:
    """The shop's orders as a Delta table on S3, written in three appends; returns the
    table's location and the local Parquet file with the same rows."""
    import deltalake

    _, parquet = orders_table
    rows = duckdb.connect().sql(f"SELECT * FROM read_parquet('{parquet}')").to_arrow_table()
    location = "s3://lake/delta/shop/orders"
    third = rows.num_rows // 3
    for part in (rows.slice(0, third), rows.slice(third, third), rows.slice(2 * third)):
        deltalake.write_deltalake(location, part, mode="append", storage_options=_delta_options(s3))
    return location, parquet


def test_delta_sources_are_recognised_and_taken_apart() -> None:
    assert is_remote("delta:s3://lake/warehouse/shop/orders")
    assert is_remote("delta:/data/warehouse/orders")
    env = {"LAKE_ACCESS_KEY_ID": KEY_ID, "LAKE_SECRET_ACCESS_KEY": SECRET}
    src = parse("delta:s3://lake/warehouse/shop/orders?credentials=LAKE&region=eu-central-1", env)
    assert (src.location, src.delta, src.iceberg) == ("s3://lake/warehouse/shop/orders", True, False)
    assert src.access is not None and (src.access.key_id, src.access.region) == (KEY_ID, "eu-central-1")
    local = parse("delta:/data/warehouse/orders", {})
    assert local == RemoteSource(location="/data/warehouse/orders", iceberg=False, access=None, delta=True)
    assert delta_name(local.location) == "orders" and delta_name("s3://lake/t/orders/") == "orders"
    # An Iceberg and a plain S3 source are no Delta tables.
    assert not parse("iceberg:/data/orders", {}).delta and not parse("s3://lake/a.csv", {}).delta


@pytest.mark.parametrize(
    ("source", "said"),
    [
        ("delta:", "needs the table's folder"),
        ("delta:s3://lake", "not a bucket alone"),
        ("delta:s3://lake/", "not a bucket alone"),
        ("delta:gs://lake/t", "not an S3 location or a Delta table"),
        ("delta:https://host/t", "not an S3 location or a Delta table"),
        ("delta:/data/orders?credentials=LAKE", "takes no options"),
        ("delta:/data/orders_*", "takes no * or ["),
        ("delta:s3://lake/warehouse/*/orders", "takes no * or ["),
        ("delta:s3://lake/warehouse/[ab]", "takes no * or ["),
        ("delta:s3://lake/t?secret=TOPSECRETVALUE", "unknown option 'secret'"),
        ("delta:/data/a%20b", "takes no %"),
        ("delta:s3://lake/warehouse%2Forders", "takes no %"),
        ("delta:/data/a\\b", "takes no %"),
        ("delta:/data/a\tb", "takes no %"),
    ],
)
def test_a_wrong_delta_source_is_said_plainly(source: str, said: str) -> None:
    with pytest.raises(UsageError) as e:
        parse(source, {})
    assert said in str(e.value)
    assert "TOPSECRETVALUE" not in str(e.value)


def test_a_delta_tables_keys_are_scoped_to_its_folder() -> None:
    for source in ("delta:s3://lake/warehouse/shop/orders", "delta:s3://lake/warehouse/shop/orders/"):
        table = parse(source, {})
        assert table.scope == "s3://lake/warehouse/shop/orders/"
        assert table.scopes == ["s3://lake/warehouse/shop/orders/"]


def test_a_delta_table_on_s3_scans_like_a_local_parquet_file(  # type: ignore[no-untyped-def]
    orders_delta: tuple[str, Path], shop_now
) -> None:
    location, parquet = orders_delta
    options = ScanOptions(sample_rows=0, now=shop_now)
    remote = run_scan(f"delta:{location}?credentials=LAKE", options)
    local = run_scan(str(parquet), options)
    assert [(a.ref.name, a.ref.kind) for a in remote.assets] == [("orders", "table")]
    assert remote.assets[0].population == local.assets[0].population
    assert findings_of(remote) == findings_of(local)
    assert findings_of(remote), "the faulty orders have findings"
    assert remote.score == local.score
    with open_source(f"delta:{location}?credentials=LAKE") as src:
        report = src.access_report()
        assert report.verdict == "unknown" and "Delta table: its folder" in (report.advice or "")
        # The keys are set for the table's folder and nothing wider.
        scopes = src.con.execute("SELECT scope FROM duckdb_secrets()").fetchall()  # type: ignore[attr-defined]
        assert scopes == [([f"{location}/"],)]


def _local_delta(folder: Path, appends: int = 3) -> None:
    import deltalake
    import pyarrow as pa

    for i in range(appends):
        rows = pa.table({"id": pa.array([2 * i, 2 * i + 1], pa.int64()), "city": ["Berlin", "Paris"]})
        deltalake.write_deltalake(str(folder), rows, mode="append")


def test_a_local_delta_table_is_read_at_its_newest_version(tmp_path: Path) -> None:
    import deltalake

    folder = tmp_path / "warehouse" / "cities"
    _local_delta(folder)
    table = deltalake.DeltaTable(str(folder))
    table.delete("id = 3")
    table.optimize.compact()
    # The folder still holds the files the newer versions removed.
    assert len(list(folder.glob("*.parquet"))) > 1
    for source in (f"delta:{folder}", f"delta:{folder}/"):
        with open_source(source) as src:
            assert [(a.name, a.kind) for a in src.list_assets()] == [("cities", "table")]
            ids = [r[0] for r in src.query('SELECT id FROM "cities" ORDER BY 1')]
            assert ids == [0, 1, 2, 4, 5]


def test_a_folder_without_a_log_is_no_delta_table(tmp_path: Path, orders_table: tuple[str, Path]) -> None:
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "a.parquet").write_bytes(b"")
    for name in ("plain", "missing"):
        with pytest.raises(SourceError) as local:
            open_source(f"delta:{tmp_path / name}")
        assert str(local.value) == f"no Delta table at {tmp_path / name}: no _delta_log there"
    # On S3 too, and the message carries no option: an Iceberg table's folder is no Delta table.
    location, _ = orders_table
    with pytest.raises(SourceError) as e:
        open_source(f"delta:{location}?credentials=LAKE")
    assert str(e.value) == f"no Delta table at {location}: no _delta_log there"


def test_files_an_iceberg_and_a_delta_table_scan_together(
    shop_on_s3: str,
    orders_table: tuple[str, Path],
    orders_delta: tuple[str, Path],
    tmp_path: Path,
    shop: Path,
) -> None:
    iceberg, _ = orders_table
    folder = tmp_path / "cities"
    _local_delta(folder)
    suffix = next(f.suffix for f in sorted(shop.iterdir()) if f.stem == "customers")
    sources = [
        f"s3://lake/shop/customers{suffix}?credentials=LAKE",
        f"iceberg:{iceberg}?credentials=LAKE",
        f"delta:{folder}",
    ]
    with open_source(sources) as src:
        assert sorted((a.name, a.kind) for a in src.list_assets()) == [
            ("cities", "table"),
            ("customers", "file"),
            ("orders", "table"),
        ]
        cities = next(a for a in src.list_assets() if a.name == "cities")
        orders = next(a for a in src.list_assets() if a.name == "orders")
        assert src.delta_table_location(cities) == str(folder)
        assert src.delta_table_location(orders) is None and src.iceberg_metadata_file(cities) is None
    # On S3 the two table formats open together too, each with its own scope.
    delta, _ = orders_delta
    with open_source(
        [f"delta:{delta}?credentials=LAKE", f"s3://lake/shop/customers{suffix}?credentials=LAKE"]
    ) as src:
        assert sorted((a.name, a.kind) for a in src.list_assets()) == [
            ("customers", "file"),
            ("orders", "table"),
        ]
        assert src.query('SELECT count(*) FROM "orders"')[0][0] > 0
        assert src.query('SELECT count(*) FROM "customers"')[0][0] > 0
    # Two tables that would share a name are refused, whatever their formats.
    with pytest.raises(UsageError, match="both be called 'orders'"):
        open_source([f"iceberg:{iceberg}?credentials=LAKE", f"delta:{delta}?credentials=LAKE"])


def test_a_writable_local_delta_table_is_reported(tmp_path: Path) -> None:
    folder = tmp_path / "cities"
    _local_delta(folder, appends=1)
    with open_source(f"delta:{folder}") as src:
        assert src.access_report().verdict == "can_write"


def test_a_delta_folder_named_like_an_iceberg_metadata_file_keeps_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sahifa_core.connectors import duckdb as connector

    folder = tmp_path / "lake" / "metadata" / "orders.metadata.json"
    _local_delta(folder, appends=1)
    checked: list[Path] = []
    writable = connector._writable

    def recording(path: Path) -> bool:
        checked.append(path)
        return writable(path)

    monkeypatch.setattr(connector, "_writable", recording)
    with open_source(f"delta:{folder}") as src:
        assert [a.name for a in src.list_assets()] == ["orders.metadata.json"]
        assert src.query('SELECT count(*) FROM "orders.metadata.json"')[0][0] == 2
        assert src.access_report().verdict == "can_write"
    # The folders that are checked are the table's own and its parent, not `lake`, which the
    # rule for an Iceberg metadata file would give.
    assert checked == [folder, folder.parent]
