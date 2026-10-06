"""Migration tests for the StudioDesk enterprise tables.

``0029_studiodesk`` creates the org / member / watchlist / signal / audit
tables with their indexes. This file owns the chain-head pin, moved on from
``test_migration_0027_0028_notification_outbox``.
"""

from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import create_async_engine

from deerflow.persistence import bootstrap

pytestmark = pytest.mark.asyncio

STUDIODESK = "0029_studiodesk"
PARKED = "0028_parked_attempts"
TABLES = (
    "studiodesk_orgs",
    "studiodesk_org_members",
    "studiodesk_watchlists",
    "studiodesk_signals",
    "studiodesk_audit_log",
)


async def test_0029_is_the_chain_head():
    assert bootstrap._get_head_revision() == STUDIODESK


async def test_studiodesk_revision_chains_after_0028():
    script = ScriptDirectory(str(bootstrap._MIGRATIONS_DIR))
    assert len(script.get_heads()) == 1
    assert script.get_revision(STUDIODESK).down_revision == PARKED
    # alembic_version.version_num is VARCHAR(32); a longer id fails on Postgres.
    assert len(STUDIODESK) <= 32


async def test_studiodesk_upgrade_and_downgrade(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'studiodesk-migration.db'}")
    cfg = bootstrap._get_alembic_config(engine)

    async def table_names() -> set[str]:
        async with engine.connect() as conn:

            def read(sync):
                return set(sa.inspect(sync).get_table_names())

            return await conn.run_sync(read)

    try:
        await asyncio.to_thread(bootstrap._upgrade, cfg, PARKED)
        names = await table_names()
        assert all(t not in names for t in TABLES)

        await asyncio.to_thread(bootstrap._upgrade, cfg, "head")
        names = await table_names()
        assert all(t in names for t in TABLES)

        await asyncio.to_thread(command.downgrade, cfg, PARKED)
        names = await table_names()
        assert all(t not in names for t in TABLES)
    finally:
        await engine.dispose()
