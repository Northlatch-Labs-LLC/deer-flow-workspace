"""studiodesk enterprise tenancy: orgs, members, watchlists, signals, audit log.

Revision ID: 0029_studiodesk
Revises: 0028_parked_attempts
Create Date: 2026-10-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029_studiodesk"
down_revision: str | Sequence[str] | None = "0028_parked_attempts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("studiodesk_sweeps", ("org_id", "watchlist_id", "status")),
    ("studiodesk_signals", ("org_id", "watchlist_id", "status")),
    ("studiodesk_watchlists", ("org_id", "user_id", "status", "last_swept_at")),
    ("studiodesk_org_members", ("org_id", "user_id")),
    ("studiodesk_audit_log", ("org_id", "user_id", "action")),
    ("studiodesk_orgs", ("slug",)),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())

    if not inspector.has_table("studiodesk_orgs"):
        op.create_table(
            "studiodesk_orgs",
            sa.Column("id", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("slug", sa.String(length=64), nullable=False),
            sa.Column("plan", sa.String(length=16), nullable=False),
            sa.Column("run_pool_size", sa.Integer(), nullable=False),
            sa.Column("runs_used", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("slug", name="uq_studiodesk_orgs_slug"),
        )
        op.create_index("ix_studiodesk_orgs_slug", "studiodesk_orgs", ["slug"])

    if not inspector.has_table("studiodesk_org_members"):
        op.create_table(
            "studiodesk_org_members",
            sa.Column("id", sa.String(length=64), nullable=False),
            sa.Column("org_id", sa.String(length=64), nullable=False),
            sa.Column("user_id", sa.String(length=64), nullable=False),
            sa.Column("role", sa.String(length=16), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("org_id", "user_id", name="uq_studiodesk_org_member"),
        )
        op.create_index("ix_studiodesk_org_members_org_id", "studiodesk_org_members", ["org_id"])
        op.create_index("ix_studiodesk_org_members_user_id", "studiodesk_org_members", ["user_id"])

    if not inspector.has_table("studiodesk_watchlists"):
        op.create_table(
            "studiodesk_watchlists",
            sa.Column("id", sa.String(length=64), nullable=False),
            sa.Column("org_id", sa.String(length=64), nullable=False),
            sa.Column("user_id", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("topic", sa.String(length=255), nullable=False),
            sa.Column("keywords", sa.JSON(), nullable=False),
            sa.Column("sources", sa.JSON(), nullable=False),
            sa.Column("cadence_minutes", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("last_swept_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_studiodesk_watchlists_org_id", "studiodesk_watchlists", ["org_id"])
        op.create_index("ix_studiodesk_watchlists_user_id", "studiodesk_watchlists", ["user_id"])
        op.create_index("ix_studiodesk_watchlists_status", "studiodesk_watchlists", ["status"])
        op.create_index("ix_studiodesk_watchlists_last_swept_at", "studiodesk_watchlists", ["last_swept_at"])

    if not inspector.has_table("studiodesk_sweeps"):
        op.create_table(
            "studiodesk_sweeps",
            sa.Column("id", sa.String(length=64), nullable=False),
            sa.Column("org_id", sa.String(length=64), nullable=False),
            sa.Column("watchlist_id", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("result_count", sa.Integer(), nullable=False),
            sa.Column("new_signal_count", sa.Integer(), nullable=False),
            sa.Column("error", sa.Text(), nullable=False),
            sa.Column("result_hashes", sa.JSON(), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_studiodesk_sweeps_org_id", "studiodesk_sweeps", ["org_id"])
        op.create_index("ix_studiodesk_sweeps_watchlist_id", "studiodesk_sweeps", ["watchlist_id"])
        op.create_index("ix_studiodesk_sweeps_status", "studiodesk_sweeps", ["status"])

    if not inspector.has_table("studiodesk_signals"):
        op.create_table(
            "studiodesk_signals",
            sa.Column("id", sa.String(length=64), nullable=False),
            sa.Column("org_id", sa.String(length=64), nullable=False),
            sa.Column("watchlist_id", sa.String(length=64), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("url", sa.Text(), nullable=False),
            sa.Column("content_hash", sa.String(length=64), nullable=False),
            sa.Column("relevance", sa.Float(), nullable=True),
            sa.Column("summary", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("brief", sa.Text(), nullable=True),
            sa.Column("brief_thread_id", sa.String(length=64), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_studiodesk_signals_org_id", "studiodesk_signals", ["org_id"])
        op.create_index("ix_studiodesk_signals_watchlist_id", "studiodesk_signals", ["watchlist_id"])
        op.create_index("ix_studiodesk_signals_status", "studiodesk_signals", ["status"])

    if not inspector.has_table("studiodesk_audit_log"):
        op.create_table(
            "studiodesk_audit_log",
            sa.Column("id", sa.String(length=64), nullable=False),
            sa.Column("org_id", sa.String(length=64), nullable=False),
            sa.Column("user_id", sa.String(length=64), nullable=False),
            sa.Column("action", sa.String(length=64), nullable=False),
            sa.Column("resource_type", sa.String(length=32), nullable=False),
            sa.Column("resource_id", sa.String(length=64), nullable=False),
            sa.Column("detail", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_studiodesk_audit_log_org_id", "studiodesk_audit_log", ["org_id"])
        op.create_index("ix_studiodesk_audit_log_user_id", "studiodesk_audit_log", ["user_id"])
        op.create_index("ix_studiodesk_audit_log_action", "studiodesk_audit_log", ["action"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, indexes in _TABLES:
        if inspector.has_table(table):
            existing = {idx["name"] for idx in inspector.get_indexes(table)}
            for index in indexes:
                name = f"ix_{table}_{index}"
                if name in existing:
                    op.drop_index(name, table_name=table)
            op.drop_table(table)
