"""API tokens and score badges with the database (spec 044): an admin creates a read-only
token for one workspace, a script reads a report with it, and the same token addresses the
connection's SVG score badge."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from sahifa.db import WORKSPACES, Database
from sahifa.services.tokens import hash_token

from .conftest import CSRF, DB_URL, needs_db
from .tenancy import add_member, make_tree, make_workspace, sql
from .test_auth_flow import ADMIN, PUBLIC, Env, browser, sign_in
from .test_auth_flow import env as env  # the fixture

pytestmark = [needs_db, pytest.mark.usefixtures("drops_workspaces")]

WSADMIN = "wsadmin@example.org"
VIEWER = "viewer@example.org"
OUTSIDER = "outsider@example.org"
OTHER_ADMIN = "otheradmin@example.org"


@dataclass
class World:
    env: Env
    a: str
    b: str
    tree: dict[str, str]  # workspace A
    other: dict[str, str]  # workspace B
    admin: AsyncClient  # admin of A
    viewer: AsyncClient  # viewer of A
    outsider: AsyncClient  # editor of B
    other_admin: AsyncClient  # admin of B
    org: AsyncClient  # the org admin


@pytest.fixture
async def world(env: Env) -> AsyncIterator[World]:
    """Workspaces A and B with their trees and signed-in callers."""
    a, b = make_workspace(env.owner), make_workspace(env.owner)
    clients: dict[str, AsyncClient] = {}
    async with AsyncExitStack() as stack:
        for name, email in (
            ("admin", WSADMIN),
            ("viewer", VIEWER),
            ("outsider", OUTSIDER),
            ("other_admin", OTHER_ADMIN),
            ("org", ADMIN),
        ):
            clients[name] = await stack.enter_async_context(browser(env.app))
            assert (await sign_in(env, clients[name], email=email)).status_code == 302
        # Memberships after the first sign-in: the user rows exist from then on.
        add_member(env.owner, a, WSADMIN, "admin")
        add_member(env.owner, a, VIEWER, "viewer")
        add_member(env.owner, b, OUTSIDER, "editor")
        add_member(env.owner, b, OTHER_ADMIN, "admin")
        yield World(
            env=env,
            a=a,
            b=b,
            tree=make_tree(env.owner, a),
            other=make_tree(env.owner, b),
            **clients,
        )


def bearer(app: Any, token: str) -> AsyncClient:
    """A client with an Authorization header and no cookies."""
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url=PUBLIC,
        headers={"Authorization": f"Bearer {token}", **CSRF},
    )


def badge_client(app: Any) -> AsyncClient:
    """A client like an <img>: no cookie, no CSRF header, no Authorization header."""
    return AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC)


async def new_token(w: World, workspace_id: str, name: str = "CI job") -> dict[str, Any]:
    r = await w.admin.post("/api/tokens", json={"name": name, "workspace_id": workspace_id})
    assert r.status_code == 201, r.text
    body: dict[str, Any] = r.json()
    return body


def stored_hash(w: World, token_id: str) -> bytes:
    rows = sql(w.env.owner, "SELECT token_hash FROM api_tokens WHERE id = :i", i=token_id)
    return bytes(rows[0][0])


async def audit_entries(w: World, **params: Any) -> list[dict[str, Any]]:
    r = await w.org.get("/api/audit", params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()["items"]
    return items


async def test_the_token_table_is_scoped_by_workspace(world: World) -> None:
    """`api_tokens` is under forced row-level security: fail closed, one workspace per scope."""
    assert DB_URL
    db = Database(DB_URL)
    query = "SELECT workspace_id FROM api_tokens WHERE workspace_id IN (:a, :b)"
    try:
        async with db.sessions() as s:
            assert (await s.execute(text(query), {"a": world.a, "b": world.b})).all() == []
        async with db.sessions() as s:
            s.info[WORKSPACES] = (world.a,)
            rows = (await s.execute(text(query), {"a": world.a, "b": world.b})).all()
            assert {str(r[0]) for r in rows} == {world.a}
            with pytest.raises(DBAPIError, match="row-level security"):
                await s.execute(
                    text(
                        "INSERT INTO api_tokens (id, workspace_id, name, prefix, token_hash, created_by)"
                        " VALUES (gen_random_uuid(), :b, 'x', 'p',"
                        " convert_to(gen_random_uuid()::text, 'UTF8'), 't')"
                    ),
                    {"b": world.b},
                )
    finally:
        await db.dispose()


async def test_an_admin_creates_a_token_that_is_shown_once_and_stored_as_a_hash(world: World) -> None:
    created = await new_token(world, world.a, "CI job")
    token = created["token"]
    assert token.startswith("sfh_") and len(token) == 47
    assert created["prefix"] == token[:12]
    assert created["name"] == "CI job"
    assert created["workspace"]["id"] == world.a
    assert created["role"] == "admin"
    assert created["created_by"] == WSADMIN
    assert created["last_used_at"] is None and created["revoked_at"] is None
    assert "token_hash" not in created
    # The table holds the SHA-256 of the token, never the token itself.
    assert stored_hash(world, created["id"]) == hash_token(token)
    assert sql(world.env.owner, "SELECT count(*) FROM api_tokens WHERE prefix = :p", p=token) == [(0,)]
    # Created and listed: the list never holds the token or its hash.
    listed = await world.admin.get("/api/tokens")
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    found = next(i for i in items if i["id"] == created["id"])
    assert found["name"] == "CI job" and found["prefix"] == created["prefix"]
    assert found["workspace"]["id"] == world.a and found["role"] == "admin"
    assert all("token" not in i and "token_hash" not in i for i in items)
    assert token not in listed.text
    # The audit entry names the token, never its secret.
    entries = await audit_entries(world, action="token.created", object_id=created["id"])
    assert len(entries) == 1
    assert entries[0]["actor"] == WSADMIN and entries[0]["object_type"] == "api_token"
    assert entries[0]["after"] == {"name": "CI job", "prefix": created["prefix"]}
    assert token not in str(entries[0])
    # The name is trimmed and must not be empty.
    blank = await world.admin.post("/api/tokens", json={"name": "   ", "workspace_id": world.a})
    assert blank.status_code == 422
    named = await world.admin.post("/api/tokens", json={"name": "x", "workspace_id": world.a})
    assert named.status_code == 201


async def test_only_an_admin_manages_tokens_and_only_in_their_own_workspace(world: World) -> None:
    mine = await new_token(world, world.a, "A token")
    theirs = await world.other_admin.post("/api/tokens", json={"name": "B token", "workspace_id": world.b})
    assert theirs.status_code == 201
    other = theirs.json()
    # A viewer of A and an editor of B are refused everywhere.
    newcomer = {"name": "x", "workspace_id": world.a}
    assert (await world.viewer.get("/api/tokens")).status_code == 403
    assert (await world.viewer.get("/api/tokens", params={"workspace_id": world.a})).status_code == 403
    assert (await world.viewer.post("/api/tokens", json=newcomer)).status_code == 403
    assert (await world.viewer.delete(f"/api/tokens/{mine['id']}")).status_code == 403
    assert (await world.outsider.get("/api/tokens")).status_code == 403
    assert (await world.outsider.post("/api/tokens", json=newcomer)).status_code == 404
    # An admin of B neither lists nor revokes A's token, and gets 404 for A's workspace.
    b_ids = {i["id"] for i in (await world.other_admin.get("/api/tokens")).json()["items"]}
    assert other["id"] in b_ids and mine["id"] not in b_ids
    assert (await world.other_admin.get("/api/tokens", params={"workspace_id": world.a})).status_code == 404
    assert (await world.other_admin.delete(f"/api/tokens/{mine['id']}")).status_code == 404
    # A's token is untouched; B's admin revokes B's own token.
    assert (await world.admin.get("/api/tokens")).json()["items"][0]["revoked_at"] is None
    assert (await world.other_admin.delete(f"/api/tokens/{other['id']}")).status_code == 204
    # The org admin sees both, and an admin narrows the list to one workspace.
    seen = {i["id"] for i in (await world.org.get("/api/tokens")).json()["items"]}
    assert {mine["id"], other["id"]} <= seen
    narrowed = await world.admin.get("/api/tokens", params={"workspace_id": world.a})
    narrowed_ids = [i["id"] for i in narrowed.json()["items"]]
    assert mine["id"] in narrowed_ids and other["id"] not in narrowed_ids
    assert all(i["workspace"]["id"] == world.a for i in narrowed.json()["items"])
    # Naming no workspace when the caller administers only one picks that one.
    made = await world.admin.post("/api/tokens", json={"name": "No workspace named"})
    assert made.status_code == 201 and made.json()["workspace"]["id"] == world.a


async def test_a_token_reads_its_workspace_and_changes_nothing(world: World) -> None:
    created = await new_token(world, world.a)
    async with bearer(world.env.app, created["token"]) as c:
        scan = await c.get(f"/api/scans/{world.tree['scan']}")
        assert scan.status_code == 200, scan.text
        assert scan.json()["workspace"]["id"] == world.a and scan.json()["role"] == "viewer"
        assert (await c.get(f"/api/scans/{world.tree['scan']}/report")).status_code == 200
        assert (await c.get(f"/api/scans/{world.tree['scan']}/findings")).status_code == 200
        listed = await c.get("/api/scans")
        assert listed.status_code == 200
        ids = {i["id"] for i in listed.json()["items"]}
        assert world.tree["scan"] in ids and world.other["scan"] not in ids
        # Another workspace's rows are 404: the token's one workspace is the request's scope.
        assert (await c.get(f"/api/scans/{world.other['scan']}")).status_code == 404
        assert (await c.get(f"/api/scans/{world.other['scan']}/report")).status_code == 404
        assert (await c.get(f"/api/connections/{world.other['connection']}")).status_code == 404
        # A viewer changes nothing: editor and admin routes answer 403 forbidden_role.
        writes = [
            await c.post("/api/tokens", json={"name": "x", "workspace_id": world.a}),
            await c.post("/api/scans", json={"connection_id": world.tree["connection"], "sample_rows": 0}),
            await c.post(f"/api/checks/{world.tree['check']}/lock", json={"version": 1}),
            await c.delete(f"/api/tokens/{created['id']}"),
            await c.post(f"/api/findings/{world.tree['finding']}/acknowledge", json={"version": 1}),
            await c.get("/api/audit"),
        ]
        assert [r.status_code for r in writes] == [403] * len(writes), [r.text for r in writes]
        assert all(r.json()["detail"] == "forbidden_role" for r in writes)
    # The use was recorded, never the token.
    used = sql(world.env.owner, "SELECT last_used_at FROM api_tokens WHERE id = :i", i=created["id"])
    assert used[0][0] is not None


async def test_unknown_malformed_and_revoked_tokens_are_401(world: World) -> None:
    created = await new_token(world, world.a)
    async with bearer(world.env.app, "sfh_" + "x" * 43) as c:
        r = await c.get(f"/api/scans/{world.tree['scan']}")
        assert r.status_code == 401 and r.json()["detail"] == "invalid_token"
    # A Bearer header that carries no token is refused like an unknown token.
    async with AsyncClient(
        transport=ASGITransport(app=world.env.app),
        base_url=PUBLIC,
        headers={"Authorization": "Bearer", **CSRF},
    ) as c:
        r = await c.get(f"/api/scans/{world.tree['scan']}")
        assert r.status_code == 401 and r.json()["detail"] == "invalid_token"
    # Other schemes are not tokens: the proxy's HTTP basic auth and a cookie session keep
    # working as before (spec 044; the quickstart's gate sends Basic).
    basic = await world.admin.get(
        f"/api/scans/{world.tree['scan']}", headers={"Authorization": "Basic dXNlcjpwdw=="}
    )
    assert basic.status_code == 200, basic.text
    # Only the exact `Bearer` scheme claims the request; another word keeps the cookie path.
    other_scheme = await world.admin.get(
        f"/api/scans/{world.tree['scan']}", headers={"Authorization": "BearerX abc"}
    )
    assert other_scheme.status_code == 200, other_scheme.text
    # Without any credential the existing answer stays.
    async with badge_client(world.env.app) as c:
        r = await c.get(f"/api/scans/{world.tree['scan']}")
        assert r.status_code == 401 and r.json()["detail"] == "not_authenticated"
    # Revoking works once; a second delete answers 204 and writes no second audit entry.
    assert (await world.admin.delete(f"/api/tokens/{created['id']}")).status_code == 204
    assert (await world.admin.delete(f"/api/tokens/{created['id']}")).status_code == 204
    listed = (await world.admin.get("/api/tokens")).json()["items"]
    assert listed[0]["revoked_at"] is not None
    entries = await audit_entries(world, action="token.", object_id=created["id"])
    assert [e["action"] for e in entries] == ["token.revoked", "token.created"]
    assert entries[0]["before"] == {"name": created["name"], "prefix": created["prefix"]}
    assert entries[0]["after"] is None
    async with bearer(world.env.app, created["token"]) as c:
        r = await c.get(f"/api/scans/{world.tree['scan']}/report")
        assert r.status_code == 401 and r.json()["detail"] == "invalid_token"


async def test_the_badge_shows_the_newest_succeeded_scores_overall(world: World) -> None:
    created = await new_token(world, world.a, "badge")
    theirs = await world.other_admin.post("/api/tokens", json={"name": "b", "workspace_id": world.b})
    token_b = theirs.json()["token"]
    sql(
        world.env.owner,
        'UPDATE scans SET score = \'{"overall": 87.46, "low": 80.0, "high": 95.0}\'::jsonb,'
        " finished_at = now() WHERE id = :s",
        s=world.tree["scan"],
    )
    url = f"/api/badges/{world.tree['connection']}.svg"
    async with badge_client(world.env.app) as c:
        r = await c.get(url, params={"token": created["token"]})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("image/svg+xml")
        assert r.headers["cache-control"] == "no-store"
        # Embeddable from another origin: the <img> is refused under the site's same-origin policy.
        assert r.headers["cross-origin-resource-policy"] == "cross-origin"
        assert ">sahifa<" in r.text and ">87.5<" in r.text and "#1a7f37" in r.text
        assert world.tree["connection"] not in r.text
        assert (await c.get(url)).status_code == 401
        assert (await c.get(url)).json()["detail"] == "token_required"
        missing = await c.get(url, params={"token": "sfh_" + "z" * 43})
        assert missing.status_code == 401 and missing.json()["detail"] == "invalid_token"
        # A token of another workspace does not address this connection.
        assert (await c.get(url, params={"token": token_b})).status_code == 404
        # And the other workspace's own token does address its own connection (score null).
        theirs_ok = await c.get(f"/api/badges/{world.other['connection']}.svg", params={"token": token_b})
        assert theirs_ok.status_code == 200 and ">no score<" in theirs_ok.text
        # A failed scan is not shown: the badge says there was none.
        sql(
            world.env.owner,
            'UPDATE scans SET score = \'{"overall": 87.5, "low": 80.0, "high": 95.0}\'::jsonb WHERE id = :s',
            s=world.tree["scan"],
        )
        sql(
            world.env.owner,
            "INSERT INTO scans (id, connection_id, sample_rows, status, score, finished_at)"
            " VALUES (:i, :c, 0, 'failed', '{\"overall\": 12.0}'::jsonb, now())",
            i=str(uuid.uuid4()),
            c=world.tree["connection"],
        )
        still = await c.get(url, params={"token": created["token"]})
        assert still.status_code == 200 and ">87.5<" in still.text
        # A succeeded scan without an overall says so; with no succeeded scan: "no scan".
        sql(
            world.env.owner,
            "UPDATE scans SET score = '{\"overall\": null}'::jsonb, finished_at = now() - interval '1 minute'"
            " WHERE id = :s",
            s=world.tree["scan"],
        )
        no_score = await c.get(url, params={"token": created["token"]})
        assert no_score.status_code == 200 and ">no score<" in no_score.text and "#6e7781" in no_score.text
        sql(world.env.owner, "UPDATE scans SET status = 'failed' WHERE id = :s", s=world.tree["scan"])
        none = await c.get(url, params={"token": created["token"]})
        assert none.status_code == 200 and ">no scan<" in none.text and "#6e7781" in none.text
        # A revoked token is refused at once.
        assert (await world.admin.delete(f"/api/tokens/{created['id']}")).status_code == 204
        gone = await c.get(url, params={"token": created["token"]})
        assert gone.status_code == 401 and gone.json()["detail"] == "invalid_token"


async def test_last_used_at_is_written_at_most_once_a_minute(world: World) -> None:
    created = await new_token(world, world.a)
    url = f"/api/scans/{world.tree['scan']}"
    async with bearer(world.env.app, created["token"]) as c:
        assert (await c.get(url)).status_code == 200
    first = sql(world.env.owner, "SELECT last_used_at FROM api_tokens WHERE id = :i", i=created["id"])
    assert first[0][0] is not None
    # A second request within the minute leaves the recorded use where it was.
    async with bearer(world.env.app, created["token"]) as c:
        assert (await c.get(url)).status_code == 200
    again = sql(world.env.owner, "SELECT last_used_at FROM api_tokens WHERE id = :i", i=created["id"])
    assert again[0][0] == first[0][0]
    # Once the recorded use is older than a minute, the next request writes a new one.
    sql(
        world.env.owner,
        "UPDATE api_tokens SET last_used_at = now() - interval '2 minutes' WHERE id = :i",
        i=created["id"],
    )
    async with bearer(world.env.app, created["token"]) as c:
        assert (await c.get(url)).status_code == 200
    later = sql(world.env.owner, "SELECT last_used_at FROM api_tokens WHERE id = :i", i=created["id"])
    assert later[0][0] > first[0][0]


async def test_the_badge_shows_the_newest_succeeded_scan_not_an_older_one(world: World) -> None:
    created = await new_token(world, world.a)
    url = f"/api/badges/{world.tree['connection']}.svg"
    sql(
        world.env.owner,
        "UPDATE scans SET score = '{\"overall\": 87.5}'::jsonb, status = 'succeeded',"
        " finished_at = now() WHERE id = :s",
        s=world.tree["scan"],
    )
    sql(
        world.env.owner,
        "INSERT INTO scans (id, connection_id, sample_rows, status, score, finished_at, created_at)"
        " VALUES (:i, :c, 0, 'succeeded', '{\"overall\": 42.0}'::jsonb,"
        " now() - interval '1 day', now() - interval '1 day')",
        i=str(uuid.uuid4()),
        c=world.tree["connection"],
    )
    # A succeeded scan without an end time sorts last, whatever its creation time: no 33.0.
    sql(
        world.env.owner,
        "INSERT INTO scans (id, connection_id, sample_rows, status, score, finished_at, created_at)"
        " VALUES (:i, :c, 0, 'succeeded', '{\"overall\": 33.0}'::jsonb, NULL, now())",
        i=str(uuid.uuid4()),
        c=world.tree["connection"],
    )
    async with badge_client(world.env.app) as c:
        r = await c.get(url, params={"token": created["token"]})
        assert r.status_code == 200, r.text
        assert ">87.5<" in r.text and ">42.0<" not in r.text and ">33.0<" not in r.text
