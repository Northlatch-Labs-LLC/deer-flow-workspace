# Authorization

DeerFlow's authorization subsystem decides what an authenticated caller may do. It is two layers driven by one pluggable policy: an assembly-time layer that removes tools and skills from an agent before it is built, and a run-time layer that re-checks each tool call before execution. The Gateway applies the same policy to HTTP routes and to model listing. Two credential kinds reach those decisions: interactive session cookies and personal access tokens (PATs), each with its own trust boundary.

Related: [ARCHITECTURE.md](./ARCHITECTURE.md) (middleware chain), [guardrails.md](./guardrails.md) (the middleware that hosts run-time checks). Historical intent lives in `docs/plans/2026-07-10-pluggable-authorization-rfc.md` and its implementation notes; this document describes the code that ships today. Core modules: `backend/packages/harness/deerflow/authz/`, `backend/app/gateway/authz.py`, `backend/app/gateway/auth_middleware.py`, `backend/app/gateway/deps.py`.

## 1. Data model

`backend/packages/harness/deerflow/authz/` defines the vocabulary shared by every layer:

| Type | Shape |
|---|---|
| `Principal` | `{user_id, role, oauth_provider, oauth_id, channel_user_id, is_internal, attributes}` — who is acting; `attributes` is copied, so callers cannot mutate a cached principal's contents |
| `AuthzRequest` | `{principal, resource, action, target, context}` — one decision question |
| `AuthzDecision` | `{allow, reasons, policy_id, metadata}` — one answer, with machine-readable reasons |
| `AuthorizationProvider` | Protocol: `name`, `authorize()`, `aauthorize()`, and `filter_resources(principal, resource_type, candidates)` returning the allowed subset of candidate IDs |

`filter_resources` is required, not optional: callers intersect its answer with their candidates, and a provider that cannot answer must say so rather than silently allowing everything. Providers must be thread-safe. Identity (who) is separate from enforcement (what): the Gateway strips client-supplied identity overrides, and only the server auth source sets `is_internal`.

**Rule**: authorization providers answer per-request questions; they never hold per-request state.

## 2. The RBAC provider

`RbacAuthorizationProvider` is the shipped provider. Configuration maps each role to a table of resource keys, each holding `{allow, deny}` lists:

| Resource key | Covers |
|---|---|
| `tools` | Agent tools (`tool` requests) |
| `models` | Model selection (`model` requests, action `use`) |
| `skills` | Skill activation (`skill` requests) |
| `sandbox` | Sandbox acquisition (`sandbox` requests, target `"*"` sentinel) |
| `mcp_servers` | MCP server tools |
| `routes` | Gateway route permissions (Section 5) |
| `plugin_actions` | Plugin action/page targets, `"{namespace}/{part}"` |
| `plugin_management` | Plugin administrative parts (`permissions.read` / `permissions.write`) |

Semantics, applied in order:

- **Deny wins.** A name on both lists is denied.
- A missing resource policy for a role is **default allow** — with the role's deny list still applied.
- `allow: "*"` (or `true`) allows everything in that resource class; a list allows only its members; `[]` (or `false`) allows nothing.
- The `action` field is **not** a rule dimension — RBAC decides on `(resource, target)` pairs only.
- An unknown role in the mapping raises; whether that becomes a request failure depends on `authorization.fail_closed`.
- Invalid provider configuration (malformed shape) raises `ValueError` at construction, never at decision time.
- Decision metadata: `policy_id` is `rbac:unrestricted` for wildcard allows, `rbac:allow` or `rbac:deny` otherwise; reasons are `authz.no_policy`, `authz.allowed`, or `authz.denied`.

Plugin targets are built only by three validating constructors (raising `PluginTargetError` on bad input): namespaces match `[a-z][a-z0-9_.-]{0,95}`, parts `[a-z][a-z0-9_-]{0,63}`, surfaces `[a-z][a-z0-9-]{0,63}`. `plugin_action_target(ns, "reports")` and `plugin_page_target(ns, "reports")` produce byte-identical strings, so readers key on the `(resource, target)` pair, and the two management parts exist as distinct targets precisely because RBAC ignores `action`.

**Rule**: RBAC's default for an unconfigured resource is allow — absence of policy is not restriction; configure deny lists to constrain.

## 3. Layer 1 — assembly-time capability filtering

When `authorization.enabled` is true, the agent assembly path (`tool_filter.py`, `skill_filter.py`) resolves a principal for the caller and passes every candidate tool and skill name through `filter_resources` before anything binds to the graph. Denied names are removed from the toolset; they are not merely flagged.

Because the names never bind, a model cannot call them, and `tool_search` cannot promote them back: deferred-tool promotion only re-exposes names that survived Layer 1, and a bypass that would reintroduce a filtered name fails closed. The infrastructure-tools exemption (framework plumbing tools that must exist for the agent to function) is bound to `tool_identity` **object identity** — the exact registered tool objects — not to name matching, so a same-named replacement does not inherit the exemption.

Layer 1 runs across agent paths, including delegated subagents, which inherit the dispatching principal.

