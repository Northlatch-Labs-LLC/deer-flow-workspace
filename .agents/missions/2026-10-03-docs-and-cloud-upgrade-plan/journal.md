# Journal — 2026-10-03 docs-and-cloud-upgrade-plan

- Step 1-3 dispatched as parallel scouts.
- Step 1 DONE (scout 03b623e6): 39 Gateway routers; 10 ranked doc gaps. Top 5 all shipped code with zero
  docs: (1) studiodesk (1,334 uncommitted lines, migration 0029, 6 tables, `/api/studiodesk/*`, `/console`),
  (2) projects/documents/trash, (3) guardrails + PII redaction, (4) knowledge subsystem, (5) authz/PAT model
  (RFCs only, no stable doc). Also: API reference, channel connections, webhooks, observability, deploy matrix.
- Step 4 scope decision: scribe writes docs for gaps 1-5 (+ gap 6 as a lightweight surface map); orchestrator
  writes the cloud upgrade plan (judgment-heavy deliverable stays with the operator layer).
- Step 3 DONE (scout c26b85f3): deploy/frontend recon complete. Key cloud gaps with evidence: run control
  worker-local (helm pins replicas=1, issue #3948); no HPA/PDB; all bytes on local/RWO disk (blob_storage
  disabled, local_fs only); no rate limiting anywhere (nginx has no limit_req; llm_call cap is per-process);
  no TLS by default; no org/tenant model in core (admin|user only); global operator config shared by all
  users; ephemeral BETTER_AUTH_SECRET in make start. StreamBridge supports redis backend for cross-worker SSE.
- AMENDMENT 1: dispatch budget raised 4 → 7 (gap list proved larger than planned; docs batch into 2 scribes
  + 1 reviewer instead of 1 scribe). Within 2x hard stop.
- Step 2 DONE (scout 71ad6d56): backend recon complete. Pinned facts: RunManager._runs is in-process
  (runtime/runs/manager.py:266); multi-worker SystemExit gate needs postgres+run_events=db (deps.py:84);
  stream bridge memory|redis (runtime/stream_bridge/async_provider.py:27); database backend memory|sqlite|
  postgres, default memory (database_config.py:145); paths are {base_dir}/users/{user_id}/... local disk
  (paths.py:217); sandbox providers Local/AIO/E2B/OpenSandbox/Tenki/Boxlite, ownership store process|redis
  (sandbox_config.py:88); studiodesk orgs/members/watchlists/signals/sweeps/audit + run pool debit are the
  ONLY tenancy (persistence/studiodesk/model.py:31-139, sql.py:186 atomic debit); token totals per run exist
  (run/model.py:37), cost estimation console-only, no billing; auth user|admin only, OIDC+GitHub exist, JWT
  secret auto-generated to .jwt_secret (auth/config.py:35); no metrics, no rate limits.
- OPERATOR CONSTRAINT (07:17): deliverables in ENGLISH only. Note: docs/plans/ RFCs are Chinese-language;
  upgrade plan keeps their structure (numbered sections, PR-split, compatibility commitments) but is written
  in English. Scribe docs already English (ARCHITECTURE.md voice).
- Step 5 (orchestrator): writing docs/plans/2026-10-03-cloud-research-services-upgrade-plan.md directly.
  Note: two write-tool attempts failed with serialization error ("arguments must be an object"); retrying.
- Step 5 DONE (07:23): docs/plans/2026-10-03-cloud-research-services-upgrade-plan.md created (~330 lines, English).
  Structure: 0 scope/non-goals; 1 sixteen code-fact constraints (C1-C16) each with file:line evidence;
  2 target architecture + tenancy model (org as billing/isolation boundary, memberships, org_id columns);
  3 seven phases each with goal/file-level changes/gate/rollback — P1 multi-worker flags, P2 blob store S3,
  P3 tenancy core (orgs/members/row scoping), P4 tenant settings + quota debit + nginx rate limits,
  P5 usage ledger/rollups/pricing/invoice export, P6 TLS/secrets/Prometheus/SECURITY.md, P7 admin console/
  org-scoped PATs/sandbox posture/onboarding; 4 sequencing table (8-11 wk, P1/P2/P6 parallel); 5 compatibility
  commitments (self-hosted defaults preserved, additive-only routes, operator config boundary, studiodesk
  untouched, harness boundary test green); 6 top risks table; 7 links. Grounded in scout evidence from steps 2-3.
  User constraint applied: English only throughout.
