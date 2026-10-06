"""StudioDesk monitoring engine: sweep watchlists, diff results, record signals.

The sweep engine is deliberately provider-agnostic: ``search`` is an injected
callable (query -> list of {title, url, snippet}) so tests run hermetically
and the gateway wires the platform's own keyless ``web_search`` tool in
production. The diff is content-hash based: every result's (url, title) is
sha256-hashed; hashes the previous completed sweep did not contain become
signals. An LLM relevance filter is a documented future hook — without an
LLM endpoint the engine degrades to pure diffing, which stays useful.

The service wrapper is the lightweight recurring pattern the codebase uses
for the trash sweep: an asyncio task started in the gateway lifespan when
``studiodesk.enabled`` is true, stopped and drained on shutdown.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from deerflow.persistence.studiodesk import (
    SignalRepository,
    SweepRepository,
    WatchlistRepository,
)

logger = logging.getLogger(__name__)

SearchFn = Callable[[str, int], Awaitable[list[dict[str, Any]]]]


def result_hash(url: str, title: str) -> str:
    return hashlib.sha256(f"{url}\n{title}".encode()).hexdigest()


def build_query(watchlist: dict[str, Any]) -> str:
    parts = [watchlist["topic"]]
    parts.extend(k for k in (watchlist.get("keywords") or []) if k)
    return " ".join(parts)[:400]


class SweepEngine:
    def __init__(
        self,
        *,
        watchlists: WatchlistRepository,
        signals: SignalRepository,
        sweeps: SweepRepository,
        search: SearchFn,
        max_results: int = 8,
        relevance_fn: Callable[[str, str], Awaitable[float | None]] | None = None,
    ) -> None:
        self._watchlists = watchlists
        self._signals = signals
        self._sweeps = sweeps
        self._search = search
        self._max_results = max_results
        # Optional LLM relevance scorer (title, snippet) -> 0..1; silently
        # skipped when the endpoint is unreachable (relevance stays None).
        self._relevance_fn = relevance_fn

    async def sweep_watchlist(self, watchlist: dict[str, Any]) -> dict[str, Any]:
        """One sweep: search, diff against the last completed sweep, record
        new signals, persist the sweep row, bump last_swept_at."""
        watchlist_id = watchlist["id"]
        org_id = watchlist["org_id"]
        sweep = await self._sweeps.start(org_id, watchlist_id=watchlist_id)
        try:
            query = build_query(watchlist)
            results = await self._search(query, self._max_results)
            previous = set(await self._sweeps.hashes_for(watchlist_id))
            current: list[str] = []
            new_count = 0
            for item in results:
                digest = result_hash(str(item.get("url", "")), str(item.get("title", "")))
                current.append(digest)
                if digest in previous:
                    continue
                relevance: float | None = None
                if self._relevance_fn is not None:
                    try:
                        relevance = await self._relevance_fn(str(item.get("title", "")), str(item.get("snippet", "")))
                    except Exception:  # noqa: BLE001 — scoring is best-effort
                        logger.debug("studiodesk relevance scoring failed", exc_info=True)
                await self._signals.record(
                    org_id,
                    watchlist_id=watchlist_id,
                    title=str(item.get("title", "Untitled result"))[:255],
                    url=str(item.get("url", "")),
                    content_hash=digest,
                    relevance=relevance,
                    summary=str(item.get("snippet", ""))[:4000],
                )
                new_count += 1
            finished = await self._sweeps.finish(
                sweep["id"],
                status="completed",
                result_count=len(results),
                new_signal_count=new_count,
                result_hashes=current,
            )
            await self._watchlists.mark_swept(watchlist_id)
            logger.info(
                "studiodesk sweep watchlist=%s results=%d new_signals=%d",
                watchlist_id,
                len(results),
                new_count,
            )
            return finished or {"status": "completed", "new_signal_count": new_count}
        except Exception as exc:  # noqa: BLE001 — a failed sweep must not kill the loop
            logger.exception("studiodesk sweep failed watchlist=%s", watchlist_id)
            await self._sweeps.finish(
                sweep["id"],
                status="failed",
                result_count=0,
                new_signal_count=0,
                result_hashes=[],
                error=str(exc),
            )
            await self._watchlists.mark_swept(watchlist_id)
            return {"status": "failed", "error": str(exc)}


class StudioDeskSweepService:
    """Background poller: every interval, sweep due watchlists."""

    def __init__(
        self,
        engine: SweepEngine,
        watchlists: WatchlistRepository,
        *,
        poll_interval_seconds: float = 300.0,
        max_per_cycle: int = 10,
    ) -> None:
        self._engine = engine
        self._watchlists = watchlists
        self._interval = poll_interval_seconds
        self._max_per_cycle = max_per_cycle
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def run_once(self) -> int:
        due = await self._watchlists.list_due(limit=self._max_per_cycle)
        for watchlist in due:
            await self._engine.sweep_watchlist(watchlist)
        return len(due)

    async def _run_loop(self) -> None:
        logger.info("studiodesk sweep service started (interval=%ss)", self._interval)
        while not self._stop.is_set():
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001
                logger.exception("studiodesk sweep cycle failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except TimeoutError:
                continue
        logger.info("studiodesk sweep service stopped")

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self, timeout: float = 30.0) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=timeout)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None


async def platform_web_search(query: str, max_results: int) -> list[dict[str, Any]]:
    """Adapter around the platform's keyless web_search tool (DDG/Wikipedia)."""
    import json as _json

    from deerflow.community.ddg_search.tools import web_search_tool

    raw = await asyncio.to_thread(lambda: web_search_tool.invoke({"query": query, "max_results": max_results}))
    try:
        parsed = _json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(parsed, dict):
        parsed = parsed.get("results", [])
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def make_relevance_scorer() -> Callable[[str, str], Awaitable[float | None]]:
    """LLM relevance scorer against the platform's default configured model.

    Returns a callable (title, snippet) -> 0..1 | None. Any failure (no LLM
    configured, endpoint down, unparseable answer) yields None — the sweep
    engine treats scoring as best-effort by contract.
    """

    async def score(title: str, snippet: str) -> float | None:
        from deerflow.config import get_app_config

        config = get_app_config()
        models = getattr(config, "models", None) or []
        if not models:
            return None

        from langchain_openai import ChatOpenAI

        entry = models[0]
        llm = ChatOpenAI(
            model=entry.model,
            api_key=entry.api_key,
            base_url=entry.api_base,
            timeout=30,
            max_retries=0,
            temperature=0,
        )
        prompt = f"Rate 0.0-1.0 how relevant this search result is to a competitive-intelligence watchlist about product/competitive changes. Answer with ONLY the number.\n\nTitle: {title[:300]}\nSnippet: {snippet[:600]}"
        response = await llm.ainvoke(prompt)
        text = str(getattr(response, "content", response)).strip()
        return max(0.0, min(1.0, float(text.split()[0].rstrip("%"))))

    return score