**Rule**: Layer 1 removes capabilities before binding; later layers can only deny again, never restore.

## 4. Layer 2 — run-time enforcement

Every tool call passes `GuardrailMiddleware` (see [guardrails.md](./guardrails.md)). When authorization is enabled, the same provider instance used for Layer 1 is wrapped in `GuardrailAuthorizationAdapter` and appended as an authorization gate, so each call is re-checked with an `AuthzRequest` for `(resource, action, target)` derived from the call. Authorization runs outermost — it can deny before an external guardrail service is consulted, and guardrails still evaluate calls that authorization allows.

Failure behavior follows the shared guardrail machinery: a deny short-circuits the call with an error `ToolMessage`, publishes a neutral `AuthorizationOutcome` into the per-run runtime context keyed by `tool_call_id` (under the `__`-prefixed `__authorization_outcome` key that `build_run_config` strips from caller input, so forgeries cannot be injected), and records a `middleware:guardrail` journal entry. Provider errors follow `authorization.fail_closed`: fail-closed denies the call (`oap.evaluator_error`-style handling), fail-open allows it and logs.

**Rule**: one provider, two layers — a name hidden at assembly can never pass at run time, and a run-time deny cannot be bypassed by a name Layer 1 never saw.

## 5. Gateway route permissions

`backend/app/gateway/authz.py` defines 19 permission constants and an `AuthContext` (slots `user`, `permissions`) exposing `has_permission("resource:action")`:

| Resource | Permissions |
|---|---|
| `threads` | `read`, `write`, `delete` |
| `runs` | `create`, `read`, `cancel` |
| `projects` | `read`, `write`, `delete` |
| `memory` | `read`, `write` |
| `agents` | `read`, `write` |
| `studiodesk` | `read`, `write` (see [studiodesk.md](./studiodesk.md)) |
| `watchlists` | `read`, `write`, `delete` |
| `signals` | `read`, `write` |

Route authorization resolves these per caller with `resolve_route_permissions(user, is_internal)`:

- **Authorization disabled** (`enabled is not True`): every caller gets all 19 permissions — the feature is off, not deny-by-default.
- **Enabled**: each permission becomes an `AuthzRequest` with `resource="route"`, `action` = the permission's action, `target` = the full permission string, dispatched via `asyncio.gather`. A per-permission provider error keeps that permission under fail-open and drops it under fail-closed; a failure resolving the provider itself yields `[]` (fail-closed) or all permissions (fail-open).
- The provider instance is cached, keyed on the config object's `id()` plus a signature of its sorted model dump, so a live config edit produces a fresh provider on the next request without a restart.

`_is_internal_caller` is true when any of: the request's `auth_source` state is the internal token source, the user's `system_role` is the internal system role, or a valid internal auth token header is present. Internal callers bypass route permission filtering.

**Rule**: `authorization.enabled: false` means "all route permissions granted" — disabling authorization is not the same as hardening it.

## 6. Authentication sources and dispatch

`backend/app/gateway/deps.py` and `auth_middleware.py` dispatch credentials in a fixed order: internal service token → Bearer PAT → session cookie → (if auth is disabled) anonymous → 401 `NOT_AUTHENTICATED`.

- **Session**: an HttpOnly `access_token` cookie holding a JWT. A `token_version` claim mismatch against the stored user (`payload.ver != token_version`) is rejected with 401 `TOKEN_INVALID` "Token revoked (password changed)". Admin means `system_role == "admin"`. Public paths skip authentication: the prefixes `/health`, `/docs`, `/redoc`, `/openapi.json`, `/console`, `/api/v1/auth/oauth/`, `/api/v1/auth/callback/`, `/api/webhooks/`, and the exact endpoints `/api/v1/auth/login/local`, `/register`, `/logout`, `/setup-status`, `/initialize`, `/providers`.
- **PAT**: Bearer credentials carrying a personal access token (Section 7).
- A **present-but-invalid** Bearer token is a hard 401 "Invalid token" — the dispatcher never falls back to the cookie, so a stolen or stale token cannot be silently downgraded, and the single generic message avoids a token-validity oracle.

PAT credentials are additionally narrowed: `is_admin_user` is false for a PAT principal even if the owning user is an admin; `require_session_source` rejects non-session callers with 403 "This endpoint requires interactive session authentication"; and `/change-password` rejects PATs and auth-disabled requests. With no configured database (memory backend), PAT-authenticated requests to token-managing routes return 503 "Personal access tokens require a configured database".

**Rule**: an invalid Bearer token fails the request outright — there is no cookie fallback and no error detail that distinguishes unknown from expired.

## 7. Personal access tokens

**Format and storage** (`backend/app/gateway/auth/pat.py`, `backend/packages/harness/deerflow/persistence/personal_access_tokens/`):

