# API Reference

This is a router-level map of the Gateway's REST surface. Every client-facing router lives in `backend/app/gateway/routers/` (38 modules); each is a FastAPI `APIRouter` mounted by the app factory in `backend/app/gateway/app.py`. All paths below are relative to the router prefix. This page is a surface map, not endpoint-by-endpoint request/response documentation — for shapes and validation bounds, read the router source; the OpenAPI schema at `/docs` reflects the same routers at runtime.

Related docs: [ARCHITECTURE.md](ARCHITECTURE.md) for how routers compose with services and persistence, [projects.md](projects.md) for the projects/trash routers in depth, [studiodesk.md](studiodesk.md) for the enterprise routers.

## 1. Authentication model

Two credential kinds reach the routers, both resolved by `AuthMiddleware` before any handler runs:

- **Session cookie** — issued by `/api/v1/auth/*` (`backend/app/gateway/auth/session_cookie.py`). Browser clients also carry the CSRF double-submit header on mutations.
- **Personal access token** — `Authorization: Bearer dfp_…` (`backend/app/gateway/auth/pat.py`). Tokens are `dfp_` + base62 CSPRNG bytes, shown once at creation.

Fine-grained checks stack two ways:

1. **Permission decorator** — `@require_permission(resource, action)` from `backend/app/gateway/authz.py`, placed under the route decorator. Known resources include `threads`, `runs`, `projects`, `memory`, `agents`, `studiodesk`, `watchlists`, `signals`. Options: `owner_check=True` (the path's owner must match the caller) and `require_existing=True`.
2. **Admin gate** — `await require_admin_user(request, detail=…)` inside the handler (`backend/app/gateway/deps.py`), which checks `user.system_role == "admin"`.

**Rule**: a PAT never carries admin capability — `is_admin_user` returns `False` for PAT credentials regardless of the owning user's role, because no scope in the PAT universe grants it. An admin's automation token cannot unlock admin-only routes.

**PAT scoping**: v1 scopes are exactly the route-permission strings for threads, runs, projects, and StudioDesk (`threads:read/write/delete`, `runs:create/read/cancel`, `projects:read/write/delete`, `studiodesk:read/write`, `watchlists:read/write/delete`, `signals:read/write`). On top of scope intersection, `_PAT_ROUTE_RULES` is a default-deny path/method allowlist — routes not listed answer 403 for PAT callers even with a matching scope, which is what keeps memory, agents, credential, and channel configuration out of automation reach.

**Admin-gated routers** (via `require_admin_user` call sites): `managed_models` (every route), `skills` (install, upload-install, reload, all custom-skill content/export/edit/delete/history/rollback, and update for non-custom skills), `subagents` (managed create/update/delete — listing is open but shows `system_prompt` only to admins), `mcp` (config write paths, cache reset), `capabilities` (install), `integrations`, `channel_connections` (connect and runtime-config), `channels` (restart).

**Special cases**: `POST /api/webhooks/github` is the one unauthenticated mount — it verifies a GitHub HMAC signature fail-closed instead of a session. `GET /console` (StudioDesk's operator page) is a public HTML shell; every data call it makes is an authenticated API call. `GET /api/features` is authenticated but read-only.

## 2. Threads & Runs

| Router | Prefix | Surface |
| --- | --- | --- |
| `threads.py` | `/api/threads` | `POST ""` create, `POST /search`, `GET/PATCH/DELETE /{thread_id}`, branch create, move, `GET/POST /{thread_id}/state`, `POST /{thread_id}/history`, `POST /{thread_id}/compact`, goal `GET/PUT/DELETE /{thread_id}/goal` |
| `thread_runs.py` | `/api/threads` | Run lifecycle under a thread: `POST /{thread_id}/runs`, `/runs/stream`, `/runs/wait`, regenerate-prepare endpoints, `GET /{thread_id}/runs[/page]`, `GET /{thread_id}/runs/{run_id}`, cancel, `join`, per-run `stream`/`messages`/`events`/`artifacts/archive`/`workspace-changes`, `GET /{thread_id}/messages[/page]`, `GET /{thread_id}/token-usage` |
| `runs.py` | `/api/runs` | Stateless variants: `POST /stream`, `POST /wait` (auto-create a temporary thread), `GET /{run_id}/messages`, `GET /{run_id}/feedback` |
| `feedback.py` | `/api/threads` | Thumbs-up/down on runs: `PUT/DELETE/GET /{thread_id}/runs/{run_id}/feedback`, `GET …/stats` |
| `browser.py` | `/api` | `WS /threads/{thread_id}/browser/stream` — live browser-session streaming for a thread |
| `artifacts.py` | `/api` | `GET/PUT /threads/{thread_id}/artifacts/{path:path}` — run workspace file read/write |
| `uploads.py` | `/api/threads/{thread_id}/uploads` | `POST ""` upload, `GET /limits`, `GET /list`, `DELETE /{filename}` |
| `scheduled_tasks.py` | `/api` | Cron-scheduled background runs: CRUD under `/scheduled-tasks`, plus `preview-cron`, `pause`, `resume`, `trigger`, `/{task_id}/runs`, and per-thread `GET /threads/{thread_id}/scheduled-tasks`. Scheduled runs are non-interactive by contract (`disable_clarification` honored only for internal callers) |
| `subagent_batches.py` | `/api/threads/{thread_id}/subagent-batches` | Owner-scoped batch progress and control: list, `GET /{batch_id}` and `/items` and `/results.jsonl`, `pause`/`resume`/`cancel`, per-item `retry` |
| `mcp_tasks.py` | `/api/threads/{thread_id}/mcp-tasks` | Thread-scoped reads over durable MCP background tasks: list, `GET /{task_id}`, `POST /{task_id}/cancel` |
| `console.py` | `/api/console` | Dashboard aggregates for the current user: `GET /stats`, `GET /runs`, `GET /usage`; all `runs:read`. Answers 503 on the memory backend — SQL persistence required |
| `input_polish.py` | `/api` | `POST /input-polish` — prompt-polish assist |
| `suggestions.py` | `/api` | `GET /suggestions/config`, `GET /threads/{thread_id}/suggestions` — follow-up suggestion plumbing |

## 3. Projects

| Router | Prefix | Surface |
| --- | --- | --- |
| `projects.py` | `/api/projects` | Project CRUD, `archive`/`restore`, `GET /config` (declared before `/{project_id}`), member-thread listing. Detail: [projects.md](projects.md) §2 |
| `project_documents.py` | `/api/projects/{project_id}/documents` | Shelf list/upload/`from-thread` promotion/`attach-to-thread`/`content`/delete-to-trash. Detail: [projects.md](projects.md) §4 |
| `project_thread_files.py` | `/api/projects/{project_id}/thread-files` | Read-only aggregation of member threads' uploads and outputs. Detail: [projects.md](projects.md) §6 |
| `trash.py` | `/api/trash` | Trashed-document listing (lazy retention sweep), `restore`, per-document `purge`, `POST /purge` empty-all. Detail: [projects.md](projects.md) §5 |

## 4. Knowledge, Memory, Skills

| Router | Prefix | Surface |
| --- | --- | --- |
| `knowledge.py` | `/api/knowledge` | Authenticated read-only RAGFlow catalog: `GET /retrieval-catalog/datasets`, `GET /retrieval-catalog/datasets/{dataset_id}/documents` |
| `memory.py` | `/api` | Global memory: `GET/POST/DELETE /memory`, `POST /memory/reload`, facts CRUD under `/memory/facts`, `GET /memory/export`, `POST /memory/import`, `GET /memory/config`, `GET /memory/status`. PAT callers are denied by the route rule regardless of scopes |
| `skills.py` | `/api` | `GET /skills` (visible skills), `GET /skills/{skill_name}`, `PUT /skills/{skill_name}`, install endpoints `POST /skills/install` and `POST /skills/install/upload` (admin), `POST /skills/reload` (admin), custom-skill CRUD + `export`/`export-manifest`/`history`/`rollback` under `/skills/custom/...` (content mutations admin) |
| `agents.py` | `/api` | Custom-agent CRUD (`GET/POST /agents`, `GET/PUT/DELETE /agents/{name}`), `GET /agents/check` name validation, `GET/POST /user-profile` (USER.md) |

## 5. MCP

| Router | Prefix | Surface |
| --- | --- | --- |
| `mcp.py` | `/api` | Deployment MCP configuration: `GET/PUT /mcp/config`, `POST /mcp/cache/reset`, `POST /mcp/config/servers`, `PUT /mcp/config/server`, `DELETE /mcp/config/servers/{server_name:path}`, server enable/disable. Config writes are admin-gated |
| `personal_mcp.py` | `/api/mcp/personal/config` | Owner-only personal MCP configuration (docstring: "Deployment MCP routes remain admin-only") |

## 6. Models & Capabilities

| Router | Prefix | Surface |
| --- | --- | --- |
| `models.py` | `/api` | Caller-visible model listings: `GET /models`, `GET /models/{model_name}` |
| `managed_models.py` | `/api/managed-models` | Admin-only shared model management. Credentials never leave the server. `GET ""` merges `config.yaml` models with managed-store entries (conflict flags), `PUT ""` upserts (409 on config-reserved names / revision conflict), streaming connectivity `POST /test`. Storage errors log the exception type only — messages can contain credentials. 503 when managed storage is unavailable |
| `capabilities.py` | `/api/capabilities` | Feature-capability catalog `GET ""` and installation records `GET /installations`, `POST /installations` (install is admin-gated) |
| `features.py` | `/api` | `GET /features` — read-only feature-flag report the frontend bootstraps against |

## 7. Auth & Preferences

| Router | Prefix | Surface |
| --- | --- | --- |
| `auth.py` | `/api/v1/auth` | Local login/register, logout, change-password, `GET /me`, OAuth `GET /providers` + `{provider}` + `callback/{provider}`, OIDC setup-status/initialize, PAT management `GET/POST /api/v1/auth/pats` and `DELETE /api/v1/auth/pats/{pat_id}` (PAT routes require a session source — a token cannot mint tokens), admin reset via `reset_admin` helpers |
| `user_preferences.py` | `/api/v1/auth/preferences` | `GET ""` and `PATCH ""` for the caller's persisted preferences |

## 8. Admin / Console / Extensions

| Router | Prefix | Surface |
| --- | --- | --- |
| `subagents.py` | `/api/subagents` | Managed subagent registry: `GET ""` list (source order builtin/config/managed; `system_prompt` visible to admins only), `POST ""` create, `PUT/DELETE /{name}` — mutations admin-gated |
| `integrations.py` | `/api/integrations` | Lark integration lifecycle: `GET /lark/status`, admin-gated `install`, and the config/auth start-complete-credentials handshake endpoints |
| `channel_connections.py` | `/api/channels` | IM channel providers, per-provider connections `GET/DELETE`, admin-gated `{provider}/connect` and `runtime-config` (GET/DELETE/POST), WeChat QR-login flow endpoints |
| `channels.py` | `/api/channels` | `GET ""` channel status; admin-gated `POST /{name}/restart` |
| `console_ui.py` | `/console` | Dependency-free single-file operator page for StudioDesk; public shell, authenticated data. Detail: [studiodesk.md](studiodesk.md) §8 |
| `studiodesk.py` | `/api/studiodesk` | Orgs, members, usage/runs, watchlists, sweeps, signals, digest, audit. Full table: [studiodesk.md](studiodesk.md) §7 |
| `github_webhooks.py` | `/api/webhooks` | `POST /github` — inbound GitHub App/repository deliveries, HMAC-verified, no session auth |

## 9. Assistants compatibility

| Router | Prefix | Surface |
| --- | --- | --- |
| `assistants_compat.py` | `/api/assistants` | LangGraph-Platform-compatible assistant reads: `POST /search`, `GET /{assistant_id}`, `GET /{assistant_id}/graph`, `GET /{assistant_id}/schemas` |

## Where to Go Next

- How routers compose with services, persistence, and lifespan wiring → [ARCHITECTURE.md](ARCHITECTURE.md)
- Projects, shelf, and trash routers in depth → [projects.md](projects.md)
- StudioDesk routers, roles, and the usage gate → [studiodesk.md](studiodesk.md)
- Source of truth: `backend/app/gateway/routers/`, `backend/app/gateway/authz.py`, `backend/app/gateway/deps.py`, `backend/app/gateway/auth/`
