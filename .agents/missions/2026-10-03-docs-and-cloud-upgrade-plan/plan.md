# Mission: docs-and-cloud-upgrade-plan

**Objective:** (1) Code-derived documentation for DeerFlow written in the existing docs' voice,
covering what the docs do not yet cover; (2) an exact refactoring + upgrade plan that turns this
harness into a multi-tenant cloud application offering research services to private-sector clients.

**Operator:** repo owner · **Value:** the repo becomes explainable from code alone, and the path
from "local research harness" to "billable cloud research service" is explicit, gated, and reversible.

**Success criteria:**
1. New docs exist under `docs/`, derived from actual code (file:line evidence), matching the voice of
   `docs/ARCHITECTURE.md` / `AGENTS.md` (tables, cross-links, contract language, no puffery).
2. `docs/plans/2026-10-03-cloud-research-services-upgrade-plan.md` exists: phased, every phase names
   code targets (file paths), verification gates, and rollback; covers tenancy, auth, billing,
   sandbox isolation, scaling, observability, compliance.
3. Every claim in both deliverables traces to code inspected in this session (scout evidence in
   `journal.md`); nothing is asserted from memory.
4. No existing file is modified except links added where a doc index expects them; the working tree's
   in-progress studiodesk changes are untouched.

**Constraints:** documentation-only + plan-only mission — no production code changes, no dependency
changes. Write only: `docs/**` new files, `.agents/missions/**`.

**Assumptions:** "in the voice of the existing docs" = the technical, table-heavy, contract-focused
style of `docs/ARCHITECTURE.md` and the `AGENTS.md` files. "Cloud application" = multi-tenant SaaS
style deployment, not just "same stack on a VM in the cloud."

**Budget:** ≤ 10 steps · ~90 min wall-clock · 4 subagent dispatches — hard stop at 2x overage.

## Steps

| # | Step | Owner | Depends on | Deliverable contract | Gate | Risk / rollback |
|---|------|-------|------------|----------------------|------|-----------------|
| 1 | Inventory: existing docs vs. code-covered topics; pick doc gap list | scout | — | gap list w/ evidence | gap list names ≥3 unwritten code topics | none (read-only) |
| 2 | Backend cloud-readiness recon: auth/authz, tenancy, sandbox, persistence, scaling | scout | — | findings doc w/ file:line | every finding has file:line | none (read-only) |
| 3 | Deploy/frontend recon: docker, nginx, helm, frontend auth, config surface | scout | — | findings doc w/ file:line | every finding has file:line | none (read-only) |
| 4 | Write code-derived documentation set | scribe | 1,2,3 | new files under docs/ | files exist; claims spot-checked against code | delete files |
| 5 | Write cloud research-services upgrade plan | architect | 2,3 | docs/plans/2026-10-03-...md | phases + gates + rollbacks present | delete file |
| 6 | Verify: cross-check claims vs. code; check voice consistency | reviewer | 4,5 | verification notes | spot-check pass | none |
| 7 | Deliver summary to operator | orchestrator | 6 | final message | links resolve | none |

## Out of scope
- Implementing any refactor from the plan; touching the uncommitted studiodesk work; editing
  README/AGENTS.md in place; CI changes.