- Tokens are `dfp_` plus a fixed-width base62 encoding of 32 CSPRNG bytes. Only the SHA-256 hex digest is stored; comparison uses `digest_matches`, a constant-time `hmac.compare_digest`.
- The `personal_access_tokens` table stores `id`, `user_id` (indexed), `name` (max 128 chars), `token_digest` (unique index), `scopes` (JSON, stored sorted), `expires_at` / `last_used_at` / `revoked_at` (nullable), `created_at`.
- `PersonalAccessTokenRepository` throttles `last_used_at` writes to once per 300 seconds per token, keeps that throttle in memory (cleared past 4096 entries), and never raises from a usage-stamp failure.
- `get_active_by_digest` returns nothing for revoked or expired tokens (expiry normalized for SQLite's tzinfo loss); stale rows remain readable for audit.

**Scopes** — `PAT_ALLOWED_SCOPES` admits 16 of the 19 route permissions; `memory:*` and `agents:*` are never grantable to a token:

| Allowed (16) | Excluded (4) |
|---|---|
| `threads:read`, `threads:write`, `threads:delete` | `memory:read` |
| `runs:create`, `runs:read`, `runs:cancel` | `memory:write` |
| `projects:read`, `projects:write`, `projects:delete` | `agents:read` |
| `studiodesk:read`, `studiodesk:write` | `agents:write` |
| `watchlists:read`, `watchlists:write`, `watchlists:delete` | |
| `signals:read`, `signals:write` | |

`validate_scopes` rejects unknown and empty scopes and stores them deduplicated and sorted. Resolved route permissions are intersected with the token's scopes — **a token narrows what its user may do, never widens it**.

**Route boundary** — PATs are accepted only on an enumerated allowlist of method-plus-path-regex rules (`_PAT_ROUTE_RULES`) covering the threads, projects, documents, trash, studiodesk, and runs subtrees. Everything else is default-deny with 403 "PAT credentials are not permitted on this route"; matching normalizes trailing slashes.

**Rule**: a PAT is a narrowed credential twice over — scope intersection on permissions, plus a default-deny route allowlist — and neither mechanism can grant more than the owning session user has.

## 8. Run ownership leases

`RunOwnershipConfig` (`run_ownership_config.py`, `run_ownership:` in `config.example.yaml`) is concurrency infrastructure, not user-facing authorization: `lease_seconds` (default 30, ≥5), `grace_seconds` (default 10, ≥0, doubling as the clock-skew budget for multi-node deployments), and `heartbeat_enabled` (default false; when on, a heartbeat renews the lease every `lease_seconds/3`). It governs which process instance owns a running run, so a crashed Gateway cannot leave a run locked forever.

## 9. Configuration reference

| Key | Default | Meaning |
|---|---|---|
| `authorization.enabled` | `false` | Master switch; off ⇒ all route permissions, no tool/skill filtering, no run-time gate |
| `authorization.fail_closed` | `true` | Provider errors deny (true) or allow (false) |
| `authorization.default_role` | `"user"` | Role applied when a principal carries none |
| `authorization.provider.use` | `None` (built-in RBAC) | Dotted path of an `AuthorizationProvider` |
| `authorization.provider.config` | `{}` | Provider-specific settings |
| `run_ownership.lease_seconds` | `30` | Run lease duration (≥5) |
| `run_ownership.grace_seconds` | `10` | Expiry grace / clock-skew budget (≥0) |
| `run_ownership.heartbeat_enabled` | `false` | Renew lease every `lease_seconds/3` |

`authorization` is hot-reloadable as a live singleton; the route provider cache invalidates on any config change. RBAC is configured under `roles:` in `config.yaml` (see `config.example.yaml` for an `admin` / `user` / `guest` example: admin `"*"`, user denying `update_agent` and all `plugin_management`, guest restricted to `web_search`, `threads:read`/`runs:read`, `gpt-4o-mini`, no sandbox, no skills).

Local-password and OIDC settings (`auth.local`, `auth.oidc` — registration toggle, login attempt lockout, PKCE and nonce flags, `auto_create_users`, `admin_emails`) ship commented-out in `config.example.yaml`; they configure authentication (who you are), not authorization (what you may do).

## 10. Relationship to the RFCs

`docs/plans/2026-07-10-pluggable-authorization-rfc.md` and its implementation notes record the design history; `2026-07-15-authz-phase1a-implementation-plan.md` plans Phase 1a. Per the implementation notes' precedence rule, **merged contracts win over old RFC examples** — where this document and an RFC draft example disagree, the code (and this document) is authoritative. Known divergences: Phase 0 shipped the `GuardrailAuthorizationAdapter` run-time path without the RBAC provider or capability filtering, both of which landed later; RFC draft role examples predate the final `roles:` schema.

Regression coverage: `backend/tests/test_auth_me_permissions.py` (route permission resolution per caller) and `backend/tests/test_authorization_route_permissions.py` (permission/deny wiring).

## 11. Gaps

- ~~`studiodesk:read` / `studiodesk:write` are enforced permissions but no user-facing page exists~~ — resolved: [studiodesk.md](./studiodesk.md) now documents the subsystem, including the role matrix behind these permissions.
- Route authorization decisions are not individually surfaced to callers beyond 403s; the `AuthorizationOutcome` audit trail covers tool calls, not HTTP requests.
- PAT route rules are an enumerated allowlist in code; adding a route requires editing `_PAT_ROUTE_RULES`, and there is no config surface for it.
