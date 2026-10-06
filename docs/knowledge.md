# Knowledge

DeerFlow's knowledge subsystem adds optional retrieval-augmented grounding from an external knowledge service (RAGFlow by default, LightRAG as an alternative) to chat turns. It has three cooperating parts: a versioned per-message *knowledge scope* contract that records which datasets and documents a turn may retrieve, a Gateway admission path that validates and snapshots that scope onto the current user message, and a middleware that enforces the scope at the model and tool boundaries. Knowledge management (creating datasets, uploading documents) is not part of DeerFlow — it remains in the provider's own UI.

Related: [ARCHITECTURE.md](./ARCHITECTURE.md) (middleware chain), [authorization.md](./authorization.md) (route permissions on the catalog API). Retrieval tool wiring lives in `backend/packages/harness/deerflow/community/ragflow/` (see its `AGENTS.md` for citation snapshot rules); the scope contract is `backend/packages/harness/deerflow/knowledge_scope.py`.

## 1. Capability configuration

Knowledge is disabled by default and gated by two keys in `config.yaml` (`backend/packages/harness/deerflow/config/knowledge_base_config.py`, mirrored at `knowledge_base:` in `config.example.yaml`):

| Key | Default | Meaning |
|---|---|---|
| `knowledge_base.enabled` | `false` | Master switch for the knowledge capability |
| `knowledge_base.scope_selection_enabled` | `false` | Per-chat dataset/document selection in custom-agent and lead-agent chat |

Both are hot-reloadable. Provider connection and retrieval settings deliberately do **not** live here: they belong to the matching `tools:` entry — the `knowledge_search` tool — so one config block never mixes capability state with provider credentials. The `/api/features` endpoint exposes whether knowledge scope selection is available so the frontend can show or hide the selector.

Two `knowledge_search` implementations ship, configured as ordinary tools under `tools:` in `config.yaml`; duplicate tool names keep the first entry, so exactly one should be enabled:

- **RAGFlow** — `deerflow.community.ragflow.tools:knowledge_search_tool` (plus `list_knowledge_bases_tool`). Connection keys: `base_url`, `api_key`, `timeout` (30), retrieval keys: `page_size` (8), `similarity_threshold` (0.2), `vector_similarity_weight` (0.3), `top_k` (256), `max_chars_per_chunk` (800), `max_total_chars` (8000). The optional `datasets` list is an operator-controlled allowlist of stable RAGFlow dataset IDs; omitting it searches every tenant-visible dataset, and an explicit empty list is invalid.
- **LightRAG** — `deerflow.community.lightrag.tools:knowledge_search_tool`. Requires LightRAG v1.4.9+ (response envelope and citation fields). Searches the deployment's single indexed workspace; `mode` picks the retrieval strategy (`naive`, `local`, `global`, `hybrid`, or `mix`, default `mix`). `api_key` is optional only for loopback/trusted-network servers.

Scope selection additionally requires the RAGFlow provider: the bundled selector support check (`backend/app/gateway/knowledge_scope_admission.py::assistant_supports_knowledge_scope`) returns true only when the effective `knowledge_search` tool's `use` path equals the RAGFlow provider constant, so selecting a LightRAG-backed tool hides scope selection.

**Rule**: `knowledge_base` is a capability gate only — credentials and retrieval tuning always live on the `knowledge_search` tool entry.

## 2. The knowledge scope contract

`KnowledgeScope` (`deerflow.knowledge_scope`) is the canonical, versioned snapshot of one user turn's retrieval scope. The model is strict (`extra="forbid"`) and normalizes deterministically:

| Field | Constraints |
|---|---|
| `version` | Literal `1` |
| `mode` | `all`, `selected`, or `disabled` |
| `dataset_ids` | `selected` mode requires ≥1; at most 100; unique after trim |
| `document_filters` | Optional; at most one filter per dataset, each filter's dataset must be selected; total document IDs across filters ≤1000 |
| `display` | Optional UI hint: ≤20 datasets, ≤50 documents total, non-blank names ≤256 codepoints; display entries must belong to the selection, and displayed documents require a matching document filter |

