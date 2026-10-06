"""ORM models for StudioDesk enterprise tenancy.

StudioDesk adds the enterprise layer deer-flow 2.0 deliberately lacks: orgs,
org-scoped membership with roles, watchlists (the monitoring unit of work),
signals (diff-detected changes from sweeps), an append-only audit log, and a
per-org deep-dive usage pool (the monetization gate between signal detection
and escalation).

Ownership discipline follows the codebase pattern: ``user_id`` columns stay
on creator-owned rows, while org-scoped rows carry ``org_id`` plus the
creator's ``user_id`` for provenance. Every repository query resolves the
caller via ``resolve_user_id(..., AUTO)`` and verifies org membership before
touching org-scoped data — a foreign org's rows are indistinguishable from
missing ones (fail-closed, same contract as projects).

``AuditLogRow`` is append-only by design: no ``updated_at``, no update or
delete repository methods. ``detail`` snapshots the request payload with
secrets already redacted at the router layer.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Float, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from deerflow.persistence.base import Base


class OrgRow(Base):
    __tablename__ = "studiodesk_orgs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    plan: Mapped[str] = mapped_column(String(16), default="enterprise")
    # Usage pool: committed deep-dive runs for the contract period. The
    # escalation gate debits runs_used; overage is priced at renewal.
    run_pool_size: Mapped[int] = mapped_column(Integer, default=1000)
    runs_used: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class OrgMemberRow(Base):
    __tablename__ = "studiodesk_org_members"
    __table_args__ = (UniqueConstraint("org_id", "user_id", name="uq_studiodesk_org_member"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    # admin manages members and billing; analyst edits watchlists; viewer reads.
    role: Mapped[str] = mapped_column(String(16), default="analyst")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class WatchlistRow(Base):
    __tablename__ = "studiodesk_watchlists"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(128))
    topic: Mapped[str] = mapped_column(String(255))
    keywords: Mapped[list] = mapped_column(JSON, default=list)
    sources: Mapped[list] = mapped_column(JSON, default=list)
    cadence_minutes: Mapped[int] = mapped_column(Integer, default=1440)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    last_swept_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class SignalRow(Base):
    __tablename__ = "studiodesk_signals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    watchlist_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(255))
    url: Mapped[str] = mapped_column(Text, default="")
    # Content hash of the swept result the signal was diffed against; the
    # signal engine uses it to dedupe unchanged sources across sweeps.
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    relevance: Mapped[float | None] = mapped_column(Float, nullable=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    # new -> escalated (deep dive consumed a run) | dismissed | expired
    status: Mapped[str] = mapped_column(String(16), default="new", index=True)
    # Markdown research brief written by the deep-dive agent run (escalation).
    brief: Mapped[str | None] = mapped_column(Text, nullable=True)
    brief_thread_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class SweepRow(Base):
    """One sweep execution of a watchlist: the unit of monitoring work.

    ``result_hashes`` snapshots the sha256 set the sweep saw, so the next
    sweep can diff against it (new or changed URL+title -> new signal).
    """

    __tablename__ = "studiodesk_sweeps"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    watchlist_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default="running", index=True)
    result_count: Mapped[int] = mapped_column(Integer, default=0)
    new_signal_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    result_hashes: Mapped[list] = mapped_column(JSON, default=list)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLogRow(Base):
    """Append-only enterprise audit trail. No updates, no deletes, ever."""

    __tablename__ = "studiodesk_audit_log"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    resource_type: Mapped[str] = mapped_column(String(32))
    resource_id: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
