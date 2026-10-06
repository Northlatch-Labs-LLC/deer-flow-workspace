"""Configuration for StudioDesk enterprise monitoring (sweeps and signals)."""

from __future__ import annotations

import logging

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class StudioDeskConfig(BaseModel):
    """StudioDesk monitoring engine knobs.

    ``enabled`` gates the background sweep service in the gateway lifespan —
    off by default so a stock deployment picks up the tables (migration) but
    never runs network sweeps. ``sweep_interval_seconds`` is the service poll
    cadence; each watchlist's own ``cadence_minutes`` decides when it is due.
    """

    enabled: bool = Field(
        default=False,
        description="Run the background StudioDesk sweep service (network searches per due watchlist).",
    )
    sweep_interval_seconds: float = Field(
        default=300.0,
        ge=10.0,
        le=86400.0,
        description="Poll cadence of the sweep service in seconds.",
    )
    max_results_per_sweep: int = Field(
        default=8,
        ge=1,
        le=25,
        description="Search results fetched per watchlist sweep.",
    )
    max_watchlists_per_cycle: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Due watchlists swept per service cycle.",
    )
    relevance_filter: bool = Field(
        default=False,
        description=("Score new signals for relevance with the configured LLM during sweeps. Silently skipped (relevance stays unset) when the LLM endpoint is unreachable."),
    )