`all` and `disabled` scopes must not carry selections or a display block. The whole canonical JSON form is capped at 64 KB. IDs are trimmed non-empty strings of at most 256 codepoints.

Two projections separate trust domains. `canonicalize_knowledge_scope` produces the stable JSON-safe representation stored on the message. `execution_scope` returns the same dict with `display` removed — the display block is an untrusted client-supplied rendering hint, and runtime consumers must never read it. `strip_message_knowledge_scope` copies a message without its snapshot so raw scope data does not flow back into model requests.

**Rule**: runtime consumers use `execution_scope`; the `display` block is display-only and never constrains retrieval.

## 3. Gateway admission

Every new turn passes through `admit_message_knowledge_scope` (`backend/app/gateway/knowledge_scope_admission.py`) before the graph runs. It scans the input messages and enforces the trust boundary:

- A `knowledge_scope` snapshot is allowed **only on the current HumanMessage** — on any other role, on an older HumanMessage, or on more than one message, the request fails with 422.
- A snapshot on an unsupported assistant/provider pairing fails with 422.
- The snapshot must canonicalize; the first validation error's message is surfaced in the 422 detail.

Three supply paths decide where the scope comes from:

1. **Explicit client scope** — a snapshot on the current HumanMessage is canonicalized, written back onto that message, and returned as execution scope.
2. **Agent default** — a new turn with no explicit scope inherits the custom agent's configured `knowledge_scope` default. Recovery never uses this path, so editing an agent's default cannot retroactively change the scope of a resumed historical turn.
3. **Recovery** — regenerate, edit-regenerate, and resume flows pass the server-resolved source snapshot as `recovery_scope`, which is authoritative and replaces any client-supplied value. A legacy `None` snapshot stays `None` rather than picking up a subsequently edited default.

Admission requires `knowledge_base.enabled` plus the RAGFlow-provider check from Section 1 whenever a concrete scope (client, default, or recovery) is about to apply. The admitted execution scope is injected into the run's runtime context under the reserved key `__knowledge_scope_execution`; per Gateway convention this key is server-owned and client-supplied copies are stripped.

**Rule**: the server, not the client, decides which scope a recovered turn uses; client snapshots are admitted only on the current HumanMessage of a new turn.

## 4. Runtime enforcement

`KnowledgeScopeMiddleware` (`backend/packages/harness/deerflow/agents/middlewares/knowledge_scope_middleware.py`) runs immediately after `InputSanitizationMiddleware` in the shared runtime chain. It never reads storage or calls RAGFlow; it projects only what admission admitted:

- **Scope resolution** (`before_agent`): if the runtime context already carries an admitted scope it is re-projected through `execution_scope`. Otherwise — standalone harness callers without a Gateway admission pass — the middleware looks for a snapshot on the candidate new messages only: messages past the checkpoint boundary of pre-existing IDs, or just the terminal input message when no boundary is known. It never searches backwards through arbitrary history. The same HumanMessage-only, single-scope rules apply as ValueError.
- **Model boundary** (`wrap_model_call`): scope and display data are stripped from every model-bound message, and when the effective mode is `disabled` the `knowledge_search` tool is removed from the model-visible toolset entirely.
- **Tool boundary** (`wrap_tool_call` / `awrap_tool_call`): a `knowledge_search` call under `disabled` mode is short-circuited with the error ToolMessage `Error: Knowledge search is disabled for this turn.` — the tool never executes.

