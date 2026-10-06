# StudioDesk

StudioDesk is DeerFlow's org-scoped enterprise monitoring layer: organizations run watchlists, a background sweep engine polls those watchlists against a search backend, new results become signals, and analysts escalate signals into deep-dive research briefs executed by the normal DeerFlow run pipeline. A run-pool ledger meters deep-dive usage per organization, and every mutating call writes an append-only audit row.

> **Status:** This subsystem is new and currently exists only as uncommitted working-tree state. It ships behind a config gate that is **off by default** — `studiodesk.enabled: false` in `backend/packages/harness/deerflow/config/studiodesk_config.py`. Migration `0029_studiodesk` creates the tables regardless; the background sweep service does not start until the gate is on.

Related docs: [ARCHITECTURE.md](ARCHITECTURE.md) for the overall stack, [projects.md](projects.md) for the parallel fail-closed ownership pattern, [api-reference.md](api-reference.md) for where these routers sit in the Gateway surface.

## 1. Data model

Six ORM tables live in `backend/packages/harness/deerflow/persistence/studiodesk/model.py`, created by migration `0029_studiodesk` (which revises `0028_parked_attempts`; indexes per table are declared in the migration's `_TABLES` map).

| Table | Purpose | Key columns |
| --- | --- | --- |
| `studiodesk_orgs` | One tenant. | `name` (128), `slug` (64, unique + indexed), `plan` (default `enterprise`), `run_pool_size` (default 1000), `runs_used` (default 0) |
| `studiodesk_org_members` | Membership rows. Unique on (`org_id`, `user_id`). | `role` (default `analyst`) |
| `studiodesk_watchlists` | A monitored topic. | `name`/`topic` (255), `keywords`/`sources` (JSON), `cadence_minutes`, `status` (indexed), `last_swept_at` (nullable, indexed) |
| `studiodesk_signals` | One notable search result. | `content_hash` (64, default `""`, dedupe), `relevance` (nullable float), `summary` (Text), `status` (default `new`), `brief` (nullable Text), `brief_thread_id` |
| `studiodesk_sweeps` | One sweep execution. | `status` (default `running`), `result_count`, `new_signal_count`, `error`, `result_hashes` (JSON snapshot) |
| `studiodesk_audit_log` | Append-only audit trail. | `org_id`/`user_id`/`action` (all indexed), `resource_type` (32), `resource_id`, `detail` (JSON) |

Creator-owned rows carry both `org_id` and the creating `user_id` for provenance. The audit table is append-only by design — the model docstring reads "No updates, no deletes, ever". The `detail` column snapshots the request payload, with secrets redacted at the router layer.

**Rule**: every org-scoped query resolves the caller and checks membership before reading or writing; an org the caller does not belong to is indistinguishable from a missing org.

## 2. Roles and authorization

Three member roles, enforced inside the repositories (not the router): `admin`, `analyst`, `viewer`.

| Action | Minimum role |
| --- | --- |
| Read orgs, members, watchlists, signals, sweeps, usage, audit | member (any role) |
| Create/patch/delete watchlists, run a sweep | `admin` or `analyst` |
| Patch/dismiss signals | `admin` or `analyst` |
| Add members | `admin` |
| Consume a deep-dive run (`consume_run`) | `admin` or `analyst` |

`backend/packages/harness/deerflow/persistence/studiodesk/sql.py` defines `OrgAccessError` (lookup failure → HTTP 404 "Organization not found") and `OrgRoleError` (insufficient role → HTTP 403 "Role not permitted: …"). The router maps these in `_map_access_error`; any other exception becomes a 500.

On top of the role checks, each endpoint carries the Gateway permission decorator (`app/gateway/authz.py`): `studiodesk:read|write` for org/member/audit routes, `watchlists:read|write|delete` for watchlists, `signals:read|write` for signals. These permissions are part of the PAT scope universe (`backend/app/gateway/auth/pat.py`), so an automation token can hold StudioDesk access explicitly.

## 3. Usage pool and monetization gate

Each org has a committed run pool (`run_pool_size`, default 1000). `OrgRepository.consume_run` performs an atomic increment of `runs_used` and raises `UsagePoolExhaustedError` when the pool is spent — its docstring calls this "the monetization moment".

**Rule**: escalation debits the pool BEFORE any work is scheduled. A depleted pool answers `402` with detail "Usage pool exhausted — overage is priced at contract renewal"; the deep dive is never launched. The debit is not refundable on failure — a failed deep-dive run still consumes its run.

`GET /api/studiodesk/orgs/{org_id}/usage` exposes `run_pool_size`, `runs_used`, `runs_remaining`. The operator console renders the same three numbers.

## 4. Sweep engine

`backend/app/studiodesk/sweeper.py` owns detection:

- `build_query()` concatenates the watchlist topic with its keywords, truncated to 400 characters.
- Search is injected as `SearchFn(query, max_results) -> [{title, url, snippet}]`. The production adapter `platform_web_search` wraps `deerflow.community.ddg_search.tools.web_search_tool` through `asyncio.to_thread` and returns `[]` on any parse failure.
- `result_hash(url, title)` is the SHA-256 of `f"{url}\n{title}"`. A sweep diffs the current hashes against the previous *completed* sweep's `result_hashes`; unseen hashes become new signals. Signal titles are truncated to 255 chars, summaries (the snippet) to 4000.
- Failed sweeps record `status="failed"` plus the error string on the sweep row, still update `last_swept_at`, and never raise out of the loop.

`StudioDeskSweepService` is an asyncio service started in the Gateway lifespan only when `studiodesk.enabled` is true **and** the SQL-backed watchlist repo exists. It polls `list_due(limit)` (cadence-aware, `max_per_cycle` default 10) every `sweep_interval_seconds` (default 300) and drains cleanly on shutdown. If the service fails to start while enabled, the lifespan logs the exception and re-raises — the Gateway does not boot half-configured.

### LLM relevance filter

Optional. When `studiodesk.relevance_filter: true`, `make_relevance_scorer()` builds a zero-temperature `ChatOpenAI` from `config.models[0]` and asks it to rate each result 0.0–1.0 against the watchlist topic ("Answer with ONLY the number"); the first token is parsed and clamped to [0, 1]. Any exception yields `None`, and the signal is stored with a null `relevance`. When the flag is off or no model is configured, scoring is skipped entirely — the config field description says results are "silently skipped" into the unranked path, i.e. nothing about scoring failure blocks signal creation.

## 5. Signals and deep-dive briefs

A signal starts in status `new`; clients move it to `dismissed` (or back) via `PATCH /api/studiodesk/signals/{signal_id}`. Escalation is a three-step contract implemented in `POST /orgs/{org_id}/signals/{signal_id}/escalate`:

1. `consume_run` — 402 when the pool is exhausted (see §3).
2. `signals.set_status(signal_id, "escalated")` — 404 "Signal not found" if the row is gone.
3. `schedule_deep_dive(...)` — fire-and-forget.

**Rule**: the run is debited before status changes, and status changes before launch. A failed or timed-out deep dive leaves the signal escalated; the failure text is what gets stored as the brief.

The deep-dive worker (`backend/app/studiodesk/deepdive.py`):

- Mints a fresh thread UUID and calls `launch_scheduled_thread_run` — the same non-HTTP entry point scheduled tasks use, with an internal principal and metadata `{studiodesk: true, org_id, signal_id, kind: "deep_dive"}`. The prompt asks for What happened / Why it matters / Confidence / numbered Sources, and says "Be factual; mark anything unverified".
- Polls the run every 5 s to a terminal status, with a 900 s overall timeout.
- Reads the brief from the thread's checkpoint state and stores it with `signals.set_brief(org_id, signal_id, brief, thread_id)`. An unreadable checkpoint stores `_Deep-dive run {status}, but the brief could not be read: {exc}_`; a launch failure stores `_Deep dive failed to launch: {exc}_`.
- Tasks are tracked in `app.state.studiodesk_deep_dive_tasks` (a set with a done-callback discard) so they are addressable and garbage-collected, not orphaned.

`GET /api/studiodesk/orgs/{org_id}/digest` groups the org's signals (fetched with `limit=500`, filtered client-side by ISO-string `created_at` comparison against a `hours` window, default 24, range 1–168) by watchlist, newest first; watchlists deleted since the signal was created render as "(deleted watchlist)".

## 6. Audit log

Every mutating handler appends an audit row through the router's `_audit` helper: `org.create`, `org.add_member` (role only — not usernames of other members), `org.consume_run` (includes `runs_remaining`), `watchlist.create`, `watchlist.sweep` (includes new-signal count), `signal.escalate` (includes `runs_remaining` and `deep_dive: "launched"`).

**Rule**: audit failures are logged and swallowed (`# noqa: BLE001`); the audit write can never break the main path or roll back a successful mutation. Reads go through `GET /orgs/{org_id}/audit` (member-only, default limit 100, max 500).

## 7. HTTP surface

`backend/app/gateway/routers/studiodesk.py` mounts `APIRouter(prefix="/api/studiodesk", tags=["studiodesk"])`.

| Method & path | Permission | Notes |
| --- | --- | --- |
| `GET /orgs` | `studiodesk:read` | Orgs the caller belongs to |
| `POST /orgs` | `studiodesk:write` | 201; name 1–128, slug `^[a-z0-9][a-z0-9-]*$` ≤64, plan `free\|pro\|enterprise`, run_pool_size ≥0 |
| `GET /orgs/{org_id}/members` | `studiodesk:read` | |
| `POST /orgs/{org_id}/members` | `studiodesk:write` | Admin-only inside repo |
| `GET /orgs/{org_id}/usage` | `studiodesk:read` | Pool state |
| `POST /orgs/{org_id}/runs/consume` | `signals:write` | 402 on exhausted pool |
| `GET/POST /orgs/{org_id}/watchlists` | `watchlists:read` / `watchlists:write` | name 1–128, topic 1–255, keywords/sources ≤32 each, cadence_minutes default 1440 (15–10080) |
| `PATCH/DELETE /orgs/{org_id}/watchlists/{id}` | `watchlists:write` / `watchlists:delete` | Delete is 204 |
| `POST /watchlists/{id}/sweep` | `watchlists:write` | Admin/analyst; 503 "StudioDesk sweep engine not running (disabled in config)" when the engine is absent |
| `GET /watchlists/{id}/sweeps` | `watchlists:read` | Default limit 20 (1–100) |
| `GET /orgs/{org_id}/signals` | `signals:read` | Filters `watchlist_id`, `status`; limit default 100 (1–500) |
| `PATCH /signals/{id}` | `signals:write` | Status transition |
| `POST /orgs/{org_id}/signals/{id}/escalate` | `signals:write` | The §5 contract |
| `GET /orgs/{org_id}/digest` | `signals:read` | Windowed grouping |
| `GET /orgs/{org_id}/audit` | `studiodesk:read` | Append-only trail |

Two 503s are load-bearing: `_repos` answers 503 "StudioDesk persistence unavailable (memory backend)" when the SQL repos are missing, and the sweep route answers 503 when the engine was never started. StudioDesk is SQL-only by contract.

## 8. Operator console

`backend/app/gateway/routers/console_ui.py` serves a single-file dark-themed HTML page at `GET /console` (`include_in_schema=False`, tag `studiodesk-console`). The page is deliberately dependency-free — no CDN assets — so it works air-gapped, and it is itself public: every data call it makes goes through the normal authenticated API using the operator's session cookie (via `/api/v1/auth/*` login) plus the CSRF double-submit header. Authorization is the Gateway's own: `@require_permission` on each route plus the repository role checks of §2. The panel shows the usage pool, watchlists with sweep cadence, signals with relevance and briefs (a modal renders the markdown brief), and the audit trail.

**Rule**: the console page carries no authority of its own. A logged-out visitor gets the shell; every table stays empty until a session cookie with the right org role backs the calls.

## 9. Configuration

All knobs live under `studiodesk:` in `config.yaml` (`backend/packages/harness/deerflow/config/studiodesk_config.py`), with Pydantic `ge`/`le` bounds enforced at load:

| Field | Default | Bounds | Effect |
| --- | --- | --- | --- |
| `enabled` | `false` | — | Gates the background sweep service; tables exist regardless |
| `sweep_interval_seconds` | `300.0` | 10–86400 | Service poll interval |
| `max_results_per_sweep` | `8` | 1–25 | `max_results` handed to the search adapter |
| `max_watchlists_per_cycle` | `10` | 1–100 | Sweeps per service cycle |
| `relevance_filter` | `false` | — | Enables the LLM relevance scorer |

## Where to Go Next

- Gateway composition and lifespan wiring → [ARCHITECTURE.md](ARCHITECTURE.md)
- The parallel user-owned fail-closed subsystem → [projects.md](projects.md)
- Full router map including `/api/studiodesk` and `/console` → [api-reference.md](api-reference.md)
- Source of truth: `backend/app/studiodesk/`, `backend/app/gateway/routers/studiodesk.py`, `backend/app/gateway/routers/console_ui.py`, `backend/packages/harness/deerflow/persistence/studiodesk/`
