"""Column lineage from views, dbt models and OpenLineage; a finding's root cause upstream (spec 044)."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest
from httpx import AsyncClient
from sqlalchemy.engine import Engine

from sahifa.db.migrate import upgrade

from .conftest import DB_URL, needs_db, owner_engine
from .tenancy import add_member, default_workspace, make_tree, make_workspace
from .test_auth_flow import ADMIN, Env, browser, sign_in
from .test_auth_flow import env as env  # the fixture
from .test_checks import make_asset, make_connection, scan, sql

pytestmark = needs_db

VIEWER = "viewer@example.org"


@pytest.fixture
def owner() -> Iterator[Engine]:
    """A direct connection for setup and for reading the tables."""
    assert DB_URL
    upgrade(DB_URL)
    engine = owner_engine()
    yield engine
    engine.dispose()


def shop_db(path: Path) -> Path:
    """A DuckDB database with two tables, a view over both and a blank value in `status`."""
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE customers (id integer, email varchar)")
    con.execute("CREATE TABLE orders (id integer, customer_id integer, total double, status varchar)")
    con.executemany(
        "INSERT INTO customers VALUES (?, ?)", [(i, f"user{i}@example.org") for i in range(1, 11)]
    )
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?, ?)",
        [(i, (i % 10) + 1, 10.0 * i, "N/A" if i <= 2 else "paid") for i in range(1, 11)],
    )
    con.execute(
        "CREATE VIEW v_orders AS SELECT o.id AS order_id, lower(c.email) AS email, o.total, o.status "
        "FROM orders o JOIN customers c ON c.id = o.customer_id"
    )
    con.close()
    return path


async def connect_database(client: AsyncClient, monkeypatch: pytest.MonkeyPatch, path: Path) -> str:
    """Register a DuckDB connection on the database file; returns its id."""
    suffix = uuid.uuid4().hex[:10].upper()
    monkeypatch.setenv(f"SAHIFA_CONN_L{suffix}", str(path))
    r = await client.post(
        "/api/connections",
        json={"name": f"l-{suffix.lower()}", "kind": "duckdb", "secret_ref": f"SAHIFA_CONN_L{suffix}"},
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def edges_of(client: AsyncClient, connection_id: str, **params: Any) -> list[dict[str, Any]]:
    r = await client.get(f"/api/connections/{connection_id}/lineage", params=params)
    assert r.status_code == 200, r.text
    edges: list[dict[str, Any]] = r.json()["edges"]
    return edges


async def finding_on(client: AsyncClient, connection_id: str, label: str, column: str) -> dict[str, Any]:
    r = await client.get("/api/findings", params={"connection_id": connection_id, "limit": 200})
    assert r.status_code == 200, r.text
    found = next(
        f for f in r.json()["items"] if f["asset"]["label"] == label and f["check"]["column"] == column
    )
    return dict(found)


async def test_scan_stores_view_lineage_and_a_finding_answers_upstream(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = await connect_database(client, monkeypatch, shop_db(tmp_path / "shop.duckdb"))
    await scan(client, cid)
    edges = await edges_of(client, cid)
    assert {(e["downstream"]["column"], e["upstream"]["label"]) for e in edges} == {
        ("order_id", "orders.id"),
        ("email", "customers.email"),
        ("total", "orders.total"),
        ("status", "orders.status"),
    }
    assert all(e["source"] == "view" and e["scan_id"] for e in edges)
    email = next(e for e in edges if e["downstream"]["column"] == "email")
    assert email["expression"] == "LOWER(c.email)"
    assert email["downstream"]["label"] == "v_orders.email"

    view_finding = await finding_on(client, cid, "v_orders", "status")
    r = await client.get(f"/api/findings/{view_finding['id']}/lineage")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["asset"] == "v_orders" and body["columns"] == ["status"]
    assert [(u["asset"], u["column"], u["depth"], u["root"]) for u in body["upstream"]] == [
        ("orders", "status", 1, True)
    ]
    assert body["upstream"][0]["path"] == ["v_orders.status", "orders.status"]
    assert body["message"] is None

    # A second scan replaces the connection's view edges instead of adding to them.
    await scan(client, cid)
    assert len(await edges_of(client, cid)) == len(edges)


async def test_finding_lineage_names_an_upstream_finding(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = await connect_database(client, monkeypatch, shop_db(tmp_path / "shop.duckdb"))
    await scan(client, cid)
    view_finding = await finding_on(client, cid, "v_orders", "status")
    upstream_finding = await finding_on(client, cid, "orders", "status")
    body = (await client.get(f"/api/findings/{view_finding['id']}/lineage")).json()
    up = body["upstream"][0]
    assert up["finding_id"] == upstream_finding["id"]
    assert up["finding_severity"] == upstream_finding["severity"] == "medium"
    assert all(u["finding_id"] != view_finding["id"] for u in body["upstream"])
    # A resolved upstream finding is not named any more.
    resolved = await client.post(
        f"/api/findings/{upstream_finding['id']}/resolve", json={"version": upstream_finding["version"]}
    )
    assert resolved.status_code == 200, resolved.text
    body = (await client.get(f"/api/findings/{view_finding['id']}/lineage")).json()
    assert body["upstream"][0]["finding_id"] is None


async def test_dbt_import_replaces_only_dbt_edges(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = await connect_database(client, monkeypatch, shop_db(tmp_path / "shop.duckdb"))
    await scan(client, cid)
    view_edges = [e for e in await edges_of(client, cid) if e["source"] == "view"]
    assert view_edges

    dbt = (
        "select o.id as order_id, c.email from {{ source('raw', 'orders') }} o "
        "join {{ ref('customers') }} c on c.id = o.customer_id"
    )
    r = await client.post(
        f"/api/connections/{cid}/lineage/dbt",
        json={"namespace": "mart", "dialect": "duckdb", "models": [{"name": "m_orders", "sql": dbt}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["edges"] == 2
    assert r.json()["models"] == [{"model": "m_orders", "edges": 2, "error": None}]
    edges = await edges_of(client, cid)
    assert {(e["downstream"]["label"], e["upstream"]["label"]) for e in edges if e["source"] == "dbt"} == {
        ("mart.m_orders.order_id", "raw.orders.id"),
        ("mart.m_orders.email", "mart.customers.email"),
    }
    assert [e for e in edges if e["source"] == "view"] == view_edges

    # A second import replaces that model's edges; other models and sources stay.
    r = await client.post(
        f"/api/connections/{cid}/lineage/dbt",
        json={
            "namespace": "mart",
            "models": [
                {"name": "m_orders", "sql": "select o.id as order_id from {{ source('raw', 'orders') }} o"}
            ],
        },
    )
    assert r.json()["edges"] == 1
    # A model the parser cannot read is reported, stores nothing and keeps its earlier edges.
    r = await client.post(
        f"/api/connections/{cid}/lineage/dbt",
        json={
            "namespace": "mart",
            "models": [{"name": "m_orders", "sql": "select {{ var('x') }} as y from t"}],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["edges"] == 0 and r.json()["models"][0]["error"]
    dbt_edges = [e for e in await edges_of(client, cid) if e["source"] == "dbt"]
    assert [(e["downstream"]["label"], e["upstream"]["label"]) for e in dbt_edges] == [
        ("mart.m_orders.order_id", "raw.orders.id")
    ]

    audit = await client.get("/api/audit", params={"action": "lineage.imported", "limit": 20})
    assert audit.status_code == 200, audit.text
    assert len(audit.json()["items"]) >= 2
    assert audit.json()["items"][0]["after"]["source"] == "dbt"


def run_event(fields: dict[str, Any], name: str = "shopdb.public.v_orders") -> dict[str, Any]:
    return {
        "eventType": "COMPLETE",
        "outputs": [
            {
                "namespace": "postgres://shop:5432",
                "name": name,
                "facets": {"columnLineage": {"_producer": "test", "fields": fields}},
            }
        ],
    }


async def test_openlineage_import_and_replacement(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = await connect_database(client, monkeypatch, shop_db(tmp_path / "shop.duckdb"))
    event = run_event(
        {
            "email": {
                "inputFields": [
                    {"namespace": "postgres://shop:5432", "name": "shopdb.public.customers", "field": "email"}
                ],
                "transformationDescription": "LOWER",
            },
            "order_id": {
                "inputFields": [
                    {"namespace": "postgres://shop:5432", "name": "shopdb.public.orders", "field": "id"}
                ]
            },
        }
    )
    r = await client.post(f"/api/connections/{cid}/lineage/openlineage", json=event)
    assert r.status_code == 200, r.text
    assert r.json()["edges"] == 2
    ol = [e for e in await edges_of(client, cid) if e["source"] == "openlineage"]
    assert {(e["downstream"]["label"], e["upstream"]["label"]) for e in ol} == {
        ("public.v_orders.email", "public.customers.email"),
        ("public.v_orders.order_id", "public.orders.id"),
    }
    assert next(e for e in ol if e["downstream"]["column"] == "email")["expression"] == "LOWER"

    # A list of events, replacing the dataset's earlier edges.
    replacement = run_event(
        {
            "email": {
                "inputFields": [
                    {"namespace": "postgres://shop:5432", "name": "shopdb.public.customers", "field": "mail"}
                ]
            }
        }
    )
    r = await client.post(f"/api/connections/{cid}/lineage/openlineage", json=[replacement])
    assert r.status_code == 200 and r.json()["edges"] == 1
    ol = [e for e in await edges_of(client, cid) if e["source"] == "openlineage"]
    assert [(e["downstream"]["label"], e["upstream"]["label"]) for e in ol] == [
        ("public.v_orders.email", "public.customers.mail")
    ]

    # An event without the columnLineage facet stores nothing and keeps what is there.
    r = await client.post(
        f"/api/connections/{cid}/lineage/openlineage",
        json={"eventType": "START", "outputs": [{"name": "shopdb.public.v_orders"}]},
    )
    assert r.status_code == 200 and r.json()["edges"] == 0
    assert [e for e in await edges_of(client, cid) if e["source"] == "openlineage"] == ol

    # A facet with no fields clears the dataset's edges: the producer reports none any more.
    r = await client.post(f"/api/connections/{cid}/lineage/openlineage", json=run_event({}))
    assert r.status_code == 200 and r.json()["edges"] == 0
    assert [e for e in await edges_of(client, cid) if e["source"] == "openlineage"] == []


async def test_bad_lineage_requests_are_422(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = await connect_database(client, monkeypatch, shop_db(tmp_path / "shop.duckdb"))
    url = f"/api/connections/{cid}/lineage/openlineage"
    assert (await client.post(url, json={"outputs": "not a list"})).status_code == 422
    assert (await client.post(url, json=[{"eventType": "COMPLETE"}] * 1001)).status_code == 422
    assert (await client.post(url, json="not an event")).status_code == 422
    models = f"/api/connections/{cid}/lineage/dbt"
    assert (await client.post(models, json={"models": []})).status_code == 422
    assert (
        await client.post(models, json={"dialect": "mysql", "models": [{"name": "m", "sql": "select 1"}]})
    ).status_code == 422


async def test_a_max_size_unterminated_jinja_model_is_an_error_not_a_hang(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec 044 behaviour 4: a model the parser cannot read is reported by name and stores
    nothing; 200,000 characters of unterminated Jinja do not stall the request."""
    cid = await connect_database(client, monkeypatch, shop_db(tmp_path / "shop.duckdb"))
    start = time.monotonic()
    r = await client.post(
        f"/api/connections/{cid}/lineage/dbt",
        json={"models": [{"name": "m_bad", "sql": "{{" * 100_000}]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["edges"] == 0
    assert body["models"][0]["model"] == "m_bad" and body["models"][0]["edges"] == 0
    assert "Jinja" in body["models"][0]["error"]
    assert time.monotonic() - start < 5.0
    assert await edges_of(client, cid) == []


async def test_asset_level_check_and_missing_lineage_say_so(client: AsyncClient, owner: Engine) -> None:
    cid = make_connection(owner)
    aid = make_asset(owner, cid, "orders")
    for check_type, column, params in (
        ("sah.row_count", None, "{}"),
        ("sah.not_blank", "status", "{}"),
    ):
        kid, fid = str(uuid.uuid4()), str(uuid.uuid4())
        sql(
            owner,
            "INSERT INTO checks (id, asset_id, key, type, column_name, dimension, severity, kind, origin,"
            " status, params) VALUES (:id, :a, :k, :t, :col, 'completeness', 'critical', 'rule',"
            " 'generated', 'active', CAST(:p AS jsonb))",
            id=kid,
            a=aid,
            k=f"{check_type}:orders:{column or 'all'}",
            t=check_type,
            col=column,
            p=params,
        )
        sql(
            owner,
            "INSERT INTO findings (id, check_id, status, severity, first_seen_at, last_seen_at)"
            " VALUES (:f, :k, 'open', 'critical', now(), now())",
            f=fid,
            k=kid,
        )
        r = await client.get(f"/api/findings/{fid}/lineage")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["upstream"] == []
        if column is None:
            assert body["columns"] == [] and "not on a column" in body["message"]
        else:
            assert body["columns"] == ["status"] and "no column lineage recorded" in body["message"]


async def test_unknown_and_upload_connections_are_404(client: AsyncClient, owner: Engine) -> None:
    assert (await client.get(f"/api/connections/{uuid.uuid4()}/lineage")).status_code == 404
    upload = str(uuid.uuid4())
    sql(
        owner,
        "INSERT INTO connections (id, name, kind, config, workspace_id)"
        " SELECT :id, :n, 'upload', CAST('{}' AS jsonb), id FROM workspaces WHERE is_default",
        id=upload,
        n=f"up-{upload[:8]}",
    )
    assert (await client.get(f"/api/connections/{upload}/lineage")).status_code == 404
    body = {"models": [{"name": "m", "sql": "select 1"}]}
    assert (await client.post(f"/api/connections/{upload}/lineage/dbt", json=body)).status_code == 404
    assert (await client.get(f"/api/findings/{uuid.uuid4()}/lineage")).status_code == 404


@pytest.mark.usefixtures("drops_workspaces")
async def test_lineage_roles_and_other_workspaces(env: Env) -> None:
    default = default_workspace(env.owner)
    tree = make_tree(env.owner, default)
    other = make_tree(env.owner, make_workspace(env.owner, "Other"))
    conn, finding = tree["connection"], tree["finding"]
    async with browser(env.app) as admin, browser(env.app) as viewer:
        await sign_in(env, admin, email=ADMIN)
        await sign_in(env, viewer, email=VIEWER)
        add_member(env.owner, default, VIEWER, "viewer")
        # A viewer reads the edges and the finding's lineage ...
        r = await viewer.get(f"/api/connections/{conn}/lineage")
        assert r.status_code == 200, r.text
        assert len(r.json()["edges"]) == 1
        assert (await viewer.get(f"/api/findings/{finding}/lineage")).status_code == 200
        # ... but may not import.
        denied = await viewer.post(
            f"/api/connections/{conn}/lineage/dbt", json={"models": [{"name": "m", "sql": "select a from t"}]}
        )
        assert denied.status_code == 403 and denied.json()["detail"] == "forbidden_role"
        # A workspace the viewer is not in is not there: 404, not 403.
        assert (await viewer.get(f"/api/connections/{other['connection']}/lineage")).status_code == 404
        assert (await viewer.get(f"/api/findings/{other['finding']}/lineage")).status_code == 404
        assert (
            await viewer.post(
                f"/api/connections/{other['connection']}/lineage/openlineage", json={"eventType": "COMPLETE"}
            )
        ).status_code == 404
        # The org admin may import into the other workspace.
        made = await admin.post(
            f"/api/connections/{other['connection']}/lineage/dbt",
            json={"models": [{"name": "m", "sql": "select a from t"}]},
        )
        assert made.status_code == 200, made.text
