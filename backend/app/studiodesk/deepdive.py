"""StudioDesk deep-dive: escalate a signal into an agent research brief.

Follows the scheduler's own programmatic-run pattern: mint a fresh thread id,
launch through ``launch_scheduled_thread_run`` (the same non-HTTP entry point
scheduled tasks use, with the internal principal and the acting user as
owner), then poll the run record to a terminal state and read the final
messages from the thread checkpoint via the platform state accessor.

The brief is plain markdown stored on the signal row. A failed run keeps the
signal escalated (the run was debited — the usage gate already charged it)
and stores the failure text as the brief, so the console shows what happened
instead of silently swallowing it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

logger = logging.getLogger(__name__)

_TERMINAL_STATUSES = {"success", "failed", "error", "cancelled", "canceled", "timeout"}
_POLL_SECONDS = 5.0
_DEFAULT_TIMEOUT_S = 900.0


def build_brief_prompt(signal: dict[str, Any], watchlist: dict[str, Any]) -> str:
    return (
        "You are a competitive-intelligence analyst. A monitoring sweep flagged "
        "the signal below. Research it on the web and write a concise, cited brief.\n\n"
        f"Watchlist topic: {watchlist.get('topic', '')}\n"
        f"Keywords: {', '.join(watchlist.get('keywords') or [])}\n"
        f"Signal title: {signal.get('title', '')}\n"
        f"Signal URL: {signal.get('url', '') or '(no URL — search for the story)'}\n\n"
        "Deliver, in markdown:\n"
        "1. **What happened** — 2-4 sentences.\n"
        "2. **Why it matters** — impact on anyone monitoring this topic.\n"
        "3. **Confidence** — how well the sources corroborate the signal.\n"
        "4. **Sources** — numbered list with URLs.\n"
        "Be factual; mark anything unverified."
    )


async def launch_deep_dive(
    app: Any,
    *,
    org_id: str,
    signal: dict[str, Any],
    watchlist: dict[str, Any],
    owner_user_id: str,
) -> dict[str, Any]:
    from app.gateway.services import launch_scheduled_thread_run

    thread_id = str(uuid.uuid4())
    record = await launch_scheduled_thread_run(
        thread_id=thread_id,
        assistant_id=None,
        prompt=build_brief_prompt(signal, watchlist),
        app=app,
        owner_user_id=owner_user_id,
        metadata={
            "studiodesk": True,
            "org_id": org_id,
            "signal_id": signal["id"],
            "kind": "deep_dive",
        },
    )
    return {"run_id": record["run_id"], "thread_id": thread_id}


def _extract_last_ai_text(messages: Any) -> str:
    """Last non-empty AI message content from a checkpoint snapshot values."""
    texts: list[str] = []
    if not isinstance(messages, list):
        return ""
    for msg in messages:
        cls = type(msg).__name__
        role = getattr(msg, "type", None)
        content = getattr(msg, "content", None)
        if content is None and isinstance(msg, dict):
            role = msg.get("type") or msg.get("role")
            content = msg.get("content")
        if content is None:
            continue
        if isinstance(content, list):
            content = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
        text = str(content).strip()
        if not text:
            continue
        if role in ("ai", "assistant") or cls in ("AIMessage", "AssistantMessage"):
            texts.append(text)
    return texts[-1] if texts else ""


async def await_brief(
    app: Any,
    *,
    run_id: str,
    thread_id: str,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> str:
    """Poll the run to a terminal state, then read the brief from the checkpoint."""
    from deerflow.persistence.run import RunRepository
    from deerflow.utils.thread_id import validate_thread_id

    run_repo: RunRepository = app.state.run_store
    deadline = asyncio.get_event_loop().time() + timeout_s
    final_status = "unknown"
    while asyncio.get_event_loop().time() < deadline:
        record = await run_repo.get(run_id, user_id=None)
        status = str((record or {}).get("status", "")).lower()
        if status in _TERMINAL_STATUSES:
            final_status = status
            break
        await asyncio.sleep(_POLL_SECONDS)

    try:
        from app.gateway.services import abuild_checkpoint_state_accessor

        validate_thread_id(thread_id)
        accessor, config = await abuild_checkpoint_state_accessor(_synthetic_request(app), thread_id=thread_id, assistant_id=None)
        snapshot = await accessor.aget(config)
        values = getattr(snapshot, "values", None) or {}
        brief = _extract_last_ai_text(values.get("messages") or values.get("msgs"))
    except Exception as exc:  # noqa: BLE001 — brief retrieval must never raise into the task
        logger.exception("studiodesk deep-dive state read failed run=%s", run_id)
        return f"_Deep-dive run {final_status}, but the brief could not be read: {exc}_"

    if final_status not in ("success",) and not brief:
        return f"_Deep-dive run ended with status `{final_status}` before producing a brief._"
    return brief or f"_Deep-dive run {final_status} produced no visible answer._"


class _SyntheticRequest:
    """Minimal request stand-in for the state accessor (internal path)."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.headers = {}
        self.cookies = {}


def _synthetic_request(app: Any) -> _SyntheticRequest:
    return _SyntheticRequest(app)


def schedule_deep_dive(
    app: Any,
    *,
    org_id: str,
    signal: dict[str, Any],
    watchlist: dict[str, Any],
    owner_user_id: str,
    signals_repo: Any,
) -> asyncio.Task[None]:
    """Fire-and-forget the brief generation; store it on the signal when done."""

    async def _run() -> None:
        try:
            launched = await launch_deep_dive(app, org_id=org_id, signal=signal, watchlist=watchlist, owner_user_id=owner_user_id)
            brief = await await_brief(app, run_id=launched["run_id"], thread_id=launched["thread_id"])
            await signals_repo.set_brief(
                org_id,
                signal["id"],
                brief=brief,
                thread_id=launched["thread_id"],
            )
            logger.info("studiodesk deep-dive stored signal=%s chars=%d", signal["id"], len(brief))
        except Exception as exc:  # noqa: BLE001
            logger.exception("studiodesk deep-dive failed signal=%s", signal["id"])
            try:
                await signals_repo.set_brief(
                    org_id,
                    signal["id"],
                    brief=f"_Deep dive failed to launch: {exc}_",
                    thread_id=None,
                )
            except Exception:  # noqa: BLE001
                logger.exception("studiodesk deep-dive failure recording failed")

    return asyncio.create_task(_run())
