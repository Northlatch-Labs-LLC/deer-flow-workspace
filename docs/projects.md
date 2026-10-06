# Projects

Projects bundle a user's threads, instructions, and a document shelf. A thread assigned to a project gets the project's instructions injected as run context, and its files are discoverable through the project. Documents on the shelf are content-addressed, deduplicated, and deletable through a recoverable trash tier.

Related docs: [ARCHITECTURE.md](ARCHITECTURE.md) for the overall stack, [studiodesk.md](studiodesk.md) for the org-scoped variant of the same ownership pattern, [api-reference.md](api-reference.md) for the full router map.

## 1. Project model

Two ORM tables live in `backend/packages/harness/deerflow/persistence/projects/model.py`. `projects` (`ProjectRow`) is created by migration `0019_projects`; `project_documents` (`ProjectDocumentRow`) by `0024_project_documents`.

`ProjectRow` columns: `id` (uuid4 hex, the only external identity), `user_id` (indexed), `name` (128), `instructions` (Text, user-authored project context), `presentation` (JSON), `status` (`active` | `archived`, indexed), timestamps. There is deliberately no sharing, `memory_mode`, or agent-config column — no consumer exists.

**Ownership**: projects are single-owner (per-user), unlike StudioDesk's org memberships. Every repository method resolves the caller via `resolve_user_id(..., AUTO)` and filters by `user_id`; a foreign project is indistinguishable from a missing one, and callers map `None`/`False` to 404 — never a 403 that would leak existence.

## 2. Project lifecycle

`backend/app/gateway/routers/projects.py` mounts `/api/projects` (tag `projects`). Its docstring scopes the router itself to "Phase 1: organization only" — documents and trash live in sibling routers (§4–§6).

| Method & path | Permission | Notes |
| --- | --- | --- |
| `POST /api/projects` | `projects:write` | 201; name 1–128 required, `instructions` defaults `""`, `presentation` defaults `{}` |
| `GET /api/projects` | `projects:read` | Optional `status` filter |
| `GET /api/projects/config` | `projects:read` | `instructions_max_bytes` + `trash_retention_days` for client-side validation; declared before `/{project_id}` so it is never swallowed as an id |
| `GET/PATCH/DELETE /api/projects/{project_id}` | `projects:read` / `write` / `delete` | Fail-closed 404 "Project not found" |
| `POST /api/projects/{project_id}/archive` | `projects:write` | Sets status `archived` |
| `POST /api/projects/{project_id}/restore` | `projects:write` | Sets status `active` |
| `GET /api/projects/{project_id}/threads` | `projects:read` + `threads:read` | Member threads, `archived=false`, limit default 1000 (1–1000) |

**Rule**: the UTF-8 byte cap on `instructions` is enforced at write time with a 422 — the server never truncates user text. The limit comes from `projects.instructions_max_bytes` (default 8192, range 256–262144, `backend/packages/harness/deerflow/config/projects_config.py`).

Archive semantics: an archived project keeps read access (`_require_project` accepts any status) but rejects writes — shelf uploads and document trash fail inside the repository's locked transaction and surface as the same 404. Thread assignment (`ProjectNotAssignableError`) treats missing, foreign, and archived targets as one signal, mapped to 404 on the explicit API.

Project deletion (`ProjectRepository.delete`) is one transaction: lock the project row (`SELECT … FOR UPDATE`; SQLite takes `BEGIN IMMEDIATE` up front), move every active shelf row to trash with a `trash_origin` snapshot, clear `threads_meta.project_id` on member threads, then delete the row. No filesystem work happens — shelf bytes are immutable and owned by the document row's exclusive namespace, so trash and delete are pure row transitions.

## 3. Threads in a project

Membership is the thread's `threads_meta.project_id`. `GET /api/projects/{project_id}/threads` lists member threads through `thread_store.search(project_id=..., archived=False, ...)` — **active threads only, mirroring the sidebar's `archived: false` lists**. The response model is deliberately narrow (`thread_id`, `display_name`, `created_at`, `updated_at`, redacted `metadata` via the shared `redact_metadata_secrets` validator).

At run start, `deerflow/projects/context.py` resolves the project once per run and pins `{project_id, name, instructions, shelf}` — the rendered `<project>` block and a bounded `<documents>` shelf index (`shelf_index_max_entries` default 50, `shelf_index_max_bytes` default 4096; the byte budget binds before the entry cap so CJK-heavy shelves cannot overflow it) ride a transient server-owned message. Archived membership retains instructions and read-only shelf access. Two agent tools, `list_project_documents` and `read_project_document` (`deerflow/projects/tools.py`), read the shelf inside runs.

## 4. Document shelf

`backend/app/gateway/routers/project_documents.py` mounts `/api/projects/{project_id}/documents` (tag `project-documents`).

| Method & path | Permission | Notes |
| --- | --- | --- |
| `GET /api/projects/{id}/documents` | `projects:read` | Paged (limit default 100, max 1000); computes read-time `content_missing` for the whole page in one offloaded pass |
| `POST /api/projects/{id}/documents` | `projects:write` | Multipart upload; 201 created, 200 on a content dedup hit |
| `POST /api/projects/{id}/documents/from-thread` | `projects:write` + `threads:read` | Copy a thread upload/output onto the shelf with provenance |
| `POST /api/projects/{id}/documents/{doc_id}/attach-to-thread/{thread_id}` | `projects:write` + `threads:write` (owner check) | Independent copy into a thread; claims a unique filename |
| `GET /api/projects/{id}/documents/{doc_id}/content` | `projects:read` | Inline preview or forced download (below) |
| `DELETE /api/projects/{id}/documents/{doc_id}` | `projects:delete` | Move to trash, 204 |