Modes therefore behave as: `all` retrieves across the operator-permitted datasets; `selected` restricts retrieval to the scoped datasets (and document filters, enforced by the retrieval tool's validation); `disabled` removes retrieval for the turn even if the tool is installed.

**Rule**: `disabled` mode blocks `knowledge_search` without touching the provider — enforcement is local to the middleware chain.

## 5. Retrieval and citations

The retrieval tool enforces the operator's allowlist at search time, not as an authorization decision: dataset IDs are configuration data, never shown to the model, and the tool prompt instructs the model to copy the supplied `[citation:N](#knowledge-...)` links exactly. When a scope selects documents, each dataset's document IDs are validated against the provider in batches of at most 100 IDs with a bounded concurrency of four, merged in input order; any batch error, missing document, or non-searchable document rejects the whole scope. The application-level 1000-document selection limit is kept separate from the provider's own per-request limit.

Citations are evidence snapshots, not decoration. `knowledge_search_tool` returns native `content_and_artifact`: the model-visible text carries `[citation:N](#knowledge-<opaque-id>)` links that resolve to bounded `artifact.knowledge_sources` version-one snapshots retained in the thread's stored messages. Properties:

- Source IDs are unique **per retrieval**, never per-message ordinals; only entries actually emitted get source records.
- Provider locators (dataset IDs, connection details) stay in the artifact; source names and text are credential-redacted in both representations.
- The retained excerpt is exactly what was sent to the model, with truncation marked — a fresh chunk is never fetched and presented as historical evidence.
- Output budgeting retains complete evidence entries and their source records together, including delegated subagent results and model-request history; an excerpt under an existing ID is never shortened, and entries that cannot fit are dropped with an omission notice.
- The frontend source dialog reads these stored thread messages; it introduces no unauthenticated document proxy. Durable batch result storage and standalone Markdown exports do not include native source artifacts.

**Rule**: a citation link is only as trustworthy as its stored snapshot — budgeting may drop a whole entry with a notice but never truncate the excerpt under a live ID.

## 6. Catalog API

Scope selection needs a dataset/document picker, served by `backend/app/gateway/routers/knowledge.py` under `/api/knowledge/retrieval-catalog`. Both endpoints are authenticated and require the `threads:read` route permission:

| Endpoint | Purpose |
|---|---|
| `GET /api/knowledge/retrieval-catalog/datasets` | Paged, searchable dataset list for one agent (`agent_name` query); entries carry `id`, `name`, `selectable` |
| `GET /api/knowledge/retrieval-catalog/datasets/{dataset_id}/documents` | Paged, searchable document list inside one dataset |

Behavior:

- The catalog is **read-only** and exists only for main and custom-agent chat scope selection; knowledge management stays in RAGFlow.
- Before touching the provider, the request must pass all selection gates: `knowledge_base.enabled`, `scope_selection_enabled`, and assistant support for the requested agent — otherwise 409 `Knowledge scope selection is unavailable for this assistant.`
- Unresolved RAGFlow retrieval settings (missing configuration) return 503 `Knowledge retrieval is not configured.`
- RAGFlow API, connection, protocol, and unexpected failures are all normalized to 502 with fixed detail strings; raw provider payloads and credentials never reach the client.
- The datasets listing resolves the operator's configured scope first; if that scope cannot be resolved the endpoint returns 409 rather than listing the tenant.
- A document listing for a dataset outside the operator's configured scope returns 404 `Knowledge base not found.` — the same detail as an unknown dataset, so the catalog does not become a dataset-existence oracle.
- Selectability is derived from provider state: a dataset is selectable when it has an embedding model and non-zero chunk count; a document is selectable when its parse run is `DONE` and its chunk count is positive.
- Pagination is server-side (`page`, `page_size` up to 100, default 20) with case-insensitive substring `search`; document pages proxy the provider's own pagination parameters.

## 7. Gaps

- Knowledge scope selection is implemented end-to-end in the backend and surfaced through `/api/features`, but `frontend/src/content/en/` contains no user-facing documentation text for it (a search over the English content tree finds no knowledge-related pages); the UI copy lives only in component code.
- The LightRAG provider works with `knowledge_search` but not with scope selection, which is RAGFlow-only by the support check; there is no documented migration path for scoping LightRAG retrievals.
