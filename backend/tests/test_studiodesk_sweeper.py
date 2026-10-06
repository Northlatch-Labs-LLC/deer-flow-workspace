"""Tests for the StudioDesk monitoring engine (sweep → diff → signals).

The sweep engine is exercised with a stubbed search provider — no network,
deterministic results — covering: first sweep creates signals, unchanged
results create nothing, changed results create exactly the delta, search
failure records a failed sweep without raising, and the escalation endpoint
enforces the usage-pool gate (debit → 402 when exhausted).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from app.gateway.authz import AuthContext, Permissions
from app.gateway.routers import studiodesk
from app.studiodesk.sweeper import SweepEngine, build_query, result_hash
from deerflow.persistence.engine import get_session_factory, init_engine
from deerflow.persistence.studiodesk import (
    OrgRepository,
    SignalRepository,
    SweepRepository,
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


class _StubAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any) -> Response:
        user_id = request.headers.get("x-test-user", "user-a")
        user = SimpleNamespace(id=user_id, system_role="user")
        request.state.user = user
        request.state.auth = AuthContext(user=user, permissions=list(_STUB_PERMISSIONS))
        token = set_current_user(user)
        try:
            return await call_next(request)
        finally:
            reset_current_user(token)


def _run(fn, /, *args, **kwargs):
    return anyio.run(lambda: fn(*args, **kwargs))


def _results(*items: tuple[str, str]) -> list[dict[str, Any]]:
    return [{"title": t, "url": u, "snippet": f"snippet {t}"} for t, u in items]


class _StubSearch:
    """Scripted search results; raises when scripted with an exception."""

    def __init__(self, payload: list[dict[str, Any]] | Exception) -> None:
        self.payload = payload
        self.calls: list[str] = []

    async def __call__(self, query: str, max_results: int) -> list[dict[str, Any]]:
        self.calls.append(query)
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload[:max_results]


@pytest.fixture()
def env(tmp_path):
    """Async-initialized repos + org + watchlist, exposed as attributes."""

    class _Env:
        pass

    env_ = _Env()

    async def _setup() -> None:
        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'sweeper.db'}", sqlite_dir=str(tmp_path))
        sf = get_session_factory()
        assert sf is not None
        env_.sf = sf
        env_.orgs = OrgRepository(sf)
        env_.watchlists = WatchlistRepository(sf, env_.orgs)
        env_.signals = SignalRepository(sf, env_.orgs)
        env_.sweeps = SweepRepository(sf)
        env_.org = await env_.orgs.create_org(name="Acme", slug="acme", owner_user_id="user-a")
        env_.watchlist = await env_.watchlists.create(
            env_.org["id"],
            name="Competitor X",
            topic="Competitor X launch",
            keywords=["pricing"],
            user_id="user-a",
        )

    anyio.run(_setup)
    return env_


def _engine(env, search) -> SweepEngine:
    return SweepEngine(
        watchlists=env.watchlists,
        signals=env.signals,
        sweeps=env.sweeps,
        search=search,
        max_results=8,
    )


def _sweep(env, search) -> dict:
    return _run(_engine(env, search).sweep_watchlist, env.watchlist)


class TestSweepDiff:
    def test_first_sweep_records_all_results_as_signals(self, env):
        search = _StubSearch(_results(("X launches v2", "https://x.com/v2"), ("X pricing", "https://x.com/p")))
        result = _sweep(env, search)
        assert result["status"] == "completed"
        assert result["result_count"] == 2
        assert result["new_signal_count"] == 2
        signals = _run(env.signals.list, env.org["id"], user_id="user-a")
        assert len(signals) == 2
        assert {s["status"] for s in signals} == {"new"}

    def test_unchanged_second_sweep_creates_nothing(self, env):
        payload = _results(("X launches v2", "https://x.com/v2"))
        _sweep(env, _StubSearch(payload))
        second = _sweep(env, _StubSearch(payload))
        assert second["new_signal_count"] == 0
        signals = _run(env.signals.list, env.org["id"], user_id="user-a")
        assert len(signals) == 1

    def test_changed_result_creates_exactly_the_delta(self, env):
        _sweep(env, _StubSearch(_results(("X launches v2", "https://x.com/v2"))))
        second = _sweep(
            env,
            _StubSearch(_results(("X launches v2", "https://x.com/v2"), ("X raises prices", "https://x.com/pricing"))),
        )
        assert second["new_signal_count"] == 1
        signals = _run(env.signals.list, env.org["id"], user_id="user-a")
        assert len(signals) == 2
        assert any("raises prices" in s["title"] for s in signals)

    def test_search_failure_records_failed_sweep_and_reschedules(self, env):
        result = _sweep(env, _StubSearch(RuntimeError("search backend down")))
        assert result["status"] == "failed"
        assert "search backend down" in result["error"]
        history = _run(env.sweeps.latest_for, env.org["id"], env.watchlist["id"])
        assert history[0]["status"] == "failed"
        # watchlist still marked swept so the cadence loop does not hot-spin
        due = _run(env.watchlists.list_due)
        assert all(w["id"] != env.watchlist["id"] for w in due)

    def test_query_builds_from_topic_and_keywords(self, env):
        search = _StubSearch(_results(("t", "u")))
        _sweep(env, search)
        assert search.calls == ["Competitor X launch pricing"]


class TestHashing:
    def test_hash_is_stable_and_discriminating(self):
        assert result_hash("u", "t") == result_hash("u", "t")
        assert result_hash("u", "t") != result_hash("u", "t2")

    def test_build_query_caps_length(self):
        query = build_query({"topic": "x" * 500, "keywords": []})
        assert len(query) <= 400


class TestEscalateEndpoint:
    def _client(self, env) -> TestClient:
        app = FastAPI()
        app.add_middleware(_StubAuthMiddleware)
        app.state.studiodesk_org_repo = env.orgs
        app.state.studiodesk_watchlist_repo = env.watchlists
        app.state.studiodesk_signal_repo = env.signals
        app.state.studiodesk_audit_repo = None
        app.state.studiodesk_sweep_repo = env.sweeps
        app.state.studiodesk_engine = None
        app.include_router(studiodesk.router)
        return TestClient(app)

    def test_escalate_debits_pool_then_402(self, env):
        # shrink the pool to 1 for the test
        async def _shrink() -> None:
            from sqlalchemy import update as sa_update

            from deerflow.persistence.studiodesk.model import OrgRow

            async with env.sf() as session:
                await session.execute(sa_update(OrgRow).where(OrgRow.id == env.org["id"]).values(run_pool_size=1))
                await session.commit()

        _run(_shrink)
        _sweep(env, _StubSearch(_results(("Signal one", "https://x.com/1"))))
        signal = _run(env.signals.list, env.org["id"], user_id="user-a")[0]
        client = self._client(env)

        ok = client.post(f"/api/studiodesk/orgs/{env.org['id']}/signals/{signal['id']}/escalate")
        assert ok.status_code == 200
        assert ok.json()["runs_remaining"] == 0
        assert ok.json()["signal"]["status"] == "escalated"

        _sweep(env, _StubSearch(_results(("Signal two", "https://x.com/2"))))
        second = _run(env.signals.list, env.org["id"], user_id="user-a", status="new")[0]
        denied = client.post(f"/api/studiodesk/orgs/{env.org['id']}/signals/{second['id']}/escalate")
        assert denied.status_code == 402

    def test_manual_sweep_endpoint_uses_engine(self, env):
        app = FastAPI()
        app.add_middleware(_StubAuthMiddleware)
        app.state.studiodesk_org_repo = env.orgs
        app.state.studiodesk_watchlist_repo = env.watchlists
        app.state.studiodesk_signal_repo = env.signals
        app.state.studiodesk_audit_repo = None
        app.state.studiodesk_sweep_repo = env.sweeps
        app.state.studiodesk_engine = _engine(env, _StubSearch(_results(("t", "u"))))
        app.include_router(studiodesk.router)
        client = TestClient(app)

        resp = client.post(f"/api/studiodesk/orgs/{env.org['id']}/watchlists/{env.watchlist['id']}/sweep")
        assert resp.status_code == 200
        assert resp.json()["new_signal_count"] == 1

        history = client.get(f"/api/studiodesk/orgs/{env.org['id']}/watchlists/{env.watchlist['id']}/sweeps")
        assert history.status_code == 200
        assert history.json()[0]["status"] == "completed"

    def test_manual_sweep_returns_503_when_engine_disabled(self, env):
        client = self._client(env)
        resp = client.post(f"/api/studiodesk/orgs/{env.org['id']}/watchlists/{env.watchlist['id']}/sweep")
        assert resp.status_code == 503
