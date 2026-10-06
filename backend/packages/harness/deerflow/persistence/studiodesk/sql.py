"""SQLAlchemy-backed StudioDesk repositories.

Every org-scoped method takes ``org_id`` and resolves the caller via
``resolve_user_id(..., AUTO)``, verifies membership, and only then queries.
Cross-org data is indistinguishable from missing data (fail-closed), matching
the ``ProjectRepository`` contract. Write methods additionally verify the
member role where the enterprise RBAC model requires it (admin manages
members; analyst-or-admin edits watchlists; viewer is read-only).

``consume_run`` is the usage-pool gate: it atomically increments
``runs_used`` only while the pool has capacity, returning the remaining
balance — or ``None`` when the pool is exhausted (the router maps that to
402 Payment Required, the monetization moment in the workflow diagram).
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from deerflow.persistence.studiodesk.model import (
    AuditLogRow,
    OrgMemberRow,
    OrgRow,
    SignalRow,
    SweepRow,
    WatchlistRow,
)
from deerflow.runtime.user_context import AUTO, _AutoSentinel, resolve_user_id
from deerflow.utils.time import coerce_iso

logger = logging.getLogger(__name__)

OrgRole = str  # "admin" | "analyst" | "viewer"
SignalStatus = str  # "new" | "escalated" | "dismissed" | "expired"


def _new_id() -> str:
    return uuid.uuid4().hex


class OrgAccessError(LookupError):
    """Caller is not a member of the org (or the org does not exist)."""


class OrgRoleError(PermissionError):
    """Caller's role does not allow this action."""


class UsagePoolExhaustedError(RuntimeError):
    """Org has consumed its committed deep-dive run pool."""


def _iso_row(row: Any) -> dict[str, Any]:
    d = row.to_dict()
    for key, val in list(d.items()):
        if isinstance(val, datetime):
            d[key] = coerce_iso(val)
    return d


class OrgRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def _membership(self, session: AsyncSession, org_id: str, user_id: str) -> OrgMemberRow | None:
        result = await session.execute(select(OrgMemberRow).where(OrgMemberRow.org_id == org_id, OrgMemberRow.user_id == user_id))
        return result.scalar_one_or_none()

    async def require_member(self, org_id: str, *, user_id: str | None | _AutoSentinel = AUTO) -> dict[str, Any]:
        """Return {org, role} or raise OrgAccessError. Read access for any role."""
        resolved = resolve_user_id(user_id, method_name="OrgRepository.require_member")
        async with self._sf() as session:
            member = await self._membership(session, org_id, resolved) if resolved else None
            if member is None:
                raise OrgAccessError(org_id)
            org = await session.get(OrgRow, org_id)
            if org is None:
                raise OrgAccessError(org_id)
            return {"org": _iso_row(org), "role": member.role}

    async def require_role(
        self,
        org_id: str,
        roles: tuple[str, ...],
        *,
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> dict[str, Any]:
        access = await self.require_member(org_id, user_id=user_id)
        if access["role"] not in roles:
            raise OrgRoleError(f"{access['role']} not in {roles}")
        return access

    async def create_org(
        self,
        *,
        name: str,
        slug: str,
        plan: str = "enterprise",
        run_pool_size: int = 1000,
        owner_user_id: str | None | _AutoSentinel = AUTO,
    ) -> dict[str, Any]:
        """Create an org; the creator becomes its first admin member."""
        resolved = resolve_user_id(owner_user_id, method_name="OrgRepository.create_org")
        now = datetime.now(UTC)
        org = OrgRow(
            id=_new_id(),
            name=name,
            slug=slug,
            plan=plan,
            run_pool_size=run_pool_size,
            runs_used=0,
            created_at=now,
            updated_at=now,
        )
        member = OrgMemberRow(
            id=_new_id(),
            org_id=org.id,
            user_id=resolved,
            role="admin",
            created_at=now,
        )
        async with self._sf() as session:
            session.add(org)
            session.add(member)
            await session.commit()
            await session.refresh(org)
            return _iso_row(org)

    async def list_my_orgs(self, *, user_id: str | None | _AutoSentinel = AUTO) -> list[dict[str, Any]]:
        resolved = resolve_user_id(user_id, method_name="OrgRepository.list_my_orgs")
        async with self._sf() as session:
            result = await session.execute(select(OrgRow).join(OrgMemberRow, OrgMemberRow.org_id == OrgRow.id).where(OrgMemberRow.user_id == resolved).order_by(OrgRow.created_at))
            rows = result.scalars().all()
            return [_iso_row(r) for r in rows]

    async def list_members(self, org_id: str, *, user_id: str | None | _AutoSentinel = AUTO) -> list[dict[str, Any]]:
        await self.require_member(org_id, user_id=user_id)
        async with self._sf() as session:
            result = await session.execute(select(OrgMemberRow).where(OrgMemberRow.org_id == org_id).order_by(OrgMemberRow.created_at))
            return [_iso_row(r) for r in result.scalars().all()]

    async def add_member(
        self,
        org_id: str,
        *,
        new_user_id: str,
        role: str = "analyst",
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> dict[str, Any]:
        await self.require_role(org_id, ("admin",), user_id=user_id)
        member = OrgMemberRow(id=_new_id(), org_id=org_id, user_id=new_user_id, role=role, created_at=datetime.now(UTC))
        async with self._sf() as session:
            session.add(member)
            await session.commit()
            await session.refresh(member)
            return _iso_row(member)

    async def usage(self, org_id: str, *, user_id: str | None | _AutoSentinel = AUTO) -> dict[str, Any]:
        access = await self.require_member(org_id, user_id=user_id)
        org = access["org"]
        return {
            "run_pool_size": org["run_pool_size"],
            "runs_used": org["runs_used"],
            "runs_remaining": max(0, org["run_pool_size"] - org["runs_used"]),
        }

    async def consume_run(self, org_id: str, *, user_id: str | None | _AutoSentinel = AUTO) -> int:
        """Atomically debit one deep-dive run. Returns remaining, or raises
        UsagePoolExhaustedError when the committed pool is spent."""
        await self.require_role(org_id, ("admin", "analyst"), user_id=user_id)
        async with self._sf() as session:
            result = await session.execute(update(OrgRow).where(OrgRow.id == org_id, OrgRow.runs_used < OrgRow.run_pool_size).values(runs_used=OrgRow.runs_used + 1).returning(OrgRow.run_pool_size, OrgRow.runs_used))
            row = result.one_or_none()
            await session.commit()
            if row is None:
                raise UsagePoolExhaustedError(org_id)
            return int(row[0] - row[1])


class WatchlistRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        org_repo: OrgRepository,
    ) -> None:
        self._sf = session_factory
        self._orgs = org_repo

    async def create(
        self,
        org_id: str,
        *,
        name: str,
        topic: str,
        keywords: list[str] | None = None,
        sources: list[str] | None = None,
        cadence_minutes: int = 1440,
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> dict[str, Any]:
        await self._orgs.require_role(org_id, ("admin", "analyst"), user_id=user_id)
        resolved = resolve_user_id(user_id, method_name="WatchlistRepository.create")
        now = datetime.now(UTC)
        row = WatchlistRow(
            id=_new_id(),
            org_id=org_id,
            user_id=resolved,
            name=name,
            topic=topic,
            keywords=keywords or [],
            sources=sources or [],
            cadence_minutes=cadence_minutes,
            status="active",
            created_at=now,
            updated_at=now,
        )
        async with self._sf() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return _iso_row(row)

    async def list(self, org_id: str, *, user_id: str | None | _AutoSentinel = AUTO) -> list[dict[str, Any]]:
        await self._orgs.require_member(org_id, user_id=user_id)
        async with self._sf() as session:
            result = await session.execute(select(WatchlistRow).where(WatchlistRow.org_id == org_id).order_by(WatchlistRow.created_at))
            return [_iso_row(r) for r in result.scalars().all()]

    async def get(self, org_id: str, watchlist_id: str, *, user_id: str | None | _AutoSentinel = AUTO) -> dict[str, Any] | None:
        await self._orgs.require_member(org_id, user_id=user_id)
        async with self._sf() as session:
            row = await session.get(WatchlistRow, watchlist_id)
            if row is None or row.org_id != org_id:
                return None
            return _iso_row(row)

    async def patch(
        self,
        org_id: str,
        watchlist_id: str,
        *,
        changes: dict[str, Any],
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> dict[str, Any] | None:
        await self._orgs.require_role(org_id, ("admin", "analyst"), user_id=user_id)
        allowed = {"name", "topic", "keywords", "sources", "cadence_minutes", "status"}
        values = {k: v for k, v in changes.items() if k in allowed and v is not None}
        if not values:
            existing = await self.get(org_id, watchlist_id, user_id=user_id)
            return existing
        async with self._sf() as session:
            row = await session.get(WatchlistRow, watchlist_id)
            if row is None or row.org_id != org_id:
                return None
            for k, v in values.items():
                setattr(row, k, v)
            row.updated_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(row)
            return _iso_row(row)

    async def delete(self, org_id: str, watchlist_id: str, *, user_id: str | None | _AutoSentinel = AUTO) -> bool:
        await self._orgs.require_role(org_id, ("admin", "analyst"), user_id=user_id)
        async with self._sf() as session:
            row = await session.get(WatchlistRow, watchlist_id)
            if row is None or row.org_id != org_id:
                return False
            await session.delete(row)
            await session.commit()
            return True

    async def list_due(self, *, now: datetime | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Active watchlists whose cadence has elapsed (never swept = due).

        System-call context: the sweep service is not an HTTP caller, so no
        membership check happens here — the service only reads public
        scheduling fields.
        """
        now = now or datetime.now(UTC)
        async with self._sf() as session:
            stmt = select(WatchlistRow).where(WatchlistRow.status == "active").limit(max(1, limit))
            rows = (await session.execute(stmt)).scalars().all()

            def _aware(dt: datetime) -> datetime:
                # SQLite returns naive datetimes; they were written as UTC.
                return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt

            due = [r for r in rows if r.last_swept_at is None or (now - _aware(r.last_swept_at)).total_seconds() >= r.cadence_minutes * 60]
            return [_iso_row(r) for r in due]

    async def mark_swept(self, watchlist_id: str, *, now: datetime | None = None) -> None:
        async with self._sf() as session:
            row = await session.get(WatchlistRow, watchlist_id)
            if row is None:
                return
            row.last_swept_at = now or datetime.now(UTC)
            await session.commit()


class SignalRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        org_repo: OrgRepository,
    ) -> None:
        self._sf = session_factory
        self._orgs = org_repo

    async def record(
        self,
        org_id: str,
        *,
        watchlist_id: str,
        title: str,
        url: str = "",
        content_hash: str = "",
        relevance: float | None = None,
        summary: str = "",
    ) -> dict[str, Any]:
        """Record a detected signal. Called by the sweep/signal engine (which
        runs with an explicit system user context), not by end users."""
        row = SignalRow(
            id=_new_id(),
            org_id=org_id,
            watchlist_id=watchlist_id,
            title=title,
            url=url,
            content_hash=content_hash,
            relevance=relevance,
            summary=summary,
            status="new",
            created_at=datetime.now(UTC),
        )
        async with self._sf() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return _iso_row(row)

    async def list(
        self,
        org_id: str,
        *,
        watchlist_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> list[dict[str, Any]]:
        await self._orgs.require_member(org_id, user_id=user_id)
        async with self._sf() as session:
            stmt = select(SignalRow).where(SignalRow.org_id == org_id).order_by(SignalRow.created_at.desc())
            if watchlist_id is not None:
                stmt = stmt.where(SignalRow.watchlist_id == watchlist_id)
            if status is not None:
                stmt = stmt.where(SignalRow.status == status)
            stmt = stmt.limit(max(1, min(limit, 500)))
            result = await session.execute(stmt)
            return [_iso_row(r) for r in result.scalars().all()]

    async def set_status(
        self,
        org_id: str,
        signal_id: str,
        *,
        status: str,
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> dict[str, Any] | None:
        await self._orgs.require_role(org_id, ("admin", "analyst"), user_id=user_id)
        async with self._sf() as session:
            row = await session.get(SignalRow, signal_id)
            if row is None or row.org_id != org_id:
                return None
            row.status = status
            await session.commit()
            await session.refresh(row)
            return _iso_row(row)

    async def set_brief(
        self,
        org_id: str,
        signal_id: str,
        *,
        brief: str,
        thread_id: str | None,
    ) -> dict[str, Any] | None:
        """Store the deep-dive brief. System-call context: the background
        deep-dive task is not an HTTP caller, so no membership check here —
        the task was created by an authorized escalate call."""
        async with self._sf() as session:
            row = await session.get(SignalRow, signal_id)
            if row is None or row.org_id != org_id:
                return None
            row.brief = brief[:60000]
            row.brief_thread_id = thread_id
            await session.commit()
            await session.refresh(row)
            return _iso_row(row)


class SweepRepository:
    """Sweep executions: one row per run of the monitoring loop per watchlist."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def start(self, org_id: str, *, watchlist_id: str) -> dict[str, Any]:
        row = SweepRow(
            id=_new_id(),
            org_id=org_id,
            watchlist_id=watchlist_id,
            status="running",
            started_at=datetime.now(UTC),
        )
        async with self._sf() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return _iso_row(row)

    async def finish(
        self,
        sweep_id: str,
        *,
        status: str,
        result_count: int,
        new_signal_count: int,
        result_hashes: list[str],
        error: str = "",
    ) -> dict[str, Any] | None:
        async with self._sf() as session:
            row = await session.get(SweepRow, sweep_id)
            if row is None:
                return None
            row.status = status
            row.result_count = result_count
            row.new_signal_count = new_signal_count
            row.result_hashes = result_hashes
            row.error = error[:2000]
            row.finished_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(row)
            return _iso_row(row)

    async def latest_for(self, org_id: str, watchlist_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        async with self._sf() as session:
            stmt = select(SweepRow).where(SweepRow.org_id == org_id, SweepRow.watchlist_id == watchlist_id).order_by(SweepRow.started_at.desc()).limit(max(1, min(limit, 100)))
            return [_iso_row(r) for r in (await session.execute(stmt)).scalars().all()]

    async def hashes_for(self, watchlist_id: str) -> list[str]:
        """Hash set of the most recent completed sweep, for diffing."""
        async with self._sf() as session:
            stmt = select(SweepRow).where(SweepRow.watchlist_id == watchlist_id, SweepRow.status == "completed").order_by(SweepRow.started_at.desc()).limit(1)
            row = (await session.execute(stmt)).scalars().first()
            return list(row.result_hashes) if row is not None else []


class AuditLogRepository:
    """Append-only. Expose list + append; no update/delete methods by design."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def append(
        self,
        org_id: str,
        *,
        user_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = AuditLogRow(
            id=_new_id(),
            org_id=org_id,
            user_id=user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail or {},
            created_at=datetime.now(UTC),
        )
        async with self._sf() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return _iso_row(row)

    async def list(self, org_id: str, *, limit: int = 100, user_id: str | None | _AutoSentinel = AUTO) -> list[dict[str, Any]]:
        # Membership check happens in the router (needs OrgRepository); this
        # method trusts the caller has verified read access for the org.
        resolve_user_id(user_id, method_name="AuditLogRepository.list")
        async with self._sf() as session:
            stmt = select(AuditLogRow).where(AuditLogRow.org_id == org_id).order_by(AuditLogRow.created_at.desc()).limit(max(1, min(limit, 500)))
            result = await session.execute(stmt)
            return [_iso_row(r) for r in result.scalars().all()]

    async def count(self, org_id: str) -> int:
        async with self._sf() as session:
            result = await session.execute(select(func.count()).select_from(AuditLogRow).where(AuditLogRow.org_id == org_id))
            return int(result.scalar_one())