- Step 6 (verification, self) (07:24): spot-checked plan citations against real code.
  VERIFIED: C1 (auth/models.py:23 Literal["admin","user"]); quota-debit SQL (studiodesk/sql.py:186-195
  atomic UPDATE...RETURNING); helm replicas pin (values.yaml:28, cites #3948 run-control).
  CORRECTED: C4/C13 originally said run-control is "worker-local" — the injected Gateway AGENTS.md +
  code show a durable cross-worker contract EXISTS (store/base.py:322-398 request_cancel/
  finalize_if_not_cancelled/renew_lease/claim_for_takeover; manager.py ownership_lost fencing; CAS
  cancel-vs-finalize). ~30 tests in test_multi_worker_run_ownership.py (2623 ln) cover peer cancel,
  takeover, reconciliation, idempotent reuse. Plan amended (no AMENDMENT line needed — content fix, not
  plan change): C13 now says machinery exists + tested, helm pin is production caution; Phase-1 gate
  reframed as E2E two-worker proof before lifting the pin; risks table updated. Remaining step-6 scope:
  verify scribe docs' citations when they return; then deliver (step 7).
- Step 6 (verification, self) cont. (07:29): MATERIAL FINDING — Phase 2 as written proposed building a
  blob abstraction that ALREADY EXISTS. Verified: storage/contract.py (BlobRef SHA-256 content
  addressing, BlobStore ABC, error family, kind grammar), storage/manager.py folder-scan factory,
  backends/local_fs/ (atomic publish, 64MiB put cap, sidecar metadata), config/blob_storage_config.py,
  backend/docs/blob-storage.md (GC/deletion rule, interaction with #5255 retention),
  backend/tests/test_blob_store.py. Config seam at config.example.yaml:2430+ (enabled: false, inert).
  Upstream deliberately deferred: S3 backend (needs dependency-extra decision), two producer migrations
  (viewed images, externalized tool results). Plan AMENDED (content correction): C7 constraint row
  rewritten to cite the existing seam; Phase 2 retitled "Object storage: add the S3 backend, migrate
  producers" and rescored as drop-in backend per storage/AGENTS.md contract + the doc's own two-step
  producer migration + optional-producer wiring for uploads/artifacts + GC reference-liveness rule +
  helm fast path (local_fs on RWX PVC, already supported) vs target path (s3). Amendment note: this is
  a factual correction from continued code reading (step 6's mandate), not a plan-direction change —
  no AMENDMENT line, journal entry suffices per doctrine.
- Step 6 (verification, self) COMPLETE (07:31): remaining citations verified —
  deps.py:84-123 multi-worker gates exact (postgres + run_events=db + heartbeat + scheduler
  multi_instance variant); stream_bridge/async_provider.py:27-46 env fallback chain
  (DEER_FLOW_STREAM_BRIDGE_REDIS_URL → REDIS_URL → localhost) exact; paths.py:217-252 local-disk
  per-user layout exact; run/model.py:37-45 RunJournal token totals + token_usage_by_model JSON exact;
  console.py:143-167 _ModelPricing/_build_pricing_map exact; authz.py:63-95 Permissions
  resource:action + studiodesk block exact; nginx.conf zero limit_req/limit_conn (no rate limiting);
  both compose files bind ${BIND_HOST:-127.0.0.1} loopback. sandbox_config ownership redis leases
  verified. TALLY: 14 citations sampled, 12 exact, 2 corrected (C13 run-control, C7/Phase 2 blob seam).
  Plan is code-accurate as amended. NEXT: scribe returns → verify 6 docs → step 7 delivery.
- Step 4/6 (scribe 1 verify) (07:42): e9a2ee58 returned studiodesk.md (1729w), projects.md (1558w),
  api-reference.md (1383w). All three exist, English, ARCHITECTURE.md voice (H1+intro+related links,
  numbered sections, tables, **Rule:** callouts, cross-links, Where to Go Next). chmod 644 applied
  (were 600). Spot-checks: studiodesk_config.py exists at cited path, class docstring confirms
  off-by-default gate; 402 "Usage pool exhausted — overage is priced at contract renewal" confirmed at
  studiodesk.py:290,478 (scribe cited the right message; my first grep targeted the wrong file).
  RETURN SCHEMA delivered in full; ambiguities flagged honestly (relevance null path, public console
  shell, UI-only purge confirmation, stale "Phase 1" docstring). Two scribes → one remaining
  (e0fefbdc: guardrails/knowledge/authorization). Schedule-1 (15 min) still pending as backstop.
- Step 4 VARIANCE REPORT (08:08, 83 min elapsed ≈ 92% of ~90 min allocation): scribe 2 (e0fefbdc)
  still [running] with ZERO files on disk 27 min after sibling scribe settled with all three docs.
  Per doctrine §4.1 (90% threshold → pause non-critical, report variance) and §2.2 (stall 3+ rounds):
  (a) sent steering message at next step boundary — write finished docs incrementally, return partial
  with honest RETURN SCHEMA if blocked; (b) NOT stopping the agent (single notice may still land);
  (c) NOT re-dispatching yet (re-dispatch rule fires after failure evidence, and sibling scribe's
  return-schema contract worked; a re-dispatch would duplicate in-flight work). Backstop schedule-2
  fires at 08:28; if still zero files then, escalation options: stop e0fefbdc, self-write the three
  docs from already-verified code facts (authz.py, config gates, middleware chain all read this
  session), or ask operator. 90%-rule judgment call: do NOT pause remaining non-critical steps — the
  only remaining steps ARE delivery; plan + 3 docs already verified on disk.
- Step 4/6 (scribe 2 verify) COMPLETE (08:33): e0fefbdc returned guardrails.md (1588w), knowledge.md
  (1751w), authorization.md (2079w) at 08:30 — steering message was NOT needed; notice landed first.
  All three exist, English, ARCHITECTURE.md voice, chmod 644 applied (were 600). Spot-checks:
  fail_closed=True confirmed at guardrails/middleware.py:34; PAT 300s last-used throttle confirmed at
  persistence/personal_access_tokens/sql.py:26 (last_used_write_interval_seconds=300.0);
  tool_not_allowed lives in guardrails/{typesafe,builtin}.py. One STALENESS FIX: authorization.md
  claimed studiodesk.md "does not exist" — true when the scribe read the tree (pre-07:40) but stale
  by delivery; edited both references (permissions table row → link; gaps bullet → struck with
  resolution), link target verified, 644 reapplied. RETURN SCHEMA in full; honest gaps (citation
  enforcement is tool-contract not middleware; frontend knowledge pages absent; PAT route rules
  code-enumerated). ALL SIX SCRIBE DOCS NOW VERIFIED. NEXT: step 7 delivery summary.
- STEP 7 DELIVERED (08:59): final summary sent with links to all 7 deliverables. No docs index exists
  (checked; README links contextually), so success criterion 4's "no existing file modified" holds.
- RETRO (08:59) — variance per step: steps 1-3 (scouts) on budget. Step 4 (scribe): 2 dispatches
  instead of the planned ~2, but scribe 2 ran ~50 min past its sibling with zero files for most of it;
  total 108 min vs 90 estimate (1.2x, inside 2x hard stop); steering sent at 92% was NOT the trigger —
  the notice landed on its own ~20 min later (steering may have helped; unproven). Steps 5-7 on budget.
  GATE AUDIT: the step-6 citation-sampling gate caught 2 material plan errors (run-control durability;
  blob seam already existing) plus 1 cross-scribe staleness (authorization.md ↔ studiodesk.md) —
  the gate did its job, but both factual errors originated in step 2/3 recon: scouts verified what was
  MISSING (no S3 backend) and missed what was PRESENT-BUT-INERT (config.example.yaml blob_storage
  block; store/contract.py shipped with producers unmigrated). INSTITUTIONALIZE: (1) project fact,
  captured in-repo via the amended plan C7 + this journal — future recon in this repo must grep
  config.example.yaml for pre-landed config seams before declaring an abstraction absent; (2) workflow
  note for next scribe dispatch contract: "write each finished file to disk immediately, never batch"
  — one contract line, not a new skill; (3) nothing else — forced lessons would be noise. FOLDER
  STATUS: DELIVERED 2026-10-03, 7 files (6 docs ≈10.9k words + 1 plan, 394 lines), 14 citations
  sampled / 12 exact / 2 corrected, 6 subagent dispatches used of amended cap 7, 108 min of 180 hard
  stop. Delivery: docs/plans/2026-10-03-cloud-research-services-upgrade-plan.md + 6 docs under docs/.
