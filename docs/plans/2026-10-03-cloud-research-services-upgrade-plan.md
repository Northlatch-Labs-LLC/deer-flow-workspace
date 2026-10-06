# Cloud Research Services Upgrade Plan

> Date: 2026-10-03
> Baseline: `f840e843` (plus uncommitted working tree, including the StudioDesk feature)
> Goal: turn DeerFlow 2.0 from a self-hosted, single-tenant harness into a multi-tenant cloud
> SaaS that sells research services to private-sector clients.

## 0. Scope and Non-Goals

This plan covers refactoring and upgrading the existing codebase. It does not cover:

- Replacing the stack with a different framework. DeerFlow stays LangGraph-based.
- Features that belong to the product roadmap rather than tenancy (new tools, new model providers).
- Migrating away from FastAPI/Next.js/Postgres/Redis — these are the target stack already.

Success means: two unrelated client organizations can use the same deployment without seeing
each other's threads, files, usage, or invoices; a per-tenant billing meter exists; the
deployment scales horizontally behind a load balancer; and the operator can hand a client a
signed URL or token that works only for that client's data.

## 1. Current-State Constraints (code facts)

Every entry below is a verified fact about the code at baseline. The plan targets these exact
seams; the phase ordering follows from them.

| # | Constraint | Evidence |
| - | ---------- | -------- |
| C1 | Identity has no organization dimension; `User.system_role` is only `admin` or `user` | `backend/app/gateway/auth/models.py:23` |
| C2 | All data rows are `user_id`-scoped; foreign rows are indistinguishable from missing | `backend/packages/harness/deerflow/persistence/thread_meta/model.py:19`, repos filtered by `user_id` contextvar |
| C3 | The only tenancy primitives in the tree are the uncommitted StudioDesk tables (orgs, members with analyst/admin/viewer roles, audit log, run pool) | `backend/packages/harness/deerflow/persistence/studiodesk/model.py:31-139` |
| C4 | Live run state is an in-process dict under one asyncio lock; multi-replica requires the optional persistent RunStore + heartbeat path | `backend/packages/harness/deerflow/runtime/runs/manager.py:266-306` |
| C5 | `GATEWAY_WORKERS>1` hard-exits unless `database.backend=postgres` AND `run_events.backend=db`; conflicts with the scheduler unless `scheduler.multi_instance=true` | `backend/app/gateway/deps.py:84-119` |
| C6 | SSE fan-out uses `MemoryStreamBridge` by default; Redis bridge exists but is opt-in | `backend/packages/harness/deerflow/runtime/stream_bridge/async_provider.py:27-46` |
| C7 | All files (uploads, artifacts, memory, per-user dirs) live on one local disk; a content-addressed blob seam exists but is disabled (`blob_storage.enabled: false`) with `local_fs` as the only backend and no producer migrated — S3 is explicitly deferred upstream | `backend/packages/harness/deerflow/config/paths.py:217-252`, `config.example.yaml:2432-2448`, `backend/packages/harness/deerflow/storage/contract.py`, `backend/docs/blob-storage.md` |
| C8 | Sandbox capacity/lease accounting defaults to per-process; Redis lease store is opt-in; default sandbox is `LocalSandboxProvider` with optional host bash | `backend/packages/harness/deerflow/config/sandbox_config.py:88-137, 209-215` |
| C9 | No rate limiting at any layer (nginx has no `limit_req`; the config's own comments recommend one that does not exist); no metrics layer; no per-tenant quota except the StudioDesk run pool | `docker/nginx/nginx.conf`, `config.example.yaml:3210-3231` |
| C10 | Models, API keys, tools, and MCP servers are server-global operator files; `extensions_config.json` is API-writable at runtime | `docker/docker-compose.yaml:121-126`, `backend/packages/harness/deerflow/config/` |
| C11 | Auth JWT secret auto-generates to a file if unset; secrets live in plaintext YAML/JSON; `$ENV` substitution silently resolves unset vars to `""` | `backend/app/gateway/auth/config.py:35-58`, `config.example.yaml:15` |
| C12 | Token usage is metered per run (`total_input_tokens`/`total_output_tokens`/`total_tokens` plus per-model JSON), but cost is estimation-only in `/api/console`; there is no invoice/payment/quota subsystem | `backend/packages/harness/deerflow/persistence/run/model.py:37-45`, `backend/app/gateway/routers/console.py:144-166` |
| C13 | Run-control has a durable cross-worker contract (cancel request/takeover/reconciliation) that is implemented and unit-tested, yet Helm still pins `gateway.replicas: 1` citing upstream issue #3948 — the pin reflects untested-in-production caution, not missing machinery | `deploy/helm/deer-flow/values.yaml:28`, `backend/packages/harness/deerflow/runtime/runs/store/base.py:322-398`, `backend/tests/test_multi_worker_run_ownership.py` |
| C14 | TLS is not terminated anywhere by default; compose binds loopback; Helm ingress ships `tls.enabled: false`; no HPA/PDB anywhere in `deploy/` | `docker-compose.yaml:48-54`, `deploy/helm/deer-flow/values.yaml` |
| C15 | The authorization module (`resource:action` permission strings + pluggable provider + `@require_permission`) ships but defaults to disabled | `backend/app/gateway/authz.py:63-95`, `config.example.yaml:3183-3184` |
| C16 | Plugin/extension trust is operator-only: `plugins:` in config imports code with Gateway privileges; extensions run build hooks; restart required | root `AGENTS.md`, `backend/packages/harness/deerflow/extensions/AGENTS.md` |

## 2. Target Architecture

```text
                    Clients (browser / API)
                             │
                    ┌────────▼─────────┐
                    │  Edge: TLS + WAF │        cert-manager ACME, rate limits, IP filters
                    └────────┬─────────┘
                             │
              ┌──────────────▼──────────────┐
              │  Nginx / Ingress (existing) │        unchanged routing contract
              └──────────────┬──────────────┘
                             │
     ┌───────────────────────┼────────────────────────┐
     │                       │                        │
┌────▼─────┐           ┌─────▼──────┐          ┌──────▼──────┐
│ Frontend │           │  Gateway   │ x N      │ Provisioner │
│ (state-  │           │ (stateless │          │ (K8s sandbox│
│  less)   │           │  workers)  │          │  pods)      │
└──────────┘           └─────┬──────┘          └──────┬──────┘
                             │                        │
        ┌────────────────────┼───────────────┬────────┘
        │                    │               │
┌───────▼──────┐   ┌─────────▼───────┐  ┌────▼─────────────┐
│  Postgres    │   │  Redis          │  │  Object storage  │
│ (all rows,   │   │ (stream bridge, │  │  (S3/GCS: files, │
│  run_events, │   │  run store HB,  │  │   artifacts,     │
│  tenancy,    │   │  sandbox leases)│  │   exports)       │
│  billing)    │   └─────────────────┘  └──────────────────┘
└──────────────┘
```

Tenancy model: an **Organization** is the billing and isolation boundary. Users belong to zero
or more organizations through memberships with roles. Every tenant-scoped row and every file
gains an `org_id` column/path segment. Personal (org-less) usage remains available for
operator accounts. StudioDesk's org tables are the seed of this model — the plan promotes
them from a vertical feature into the platform tenancy layer.

## 3. Phases

Each phase lists: goal, concrete code changes (file-level), verification gate, and rollback.
Phases are ordered so each lands a deployable state. Phases 1–3 are prerequisites; 4–6 are
the SaaS layer; 7 is hardening/productization.

---

### Phase 1 — Enable the multi-worker foundation (no tenancy yet)

**Goal:** the stack must survive more than one Gateway process before anything else.

1. Postgres + `run_events.backend: db` + `scheduler.multi_instance: true` in the deployment
   baseline (compose env and Helm values).
2. Enable the Redis stream bridge: set `stream_bridge.type: redis` (or
   `DEER_FLOW_STREAM_BRIDGE_REDIS_URL`) in both `docker/docker-compose.yaml` and
   `deploy/helm/deer-flow/values.yaml`.
3. Enable Redis-backed run ownership: `run_ownership.heartbeat_enabled: true` (the config
   key already exists; `deps.py` multi-worker path expects the persistent store).
4. Raise `GATEWAY_WORKERS=2` in compose and `gateway.replicas: 2` in Helm values; delete the
   "do not raise past 1" comment and update `NOTES.txt`.
5. Enable `SandboxOwnershipConfig` store `redis` so sandbox capacity accounting is cluster-wide.

**Files:** `docker/docker-compose.yaml`, `docker/docker-compose-dev.yaml`,
`deploy/helm/deer-flow/values.yaml`, `deploy/helm/deer-flow/NOTES.txt`,
`backend/docs/CONFIGURATION.md` (its multi-worker section already describes these flags; make
the production defaults match it).

**Gate:** a test that boots the Gateway with `GATEWAY_WORKERS=2` against Postgres+Redis and
asserts (a) both workers serve `/health/ready`, (b) an SSE stream started on worker A is
visible on worker B, (c) canceling a run routed to worker A works from worker B. New test
file: `backend/tests/test_multi_worker_runtime.py`.

**Risk/rollback:** each flag is independently revertible to the current single-process
posture; rollback = restore defaults. No schema changes in this phase.

---

### Phase 2 — Object storage: add the S3 backend, migrate producers

The blob abstraction already exists and needs no building: `storage/contract.py` defines
`BlobRef` (content-addressed by SHA-256, digest-verified reads, typed `BlobStoreError`
family, traversal-safe `kind` grammar) and the `BlobStore` ABC; `storage/manager.py`
discovers backends by folder scan; `local_fs` is the default; `blob_storage.enabled`
defaults to false and no producer is migrated yet (`backend/docs/blob-storage.md`).
This phase adds the pieces the upstream design deliberately deferred:

1. `S3BlobStore` backend, following the documented drop-in contract: create
   `storage/backends/s3/` exposing `STORE_CLASS`, implement `from_config` / `put_bytes` /
   `get_bytes` (verify the digest on read), add boto3 as an optional dependency extra, and
   extend `blob_storage_config.py` with endpoint/region/bucket/credential fields. The
   64 MiB single-put cap is a `local_fs`-backend limit, not contract — S3 sets its own
   policy and streams or splits oversized payloads before `put_bytes`.
2. Producer migration, in the two independently revertible steps the contract doc already
   plans: (a) viewed images — `ViewedImageData` gains optional `blob_ref` beside
   `actual_path`, `ViewImageMiddleware` resolves blob-first; (b) externalized tool
   results — `ToolOutputBudgetMiddleware._externalize` records a ref beside the virtual
   path. Both keep their local-path code for the `None` store case.
3. Wire uploads and artifact write paths through `get_blob_store_if_enabled()` using the
   same optional-producer pattern (local path stays authoritative when disabled).
4. Retention: keep the documented deletion rule — GC establishes liveness from durable
   checkpoint references, never from the sidecar's `writer_thread_id`; configure no S3
   lifecycle rule that expires objects without reference checks.
5. Helm: two credible end states. Fast path — keep `local_fs` with `root` on a shared RWX
   PVC (NFS/EFS), which the backend already supports for multi-instance resolution. Target
   path — `backend: s3` plus a small RWX PVC only for what genuinely needs POSIX (SQLite
   dev mode, skill scans). Migration path: one-shot admin script under `backend/scripts/`
   that copies existing files into the bucket, idempotent by content hash (which is also
   the store's native addressing).

**Files:** new `backend/packages/harness/deerflow/storage/backends/s3/*`, edits to
`backend/packages/harness/deerflow/config/blob_storage_config.py`,
`backend/packages/harness/deerflow/agents/thread_state.py` + the view-image middleware,
`backend/packages/harness/deerflow/agents/middlewares/tool_output_budget_middleware.py` (externalization),
`backend/packages/harness/deerflow/uploads/manager.py` and the artifact routes (call
sites), `pyproject.toml` (optional extra), `deploy/helm/deer-flow/values.yaml`, new
`backend/tests/test_blob_store_s3.py` (moto or live MinIO in CI), existing
`backend/tests/test_blob_store.py` stays green.

**Gate:** with `blob_storage.backend: s3`, upload → restart Gateway → download returns
byte-identical content; two workers can read each other's uploads; existing local-FS
tests stay green (default unchanged).

**Risk/rollback:** `backend: local_fs` remains the default; flipping back is a config
change. No existing data moves until step 3 runs.

---

### Phase 3 — Tenancy core: organizations, membership, row scoping

**Goal:** make `org_id` a first-class dimension without breaking single-user deployments.

1. New persistence package `backend/packages/harness/deerflow/persistence/tenants/`:
   `organizations` (id, slug, name, plan, status, created_at) and `org_members` (org_id,
   user_id, role in {owner, admin, analyst, viewer}, status). Migration `00XX_tenants.py`.
   Reuse the StudioDesk role vocabulary; keep studiodesk itself untouched (step 6).
2. `User` gains **no** hard org column; membership is the join. Add `resolve_org_id(request)`
   in the auth deps that returns the active org from (a) an `X-Org-Id` header validated
   against membership, (b) else the user's single membership, (c) else `None` (personal
   scope). Cache per-request on `request.state`.
3. Add nullable indexed `org_id` to tenant-scoped tables via migration: thread_meta, runs,
   projects, project_documents, uploads metadata, knowledge, PATs, usage rows. `NULL` =
   personal scope. Repo queries gain an org filter composing with the existing `user_id`
   filter (org role ≥ viewer sees org rows; otherwise personal rows only).
4. Authz: extend `Permissions` with org-scoped strings and make the authorization provider
   org-aware. SaaS deployments run `authorization.enabled: true` (stays default-off for
   self-hosters — no behavior change there).
5. Frontend: org context in `frontend/src/core/auth/` (types; `/api/v1/auth/me` returns
   memberships), an org switcher in the workspace shell, org scoping on project/chat lists.
   One new route: `/settings/organizations`.
6. StudioDesk: keep its tables; file a follow-up issue to rebase them onto the shared
   `organizations`/`org_members` tables (its `require_role` and audit-log helpers are the
   pattern to generalize, not to fork).

**Files:** new `persistence/tenants/`, `persistence/migrations/versions/00XX_tenants.py`,
edits to `thread_meta/model.py`, `run/model.py`, `projects/`, repos under
`persistence/*/sql.py`, `backend/app/gateway/auth_middleware.py` (stamp active org),
`backend/app/gateway/deps.py` (`resolve_org_id`), `backend/app/gateway/authz.py`,
`frontend/src/core/auth/*`, workspace list components. New tests:
`backend/tests/test_tenants_isolation.py` (cross-org invisible reads, fail-closed),
`backend/tests/test_auth_org_header.py`.

**Gate:** with two orgs and one shared user, a thread created in org A is not listable,
readable, runnable, or downloadable from org B context; `NULL`-org legacy rows remain
readable by their owners exactly as today. Full existing suite green.

**Risk/rollback:** additive columns only; the org filter is a no-op when the header is absent
and no membership exists — reverting the middleware change restores current behavior without
a data migration.

---

### Phase 4 — Per-tenant configuration and quota seams

**Goal:** operators share one deployment; tenants get their own limits (not their own YAML).

1. New `tenant_settings` table (org_id, key, value JSON): per-org model allowlist, monthly
   token/run budget, concurrency cap, sandbox provider choice (from an operator-approved
   set), retention days. Read through a cached `TenantSettingsService` using the Phase 3
   org resolver.
2. Quota enforcement points (both already single-purpose seams):
   - Runs: generalize the StudioDesk debit (`persistence/studiodesk/sql.py:186-195`, atomic
     `UPDATE ... RETURNING`) into `consume_quota(org_id, kind)` in a new
     `persistence/quota/` — same advisory-transaction style, no new machinery.
   - Concurrency: per-org cap checked at run creation next to the existing
     `max_concurrent_runs` logic.
3. Config layering: `config.yaml` stays operator-global (C10 unchanged — models and keys
   remain operator-only). Tenants select among operator-published models via the existing
   `managed_models` router rather than gaining YAML access. Document this boundary.
4. Rate limiting: add `limit_req` zones keyed on auth identity in
   `docker/nginx/nginx.conf` (strict zone for auth endpoints, general zone for API), plus
   the same at the Helm ingress annotation level. Gateway-side per-org counters land with
   Phase 6 metrics; nginx limits are the first line and exist today in no layer (C9).

**Files:** new `persistence/quota/`, `persistence/tenant_settings/`, migration,
`backend/app/gateway/routers/runs.py` + `thread_runs.py` (quota checks),
`backend/app/gateway/routers/managed_models.py` (surface org allowlist),
`docker/nginx/nginx.conf` + `nginx.local.conf`, Helm ingress annotations. Tests:
`backend/tests/test_quota_debit.py` (atomicity under concurrency),
`backend/tests/test_tenant_settings.py`.

**Gate:** an org at its budget gets 402/429 (pick one code and document it; StudioDesk
already uses 402 for pool exhaustion — follow that) while other orgs are unaffected; the
debit survives concurrent requests without double-spend (test with 20 parallel calls).

**Risk/rollback:** quota rows are additive; disabling enforcement is one service flag.

---

### Phase 5 — Metering & billing

**Goal:** turn the existing per-run token accounting into billable meters.

1. Keep RunJournal accumulation as the source of truth (C12); add an append-only
   `usage_events` write on run completion: (org_id, user_id, run_id, kind, model,
   input_tokens, output_tokens, duration_ms, created_at). No updates, ever.
2. Rollups: a nightly job (scheduled task with `multi_instance`-safe lease, same pattern as
   the trash sweep) aggregates `usage_events` into `usage_daily` (org, day, model, tokens,
   runs).
3. Pricing: operator-managed `model_pricing` table (per model, per 1M tokens, currency,
   effective date) — generalize `_ModelPricing` from `routers/console.py:144-166` into a
   real table + service. Cost is computed over daily rollups and stored on `usage_daily`
   for stable invoices.
4. Entitlements: link `tenant_settings` budgets (Phase 4) to billing periods; overage policy
   per org (block, degrade to cheaper model, or bill-over) as an enum on the org row.
5. Invoice export: `GET /api/v1/billing/invoices/{period}` (CSV/JSON) from `usage_daily`.
   No payment-processor integration in this phase — that is a Phase 7 decision (Stripe vs
   invoicing), deferred because it is jurisdiction-dependent.

**Files:** new `persistence/usage/` (events, daily, pricing), migration, a `billing` service
package under `backend/app/`, router `backend/app/gateway/routers/billing.py`, nightly job
wiring next to the existing lifespan services in `backend/app/gateway/app.py:620-714`.
Tests: `backend/tests/test_usage_ledger.py`, `backend/tests/test_billing_rollup.py`
(idempotent rollups, timezone-boundary day bucketing).

**Gate:** a synthetic month of runs produces an invoice whose totals match a brute-force
recomputation from `usage_events`; rollup rerun does not double-count; per-org totals match
the sum of that org's run token columns.

**Risk/rollback:** ledger and rollups are append-only/additive; a bug invalidates
`usage_daily` only, which is rebuildable from events.

---

### Phase 6 — Edge hardening: TLS, secrets, observability

**Goal:** make the public front door and its secrets cloud-grade.

1. TLS: Helm `ingress.tls.enabled: true` + cert-manager annotations (ACME); document the
   compose-behind-a-cloud-LB path (the nginx `X-Forwarded-Proto` mapping already exists,
   `nginx.conf:43-46`). Cookie `secure` is already scheme-derived and needs no change.
2. Secrets: replace the `.jwt_secret` auto-file (C11) with required env/secret injection in
   cloud profiles (keep the file fallback for local dev only, behind an explicit env like
   `DEER_FLOW_ALLOW_LOCAL_SECRETS=1`); provider keys move from YAML `$ENV` to a mounted
   secret file or vault reference; add startup validation that fails loudly on empty
   provider keys when the SaaS profile is active (the current silent `""` at C11 is
   unacceptable there).
3. Observability: add `/metrics` (Prometheus) via `prometheus-fastapi-instrumentator`
   (request latency/status by route, org tag where cheap); emit run lifecycle counters from
   `RunManager` transitions; ship a Grafana dashboard JSON under `deploy/grafana/`.
   Langfuse/Monocle LLM tracing stays as-is.
4. SECURITY.md: replace the 12-line stub with cloud deployment hardening guidance (TLS,
   secrets, rate limits, sandbox provider choice, AIO network policy, and the
   `allow_host_bash` prohibition in SaaS profiles).

**Files:** `deploy/helm/deer-flow/values.yaml` + new cert-manager template,
`backend/app/gateway/auth/config.py`, `backend/app/gateway/app.py` (metrics mount),
`deploy/grafana/`, `SECURITY.md`, `backend/docs/CONFIGURATION.md`. Tests:
`backend/tests/test_secrets_validation.py` (SaaS profile refuses empty keys).

**Gate:** `helm template` renders TLS + cert-manager annotations; `/metrics` scrapes with
org-labeled counters during a load test; Gateway startup fails fast on missing secrets in
the SaaS profile; local dev flow unchanged.

**Risk/rollback:** all additive; the metrics endpoint is config-disabled; the
secret-requirement profile is opt-in per deployment.

---

### Phase 7 — Productized SaaS surface

**Goal:** close the gaps between "capable" and "sellable".

1. Admin console: `/workspace/admin` (frontend) + `/api/v1/admin/*` (Gateway, admin-gated)
   for org lifecycle, member management, quota/plan edits, usage dashboards. Reuse the
   `/console` operator UI pattern (`backend/app/gateway/routers/console_ui.py` —
   dependency-free single-file HTML) for the operator variant.
2. Client-facing API keys: generalize PATs (`auth/pat.py`, already SHA-256-digested with a
   default-deny route allowlist) with org scoping + per-key rate/usage caps; keys inherit
   the org's entitlements.
3. Sandbox posture for SaaS: default profile = provisioner/K8s or AIO/E2B provider with
   redis ownership; `LocalSandboxProvider` + `allow_host_bash` hard-refused in the SaaS
   profile (config validation, not just docs).
4. Tenant onboarding: signup → org creation → first-member-owner flow (extends the existing
   first-run `create_first_admin` / setup page pattern, `auth/local_provider.py:86`).
5. Billing processor decision (Stripe or invoice-only) — explicit operator gate, out of
   scope of code changes here.

**Gate:** a fresh tenant self-serves onboarding, runs research within quota, hits a soft
budget with visible usage, and receives an invoice export — demonstrated end-to-end in
staging under a two-org load test (isolation + concurrency + metering together).

**Risk/rollback:** each sub-feature ships behind its own flag; the SaaS profile validation
(step 3) is the only "refuse to boot" change and is profile-gated.

## 4. Sequencing, Dependencies, Team Shape

| Phase | Depends on | Can parallelize with | Suggested effort |
| ----- | ---------- | -------------------- | ---------------- |
| 1 multi-worker | — | Phase 2 | 1–2 wk |
| 2 object storage | — | Phase 1 | 1–2 wk |
| 3 tenancy core | 1 (CI runs multi-worker), 2 (org file keys) | — | 2–4 wk (largest) |
| 4 quota/config seams | 3 | 5 (schema only) | 1–2 wk |
| 5 metering/billing | 3, 4 | 6 | 2–3 wk |
| 6 edge hardening | — (independent) | any | 1–2 wk |
| 7 productization | 3, 4, 5 | — | 2–3 wk |

A team of 2–3 backend + 1 frontend + 1 infra lands this in roughly 8–11 weeks. Phases 1, 2,
and 6 have no interdependencies and can start immediately in parallel.

## 5. Compatibility Commitments

- Self-hosted single-user deployments keep today's defaults: memory/sqlite backend, local
  filesystem, single worker, authorization module off, no org concepts in the UI. Every SaaS
  behavior sits behind config profiles or additive nullable columns.
- Existing API consumers see no breaking route changes; only new headers (`X-Org-Id`) and
  new routers (`/api/v1/billing/*`, `/api/v1/admin/*`, `/api/v1/tenants/*`).
- `config.yaml` and `extensions_config.json` remain operator-global and gitignored; no
  tenant can ever write them (C10 boundary preserved and pinned by tests).
- StudioDesk (uncommitted) is not modified by this plan; it gets a rebase issue in Phase 3
  and keeps working as-is until then.
- The harness boundary test (`backend/tests/test_harness_boundary.py`) must stay green:
  tenancy, quota, and billing live in `app/` (Gateway), except additive persistence models,
  which follow the existing `persistence/` layout inside the harness package.

## 6. Top Risks

| Risk | Mitigation |
| ---- | ---------- |
| The durable run-control contract (C13) is unit-tested in-process but not verified end-to-end across real processes against Postgres+Redis | Phase 1 gate runs exactly that E2E (two workers, cross-worker cancel/SSE); the helm `replicas: 1` pin lifts only after it passes |
| An org filter missed in one repo → cross-tenant leak | Phase 3 gate includes a repo-by-repo audit list; add a conftest fixture that runs every repo-read test under two orgs |
| Quota debit races | Copy the studiodesk atomic-SQL pattern and prove it with a parallel-debit test before any enforcement ships |
| Metering disputes (billed tokens ≠ client expectation) | Ledger stores per-run raw counts with run_id; invoice lines stay drillable |
| Extension/plugin code execution (C16) under multi-tenancy | Operator-only, as today; tenant-supplied plugins stay prohibited; stated in the SECURITY.md rewrite |

## 7. Where to Go Next

- Architecture context: [../ARCHITECTURE.md](../ARCHITECTURE.md)
- Shipped authorization model: [./authorization.md](./authorization.md)
- StudioDesk tenancy seed: [./studiodesk.md](./studiodesk.md)
- Existing RFCs this plan builds on: `docs/plans/2026-07-10-pluggable-authorization-rfc.md`,
  `docs/plans/2026-07-15-authz-phase1a-implementation-plan.md`