Shelf storage (`ProjectDocumentRow`): `stored_relpath` is a server-generated content address under `users/{user_id}/projects/` embedding both the `sha256` and the row's own `id`, so rows never share files and a re-upload after trash lands in a fresh namespace. There is no version history by design — no `mime`, `is_text`, or `version` columns.

- **Dedup**: upload responds 201 on create, 200 with `deduplicated: true` on a hash hit; the existing row keeps its name and provenance (first writer wins).
- **Provenance**: `source_thread_id` / `source_kind` (`upload` | `output`) / `source_name` record where a promoted thread file came from. The source is never moved — deleting the thread cannot affect the shelf copy.
- **Serving**: `download=false` serves inline only what a browser can render without executing script on the application origin — passive text, the converted-markdown companion when present, PDF, image, audio, video. Active content (HTML and any XML family type, including `+xml`/SVG) is always forced to an attachment regardless of the flag; the response carries `X-Content-Type-Options: nosniff`. `download=true` always attaches the immutable original bytes — the markdown companion is preview-only.
- **Integrity**: a row whose original bytes are missing or size-mismatched reports `content_missing: true` in listings and answers `409 content_missing` on read/attach. The original is the integrity anchor; the derived companion never substitutes for it.

Uploads share the thread upload size limit (`uploads._get_upload_limit`); oversized files answer 413, empty files answer 400.

## 5. Trash lifecycle

`backend/app/gateway/routers/trash.py` mounts `/api/trash` (tag `trash`). Trashing sets `trashed_at` and snapshots `{project_id, project_name}` into `trash_origin`; **every read query filters `trashed_at IS NULL`**, so trashed rows are invisible to the shelf index, the tools, and the listing APIs.

| Method & path | Permission | Notes |
| --- | --- | --- |
| `GET /api/trash/documents` | `projects:read` | Most recently trashed first; lazily triggers the retention sweep |
| `POST /api/trash/documents/{doc_id}/restore` | `projects:write` | Target defaults to the origin project when it still exists, is owned, and is active; body `project_id` overrides |
| `POST /api/trash/documents/{doc_id}/purge` | `projects:delete` | Bytes first, then the row; 204 |
| `POST /api/trash/purge` | `projects:delete` | Empty trash; age-independent by design |

Restore outcomes: `restored` (normal) or `merged` — when the target project already holds an active row with identical bytes, the trash row is discarded and the surviving active row is returned. Missing or size-mismatched content answers `409 content_missing` and leaves the row trashed. A foreign, missing, or archived restore target is the fail-closed 404.

**Rule**: purge carries no confirmation parameter — the "this cannot be undone" handshake is a UI contract, not a server-enforced one.

### Retention sweep

`run_trash_retention_sweep` (`deerflow/projects/trash.py`) purges rows past `projects.trash_retention_days` (default 30, range 1–3650) and reconciles storage against the rows: it stats each document's files and walks `projects/**` to catch external interference and orphaned staging, both behind a 24-hour guard so recent activity is never swept mid-flight.

Two triggers:

- **Startup** — the Gateway lifespan runs the sweep unconditionally for the shared store (`user_id=None`) with a bounded graceful-completion budget; overruns are cancelled after draining any started file reconciliation.
- **Lazy** — `GET /api/trash/documents` triggers it before listing. The expensive reconciliation half is throttled to once per user per 900 s (`_RECONCILIATION_MIN_INTERVAL_SECONDS`); expiry purging runs on every trigger. A sweep failure is logged and never blocks the listing.

Purge is bytes-first, then the row, inside a guarded per-row transaction. A filesystem failure other than already-absent content rolls the transaction back, keeps the trashed row, and answers 500 with a retryable message — the row stays purgeable.

## 6. Conversation-files view

`backend/app/gateway/routers/project_thread_files.py` mounts `GET /api/projects/{project_id}/thread-files` (`projects:read` + `threads:read`): a read-only aggregation that pages member threads (same non-archived ordering as §3; `thread_limit` default 20, max 50) and lists each thread's uploads and outputs (`file_limit` default 50, max 200). It keeps no storage of its own — entries disappear when their thread is deleted, which is the honest ownership statement. Per-thread file caps are reported per group (`groups[].truncated`) and OR-ed into the envelope's `truncated` — never a silent cut. This view is the discovery route for Save-to-project and never feeds the shelf, the index, or the tools.

## 7. Configuration

All knobs live under `projects:` in `config.yaml` (`backend/packages/harness/deerflow/config/projects_config.py`). A `model_validator` drops invalid YAML values back to defaults with a warning rather than failing startup; the `Field` bounds still apply to direct construction.

| Field | Default | Bounds | Effect |
| --- | --- | --- | --- |
| `instructions_max_bytes` | `8192` | 256–262144 | Hard UTF-8 byte cap, 422 at write time, never truncated |
| `shelf_index_max_entries` | `50` | 1–500 | Max entries in the per-run `<documents>` index |
| `shelf_index_max_bytes` | `4096` | 512–65536 | Byte budget for the same index (binds first; CJK-safe) |
| `trash_retention_days` | `30` | 1–3650 | Retention before the sweep purges trashed rows |

## Where to Go Next

- Run-start context injection and the `<project>` block → [ARCHITECTURE.md](ARCHITECTURE.md)
- The org-scoped enterprise sibling with roles and audit → [studiodesk.md](studiodesk.md)
- Router-level surface of `/api/projects*` and `/api/trash*` → [api-reference.md](api-reference.md)
- Source of truth: `backend/app/gateway/routers/projects.py`, `project_documents.py`, `project_thread_files.py`, `trash.py`; `backend/packages/harness/deerflow/persistence/projects/`, `backend/packages/harness/deerflow/projects/`
