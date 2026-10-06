"""StudioDesk enterprise API: orgs, members, watchlists, signals, audit, usage.

The enterprise layer deer-flow 2.0 deliberately ships without. Endpoints are
org-scoped: every handler resolves the caller from the auth context, the
repositories verify org membership (fail-closed — a foreign org is
indistinguishable from a missing one), and enterprise RBAC (admin / analyst /
viewer) is enforced inside the repositories on the write path.

Every mutating handler appends to the append-only audit log. The usage
endpoint family implements the contract monetization model:
``POST /orgs/{org_id}/runs/consume`` is the usage-pool gate between signal
detection and deep-dive escalation — it answers 402 when the committed pool
is exhausted, which is the moment the buyer is reminded the product costs
money and the moment overage is priced at renewal.
"""

import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.gateway.authz import require_permission
from deerflow.persistence.studiodesk import (
    OrgAccessError,
    OrgRoleError,
    UsagePoolExhaustedError,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/studiodesk", tags=["studiodesk"])

OrgPlan = Literal["free", "pro", "enterprise"]
MemberRole = Literal["admin", "analyst", "viewer"]
WatchlistStatus = Literal["active", "paused"]
SignalStatus = Literal["new", "escalated", "dismissed", "expired"]


# ---------------------------------------------------------------------------
# Response / request models


class OrgResponse(BaseModel):
    id: str
    name: str
    slug: str
    plan: str
    run_pool_size: int
    runs_used: int
    created_at: str
    updated_at: str


class OrgCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    slug: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")
    plan: OrgPlan = "enterprise"
    run_pool_size: int = Field(default=1000, ge=0)


class MemberResponse(BaseModel):
    id: str
    org_id: str
    user_id: str
    role: str
    created_at: str


class MemberAddRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    role: MemberRole = "analyst"


class WatchlistResponse(BaseModel):
    id: str
    org_id: str
    name: str
    topic: str
    keywords: list[str]
    sources: list[str]
    cadence_minutes: int
    status: str
    created_at: str
    updated_at: str


class WatchlistCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    topic: str = Field(..., min_length=1, max_length=255)
    keywords: list[str] = Field(default_factory=list, max_length=32)
    sources: list[str] = Field(default_factory=list, max_length=32)
    cadence_minutes: int = Field(default=1440, ge=15, le=10080)


class WatchlistPatchRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    topic: str | None = Field(default=None, min_length=1, max_length=255)
    keywords: list[str] | None = Field(default=None, max_length=32)
    sources: list[str] | None = Field(default=None, max_length=32)
    cadence_minutes: int | None = Field(default=None, ge=15, le=10080)
    status: WatchlistStatus | None = None


class SignalResponse(BaseModel):
    id: str
    org_id: str
    watchlist_id: str
    title: str
    url: str
    relevance: float | None
    summary: str
    status: str
    brief: str | None = None
    brief_thread_id: str | None = None
    created_at: str


class SignalPatchRequest(BaseModel):
    status: SignalStatus


class UsageResponse(BaseModel):
    run_pool_size: int
    runs_used: int
    runs_remaining: int


class AuditEntryResponse(BaseModel):
    id: str
    org_id: str
    user_id: str
    action: str
    resource_type: str
    resource_id: str
    detail: dict
    created_at: str


class SweepResponse(BaseModel):
    id: str
    org_id: str
    watchlist_id: str
    status: str
    result_count: int
    new_signal_count: int
    error: str
    started_at: str
    finished_at: str | None


class EscalateResponse(BaseModel):
    signal: SignalResponse
    runs_remaining: int


# ---------------------------------------------------------------------------
# Helpers


def _current_user_id(request: Request) -> str:
    user = getattr(request.state, "user", None)
    user_id = getattr(user, "id", None)
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication required")
    return str(user_id)


def _map_access_error(exc: Exception) -> HTTPException:
    if isinstance(exc, OrgAccessError):
        return HTTPException(status_code=404, detail="Organization not found")
    if isinstance(exc, OrgRoleError):
        return HTTPException(status_code=403, detail=f"Role not permitted: {exc}")
    return HTTPException(status_code=500, detail="Internal error")


def _repos(request: Request) -> tuple[Any, Any, Any, Any]:
    """(orgs, watchlists, signals, audit) from app.state; 503 on memory backend."""
    orgs = getattr(request.app.state, "studiodesk_org_repo", None)
    if orgs is None:
        raise HTTPException(status_code=503, detail="StudioDesk persistence unavailable (memory backend)")
    return (
        orgs,
        request.app.state.studiodesk_watchlist_repo,
        request.app.state.studiodesk_signal_repo,
        request.app.state.studiodesk_audit_repo,
    )


async def _audit(
    request: Request,
    org_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    detail: dict | None = None,
) -> None:
    _, _, _, audit = _repos(request)
    try:
        await audit.append(
            org_id,
            user_id=_current_user_id(request),
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail or {},
        )
    except Exception:  # noqa: BLE001 — audit must never break the main path
        logger.exception("studiodesk audit append failed action=%s", action)


# ---------------------------------------------------------------------------
# Orgs


@router.get("/orgs", response_model=list[OrgResponse])
@require_permission("studiodesk", "read")
async def list_my_orgs(request: Request) -> list[OrgResponse]:
    orgs, _, _, _ = _repos(request)
    rows = await orgs.list_my_orgs(user_id=_current_user_id(request))
    return [OrgResponse(**r) for r in rows]


@router.post("/orgs", response_model=OrgResponse, status_code=201)
@require_permission("studiodesk", "write")
async def create_org(body: OrgCreateRequest, request: Request) -> OrgResponse:
    orgs, _, _, audit = _repos(request)
    user_id = _current_user_id(request)
    row = await orgs.create_org(
        name=body.name,
        slug=body.slug,
        plan=body.plan,
        run_pool_size=body.run_pool_size,
        owner_user_id=user_id,
    )
    await _audit(request, row["id"], "org.create", "org", row["id"], {"name": body.name, "plan": body.plan})
    return OrgResponse(**row)


@router.get("/orgs/{org_id}/members", response_model=list[MemberResponse])
@require_permission("studiodesk", "read")
async def list_members(org_id: str, request: Request) -> list[MemberResponse]:
    orgs, _, _, _ = _repos(request)
    try:
        rows = await orgs.list_members(org_id, user_id=_current_user_id(request))
    except OrgAccessError as exc:
        raise _map_access_error(exc) from exc
    return [MemberResponse(**r) for r in rows]


@router.post("/orgs/{org_id}/members", response_model=MemberResponse, status_code=201)
@require_permission("studiodesk", "write")
async def add_member(org_id: str, body: MemberAddRequest, request: Request) -> MemberResponse:
    orgs, _, _, _ = _repos(request)
    try:
        row = await orgs.add_member(org_id, new_user_id=body.user_id, role=body.role, user_id=_current_user_id(request))
    except (OrgAccessError, OrgRoleError) as exc:
        raise _map_access_error(exc) from exc
    await _audit(request, org_id, "org.add_member", "org", org_id, {"role": body.role})
    return MemberResponse(**row)


@router.get("/orgs/{org_id}/usage", response_model=UsageResponse)
@require_permission("studiodesk", "read")
async def org_usage(org_id: str, request: Request) -> UsageResponse:
    orgs, _, _, _ = _repos(request)
    try:
        return UsageResponse(**await orgs.usage(org_id, user_id=_current_user_id(request)))
    except OrgAccessError as exc:
        raise _map_access_error(exc) from exc


@router.post("/orgs/{org_id}/runs/consume", response_model=UsageResponse)
@require_permission("signals", "write")
async def consume_run(org_id: str, request: Request) -> UsageResponse:
    """The usage-pool gate: debit one deep-dive run before escalation.

    402 Payment Required when the committed pool is exhausted — overage is a
    commercial conversation (renewal), not an API state.
    """
    orgs, _, _, _ = _repos(request)
    user_id = _current_user_id(request)
    try:
        await orgs.consume_run(org_id, user_id=user_id)
        usage = await orgs.usage(org_id, user_id=user_id)
    except UsagePoolExhaustedError as exc:
        raise HTTPException(
            status_code=402,
            detail="Usage pool exhausted — overage is priced at contract renewal",
        ) from exc
    except (OrgAccessError, OrgRoleError) as exc:
        raise _map_access_error(exc) from exc
    await _audit(request, org_id, "org.consume_run", "org", org_id, {"runs_remaining": usage["runs_remaining"]})
    return UsageResponse(**usage)


# ---------------------------------------------------------------------------
# Watchlists


@router.get("/orgs/{org_id}/watchlists", response_model=list[WatchlistResponse])
@require_permission("watchlists", "read")
async def list_watchlists(org_id: str, request: Request) -> list[WatchlistResponse]:
    _, watchlists, _, _ = _repos(request)
    try:
        rows = await watchlists.list(org_id, user_id=_current_user_id(request))
    except OrgAccessError as exc:
        raise _map_access_error(exc) from exc
    return [WatchlistResponse(**r) for r in rows]


@router.post("/orgs/{org_id}/watchlists", response_model=WatchlistResponse, status_code=201)
@require_permission("watchlists", "write")
async def create_watchlist(org_id: str, body: WatchlistCreateRequest, request: Request) -> WatchlistResponse:
    _, watchlists, _, _ = _repos(request)
    try:
        row = await watchlists.create(
            org_id,
            name=body.name,
            topic=body.topic,
            keywords=body.keywords,
            sources=body.sources,
            cadence_minutes=body.cadence_minutes,
            user_id=_current_user_id(request),
        )
    except (OrgAccessError, OrgRoleError) as exc:
        raise _map_access_error(exc) from exc
    await _audit(request, org_id, "watchlist.create", "watchlist", row["id"], {"name": body.name})
    return WatchlistResponse(**row)


@router.patch("/orgs/{org_id}/watchlists/{watchlist_id}", response_model=WatchlistResponse)
@require_permission("watchlists", "write")
async def patch_watchlist(org_id: str, watchlist_id: str, body: WatchlistPatchRequest, request: Request) -> WatchlistResponse:
    _, watchlists, _, _ = _repos(request)
    changes = body.model_dump(exclude_unset=True)
    try:
        row = await watchlists.patch(org_id, watchlist_id, changes=changes, user_id=_current_user_id(request))
    except (OrgAccessError, OrgRoleError) as exc:
        raise _map_access_error(exc) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    await _audit(request, org_id, "watchlist.patch", "watchlist", watchlist_id, {"fields": sorted(changes)})
    return WatchlistResponse(**row)


@router.delete("/orgs/{org_id}/watchlists/{watchlist_id}", status_code=204)
@require_permission("watchlists", "delete")
async def delete_watchlist(org_id: str, watchlist_id: str, request: Request) -> None:
    _, watchlists, _, _ = _repos(request)
    try:
        deleted = await watchlists.delete(org_id, watchlist_id, user_id=_current_user_id(request))
    except (OrgAccessError, OrgRoleError) as exc:
        raise _map_access_error(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    await _audit(request, org_id, "watchlist.delete", "watchlist", watchlist_id, {})


# ---------------------------------------------------------------------------
# Signals


@router.get("/orgs/{org_id}/signals", response_model=list[SignalResponse])
@require_permission("signals", "read")
async def list_signals(
    org_id: str,
    request: Request,
    watchlist_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[SignalResponse]:
    _, _, signals, _ = _repos(request)
    try:
        rows = await signals.list(org_id, watchlist_id=watchlist_id, status=status, limit=limit, user_id=_current_user_id(request))
    except OrgAccessError as exc:
        raise _map_access_error(exc) from exc
    return [SignalResponse(**r) for r in rows]


@router.patch("/orgs/{org_id}/signals/{signal_id}", response_model=SignalResponse)
@require_permission("signals", "write")
async def patch_signal(org_id: str, signal_id: str, body: SignalPatchRequest, request: Request) -> SignalResponse:
    _, _, signals, _ = _repos(request)
    try:
        row = await signals.set_status(org_id, signal_id, status=body.status, user_id=_current_user_id(request))
    except (OrgAccessError, OrgRoleError) as exc:
        raise _map_access_error(exc) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="Signal not found")
    await _audit(request, org_id, "signal.status", "signal", signal_id, {"status": body.status})
    return SignalResponse(**row)


# ---------------------------------------------------------------------------
# Sweeps (monitoring engine)


def _sweep_repo(request: Request) -> Any:
    repo = getattr(request.app.state, "studiodesk_sweep_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="StudioDesk persistence unavailable (memory backend)")
    return repo


@router.post("/orgs/{org_id}/watchlists/{watchlist_id}/sweep", response_model=SweepResponse)
@require_permission("watchlists", "write")
async def trigger_sweep(org_id: str, watchlist_id: str, request: Request) -> SweepResponse:
    """Run one sweep immediately (same engine the background service uses)."""
    orgs, watchlists, _, _ = _repos(request)
    engine = getattr(request.app.state, "studiodesk_engine", None)
    if engine is None:
        raise HTTPException(status_code=503, detail="StudioDesk sweep engine not running (disabled in config)")
    user_id = _current_user_id(request)
    try:
        await orgs.require_role(org_id, ("admin", "analyst"), user_id=user_id)
        watchlist = await watchlists.get(org_id, watchlist_id, user_id=user_id)
    except (OrgAccessError, OrgRoleError) as exc:
        raise _map_access_error(exc) from exc
    if watchlist is None:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    result = await engine.sweep_watchlist(watchlist)
    await _audit(
        request,
        org_id,
        "watchlist.sweep",
        "watchlist",
        watchlist_id,
        {"new_signals": result.get("new_signal_count", 0)},
    )
    return SweepResponse(**result)


@router.get("/orgs/{org_id}/watchlists/{watchlist_id}/sweeps", response_model=list[SweepResponse])
@require_permission("watchlists", "read")
async def list_sweeps(org_id: str, watchlist_id: str, request: Request, limit: int = Query(default=20, ge=1, le=100)) -> list[SweepResponse]:
    orgs, _, _, _ = _repos(request)
    sweeps = _sweep_repo(request)
    try:
        await orgs.require_member(org_id, user_id=_current_user_id(request))
    except OrgAccessError as exc:
        raise _map_access_error(exc) from exc
    rows = await sweeps.latest_for(org_id, watchlist_id, limit=limit)
    return [SweepResponse(**r) for r in rows]


# ---------------------------------------------------------------------------
# Escalation (deep dive through the usage-pool gate)


@router.post("/orgs/{org_id}/signals/{signal_id}/escalate", response_model=EscalateResponse)
@require_permission("signals", "write")
async def escalate_signal(org_id: str, signal_id: str, request: Request) -> EscalateResponse:
    """Escalate a signal into an agent-written research brief.

    Order matters and is the product's monetization contract: the run is
    debited from the org's usage pool FIRST (402 when exhausted), and only
    then is the deep-dive research launched — the same non-HTTP launch path
    scheduled tasks use, polled to completion in a background task that
    stores the markdown brief back on the signal. A failed run stays
    escalated and the brief records the failure (the debit is real).
    """
    orgs, watchlists, signals, _ = _repos(request)
    user_id = _current_user_id(request)
    try:
        remaining = await orgs.consume_run(org_id, user_id=user_id)
        row = await signals.set_status(org_id, signal_id, status="escalated", user_id=user_id)
    except UsagePoolExhaustedError as exc:
        raise HTTPException(
            status_code=402,
            detail="Usage pool exhausted — overage is priced at contract renewal",
        ) from exc
    except (OrgAccessError, OrgRoleError) as exc:
        raise _map_access_error(exc) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="Signal not found")

    from app.studiodesk.deepdive import schedule_deep_dive

    watchlist = await watchlists.get(org_id, row["watchlist_id"], user_id=user_id)
    if watchlist is not None:
        task = schedule_deep_dive(
            request.app,
            org_id=org_id,
            signal=row,
            watchlist=watchlist,
            owner_user_id=user_id,
            signals_repo=signals,
        )
        pending = getattr(request.app.state, "studiodesk_deep_dive_tasks", None)
        if pending is None:
            pending = request.app.state.studiodesk_deep_dive_tasks = set()
        pending.add(task)
        task.add_done_callback(pending.discard)
    await _audit(
        request,
        org_id,
        "signal.escalate",
        "signal",
        signal_id,
        {"runs_remaining": remaining, "deep_dive": "launched"},
    )
    return EscalateResponse(signal=SignalResponse(**row), runs_remaining=remaining)


# ---------------------------------------------------------------------------
# Digest (last-N-hours briefing, grouped by watchlist)


@router.get("/orgs/{org_id}/digest")
@require_permission("signals", "read")
async def org_digest(org_id: str, request: Request, hours: int = Query(default=24, ge=1, le=168)) -> dict[str, Any]:
    from datetime import UTC, datetime, timedelta

    orgs, watchlists, signals, _ = _repos(request)
    try:
        await orgs.require_member(org_id, user_id=_current_user_id(request))
    except OrgAccessError as exc:
        raise _map_access_error(exc) from exc

    cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    rows = await signals.list(org_id, limit=500)
    recent = [r for r in rows if (r.get("created_at") or "") >= cutoff]
    wls = {w["id"]: w for w in await watchlists.list(org_id)}

    groups: dict[str, list[dict[str, Any]]] = {}
    for signal in sorted(recent, key=lambda s: s.get("created_at") or "", reverse=True):
        groups.setdefault(signal["watchlist_id"], []).append(signal)
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "window_hours": hours,
        "total": len(recent),
        "groups": [
            {
                "watchlist_id": wid,
                "watchlist_name": wls.get(wid, {}).get("name", "(deleted watchlist)"),
                "signals": group,
            }
            for wid, group in groups.items()
        ],
    }


# ---------------------------------------------------------------------------
# Audit log


@router.get("/orgs/{org_id}/audit", response_model=list[AuditEntryResponse])
@require_permission("studiodesk", "read")
async def list_audit(org_id: str, request: Request, limit: int = Query(default=100, ge=1, le=500)) -> list[AuditEntryResponse]:
    orgs, _, _, audit = _repos(request)
    try:
        await orgs.require_member(org_id, user_id=_current_user_id(request))
    except OrgAccessError as exc:
        raise _map_access_error(exc) from exc
    rows = await audit.list(org_id, limit=limit)
    return [AuditEntryResponse(**r) for r in rows]
