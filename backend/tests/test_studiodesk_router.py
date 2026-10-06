"""Router tests for the StudioDesk enterprise API.

Harness mirrors ``test_projects_router.py``: real SQLAlchemy repositories on
a temp sqlite engine + TestClient with a stub auth middleware that mirrors
production ``AuthMiddleware`` (``request.state.user`` / ``request.state.auth``
+ the user ContextVar). The user id comes from a header so one app can drive
multiple identities — which is exactly what the org-isolation and RBAC
assertions need (admin vs analyst vs viewer vs outsider).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from app.gateway.authz import AuthContext, Permissions
from app.gateway.routers import studiodesk
from deerflow.persistence.engine import get_session_factory, init_engine
from deerflow.persistence.studiodesk import (
    AuditLogRepository,
    OrgRepository,
    SignalRepository,
    WatchlistRepository,
)
from deerflow.runtime.user_context import reset_current_user, set_current_user

_STUB_PERMISSIONS: list[str] = [
    Permissions.STUDIODESK_ORGS_READ,
    Permissions.STUDIODESK_ORGS_WRITE,
    Permissions.STUDIODESK_WATCHLISTS_READ,
    Permissions.STUDIODESK_WATCHLISTS_WRITE,
    Permissions.STUDIODESK_WATCHLISTS_DELETE,
    Permissions.STUDIODESK_SIGNALS_READ,
    Permissions.STUDIODESK_SIGNALS_WRITE,
]

_USER_HEADER = "x-test-user"
_PERMISSIONS_HEADER = "x-test-permissions"


class _StubAuthMiddleware(BaseHTTPMiddleware):
    """Same contract as the projects router tests: stamps user + AuthContext
    and sets the user ContextVar the repositories resolve ownership from."""

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        user_id = request.headers.get(_USER_HEADER, "user-a")
        user = SimpleNamespace(id=user_id, system_role="user")
        request.state.user = user
        permissions_header = request.headers.get(_PERMISSIONS_HEADER)
        permissions = permissions_header.split(",") if permissions_header else list(_STUB_PERMISSIONS)
        request.state.auth = AuthContext(user=user, permissions=permissions)
        token = set_current_user(user)
        try:
            return await call_next(request)
        finally:
            reset_current_user(token)


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(_StubAuthMiddleware)
    sf = get_session_factory()
    assert sf is not None
    org_repo = OrgRepository(sf)
    app.state.studiodesk_org_repo = org_repo
    app.state.studiodesk_watchlist_repo = WatchlistRepository(sf, org_repo)
    app.state.studiodesk_signal_repo = SignalRepository(sf, org_repo)
    app.state.studiodesk_audit_repo = AuditLogRepository(sf)
    app.include_router(studiodesk.router)
    return app


@pytest.fixture()
def app_and_client(tmp_path):
    """Async-built app exposed for direct repo access (signal seeding)."""

    async def _make():
        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'studiodesk.db'}", sqlite_dir=str(tmp_path))
        app = _build_app()
        return app, TestClient(app)

    import asyncio

    loop = asyncio.new_event_loop()
    try:
        app, client = loop.run_until_complete(_make())
    finally:
        loop.close()
    yield app, client


def _create_org(client: TestClient, user: str = "user-a", **overrides) -> dict:
    payload = {"name": "Acme Intelligence", "slug": "acme", "run_pool_size": 2}
    payload.update(overrides)
    resp = client.post("/api/studiodesk/orgs", json=payload, headers={_USER_HEADER: user})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _create_watchlist(client: TestClient, org_id: str, user: str = "user-a", **overrides) -> dict:
    payload = {
        "name": "Competitor X",
        "topic": "Competitor X product launches",
        "keywords": ["launch", "pricing"],
        "sources": ["competitorx.com"],
        "cadence_minutes": 240,
    }
    payload.update(overrides)
    resp = client.post(f"/api/studiodesk/orgs/{org_id}/watchlists", json=payload, headers={_USER_HEADER: user})
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestOrgLifecycle:
    def test_create_org_makes_creator_admin(self, app_and_client):
        _, client = app_and_client
        org = _create_org(client)
        assert org["slug"] == "acme"
        assert org["run_pool_size"] == 2
        members = client.get(f"/api/studiodesk/orgs/{org['id']}/members").json()
        assert len(members) == 1
        assert members[0]["role"] == "admin"
        assert members[0]["user_id"] == "user-a"

    def test_orgs_listed_are_scoped_to_member(self, app_and_client):
        _, client = app_and_client
        _create_org(client, user="user-a")
        _create_org(client, user="user-b", name="Other Corp", slug="other")
        mine = client.get("/api/studiodesk/orgs", headers={_USER_HEADER: "user-a"}).json()
        assert [o["slug"] for o in mine] == ["acme"]

    def test_outsider_gets_404_not_403(self, app_and_client):
        """Fail-closed: a foreign org is indistinguishable from a missing one."""
        _, client = app_and_client
        org = _create_org(client, user="user-a")
        resp = client.get(f"/api/studiodesk/orgs/{org['id']}/members", headers={_USER_HEADER: "user-z"})
        assert resp.status_code == 404


class TestRbac:
    def test_viewer_cannot_create_watchlist(self, app_and_client):
        _, client = app_and_client
        org = _create_org(client, user="user-a")
        client.post(
            f"/api/studiodesk/orgs/{org['id']}/members",
            json={"user_id": "user-v", "role": "viewer"},
        )
        resp = client.post(
            f"/api/studiodesk/orgs/{org['id']}/watchlists",
            json={"name": "x", "topic": "y"},
            headers={_USER_HEADER: "user-v"},
        )
        assert resp.status_code == 403

    def test_only_admin_adds_members(self, app_and_client):
        _, client = app_and_client
        org = _create_org(client, user="user-a")
        client.post(
            f"/api/studiodesk/orgs/{org['id']}/members",
            json={"user_id": "user-n", "role": "analyst"},
        )
        resp = client.post(
            f"/api/studiodesk/orgs/{org['id']}/members",
            json={"user_id": "user-x", "role": "viewer"},
            headers={_USER_HEADER: "user-n"},  # analyst is not admin
        )
        assert resp.status_code == 403

    def test_analyst_can_create_watchlist(self, app_and_client):
        _, client = app_and_client
        org = _create_org(client, user="user-a")
        client.post(
            f"/api/studiodesk/orgs/{org['id']}/members",
            json={"user_id": "user-n", "role": "analyst"},
        )
        wl = _create_watchlist(client, org["id"], user="user-n")
        assert wl["status"] == "active"


class TestWatchlists:
    def test_full_crud_and_cross_org_isolation(self, app_and_client):
        _, client = app_and_client
        org_a = _create_org(client, user="user-a")
        org_b = _create_org(client, user="user-b", name="B", slug="b-org")
        wl = _create_watchlist(client, org_a["id"])

        # outsider (user-b, member of a different org) sees nothing
        assert client.get(f"/api/studiodesk/orgs/{org_a['id']}/watchlists", headers={_USER_HEADER: "user-b"}).status_code == 404
        # even with a valid watchlist id from another org context
        assert client.get(f"/api/studiodesk/orgs/{org_b['id']}/watchlists", headers={_USER_HEADER: "user-b"}).json() == []

        patched = client.patch(
            f"/api/studiodesk/orgs/{org_a['id']}/watchlists/{wl['id']}",
            json={"status": "paused", "cadence_minutes": 60},
        )
        assert patched.status_code == 200
        assert patched.json()["status"] == "paused"
        assert patched.json()["cadence_minutes"] == 60

        assert client.delete(f"/api/studiodesk/orgs/{org_a['id']}/watchlists/{wl['id']}").status_code == 204
        assert client.get(f"/api/studiodesk/orgs/{org_a['id']}/watchlists").json() == []


class TestUsagePoolGate:
    def test_consume_decrements_then_402(self, app_and_client):
        """The monetization moment: pool of 2, third run is 402 Payment Required."""
        _, client = app_and_client
        org = _create_org(client, run_pool_size=2)

        first = client.post(f"/api/studiodesk/orgs/{org['id']}/runs/consume")
        assert first.status_code == 200
        assert first.json()["runs_remaining"] == 1

        second = client.post(f"/api/studiodesk/orgs/{org['id']}/runs/consume")
        assert second.json()["runs_remaining"] == 0

        third = client.post(f"/api/studiodesk/orgs/{org['id']}/runs/consume")
        assert third.status_code == 402

        usage = client.get(f"/api/studiodesk/orgs/{org['id']}/usage").json()
        assert usage["runs_used"] == 2

    def test_viewer_cannot_consume(self, app_and_client):
        _, client = app_and_client
        org = _create_org(client)
        client.post(f"/api/studiodesk/orgs/{org['id']}/members", json={"user_id": "user-v", "role": "viewer"})
        resp = client.post(f"/api/studiodesk/orgs/{org['id']}/runs/consume", headers={_USER_HEADER: "user-v"})
        assert resp.status_code == 403


class TestSignalsAndAudit:
    def test_signals_flow_and_audit_trail(self, app_and_client):
        app, client = app_and_client
        org = _create_org(client)
        wl = _create_watchlist(client, org["id"])

        # The signal engine records with an explicit system context (not an
        # HTTP caller) — seed one signal directly through the repository.
        import asyncio

        loop = asyncio.new_event_loop()
        try:
            signal = loop.run_until_complete(
                app.state.studiodesk_signal_repo.record(
                    org["id"],
                    watchlist_id=wl["id"],
                    title="Competitor X launched v2 pricing",
                    url="https://competitorx.com/pricing",
                    content_hash="abc123",
                    relevance=0.92,
                    summary="Pricing page changed: new enterprise tier.",
                )
            )
        finally:
            loop.close()

        listed = client.get(f"/api/studiodesk/orgs/{org['id']}/signals").json()
        assert len(listed) == 1
        assert listed[0]["relevance"] == pytest.approx(0.92)
        assert listed[0]["status"] == "new"

        escalated = client.patch(f"/api/studiodesk/orgs/{org['id']}/signals/{signal['id']}", json={"status": "escalated"})
        assert escalated.status_code == 200
        assert escalated.json()["status"] == "escalated"

        # Every mutation above must appear in the append-only audit log.
        audit = client.get(f"/api/studiodesk/orgs/{org['id']}/audit").json()
        actions = [e["action"] for e in audit]
        assert "org.create" in actions
        assert "watchlist.create" in actions
        assert "signal.status" in actions
        # newest first
        assert actions[0] == "signal.status"

    def test_audit_requires_membership(self, app_and_client):
        _, client = app_and_client
        org = _create_org(client, user="user-a")
        resp = client.get(f"/api/studiodesk/orgs/{org['id']}/audit", headers={_USER_HEADER: "user-z"})
        assert resp.status_code == 404


class TestPermissionGating:
    def test_narrowed_permissions_get_403(self, app_and_client):
        _, client = app_and_client
        org = _create_org(client, user="user-a")
        resp = client.post(
            f"/api/studiodesk/orgs/{org['id']}/watchlists",
            json={"name": "x", "topic": "y"},
            headers={_USER_HEADER: "user-a", _PERMISSIONS_HEADER: "studiodesk:read"},
        )
        assert resp.status_code == 403

    def test_memory_backend_returns_503(self, tmp_path):
        app = FastAPI()
        app.add_middleware(_StubAuthMiddleware)
        app.state.studiodesk_org_repo = None
        app.include_router(studiodesk.router)
        client = TestClient(app)
        assert client.get("/api/studiodesk/orgs").status_code == 503
