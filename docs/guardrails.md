# Guardrails

DeerFlow's guardrails subsystem is a set of independent, default-off (or conservative-default) controls that run between the model and the outside world: a pre-execution allow/deny gate on every tool call, deterministic PII redaction of model-bound context, suppression of tool calls that arrive after a provider safety cutoff, and a read-before-write gate on file-modifying tools. Each has its own config section in `config.yaml` and its own middleware; none depends on another. Providers are pluggable by class path.

Related: [ARCHITECTURE.md](./ARCHITECTURE.md) (middleware chain position), [authorization.md](./authorization.md) (the separate pluggable-authorization subsystem, which reuses `GuardrailMiddleware` as its enforcement point), [knowledge.md](./knowledge.md). The commented examples in `config.example.yaml` (sections `guardrails`, `typesafe`) mirror everything below; they also point at `backend/docs/GUARDRAILS.md` for provider recipes.

## 1. GuardrailMiddleware

`GuardrailMiddleware` (`backend/packages/harness/deerflow/guardrails/middleware.py`) wraps every tool call (`wrap_tool_call` / `awrap_tool_call`) and evaluates it against a configured `GuardrailProvider` **before** the tool executes. The provider receives a `GuardrailRequest` built from the tool-call request and the LangGraph runtime context: tool name, full argument dict, bound tool object and its provenance, plus identity and correlation fields (`user_id`, `user_role`, `oauth_provider`, `oauth_id`, `channel_user_id`, `thread_id`, `run_id`, `tool_call_id`, `is_subagent`, `is_internal`, `authz_attributes`, `agent_id` — the configured `passport` — and a UTC timestamp).

Decisions:

- **Allow** — the handler runs normally.
- **Deny** — no tool executes. The model receives an error `ToolMessage`: `Guardrail denied: tool '<name>' was blocked (<reason_code>). Reason: <reason_text>. Choose an alternative approach.` so the agent can adapt mid-turn.
- **Provider error** — behavior follows `fail_closed`. `fail_closed: true` (the default) converts the exception into a deny with reason code `oap.evaluator_error`; `fail_closed: false` allows the call through and logs a warning. LangGraph control-flow signals (`GraphBubbleUp`: interrupt/pause/resume) are re-raised and never treated as provider errors.

**Rule**: `fail_closed` defaults to `true` — an unavailable guardrail blocks tool calls rather than bypassing policy.

Every decision also produces two records: an `AuthorizationOutcome` (decision, policy id/version, reason codes) stored in the run context keyed by `tool_call_id`, and a best-effort RunJournal audit entry (tag `middleware:guardrail`) carrying tool name, allow/deny, reason codes and messages (capped at 500 characters each), `fail_closed`, and whether the decision followed a provider error. Runtimes without a run journal — embedded and native-subagent execution — skip persistence; audit failures never change execution.

## 2. Builtin and external providers

The provider is selected by `guardrails.provider.use` (a class path) with provider-specific kwargs under `provider.config`. Shipped and documented options:

| Provider | Use path | Behavior |
|---|---|---|
| Allowlist | `deerflow.guardrails.builtin:AllowlistProvider` | Local allow/deny lists; no external dependencies |
| OAP passport | e.g. `aport_guardrails.providers.generic:OAPGuardrailProvider` | Any implementation of the Open Agent Passport (OAP) spec; passport ref set via `guardrails.passport` |
| Custom | any class path | Any object with `evaluate` / `aevaluate` taking a `GuardrailRequest` and returning a `GuardrailDecision` |
| TypeSafe | `deerflow.guardrails.typesafe:TypeSafeGuardrailProvider` | Network risk gate (Section 3) |

`AllowlistProvider` (`guardrails/builtin.py`) checks an optional allowlist and then a denylist. `allowed_tools: null` (absent) allows every tool; `allowed_tools: []` allows **nothing** — the constructor distinguishes the two deliberately so an explicitly empty allowlist cannot collapse into fail-open. `denied_tools` is checked after the allowlist; both decisions use reason code `oap.tool_not_allowed`. Its policy identity is `deerflow.guardrails.allowlist` version `1.0.0`.

**Rule**: an explicitly empty `allowed_tools` list denies every tool; only omitting the key allows all.

## 3. TypeSafe risk gate

The TypeSafe provider (option 4 in `config.example.yaml`) sends the tool name and the **full argument JSON** to `POST /v1/systemone` on the TypeSafe (Jev) service and denies the call when the returned risk probability reaches `threshold`. Provider config keys: `model` (default `jev-latest`; pin an exact version, e.g. `jev-1.13.0`, when decisions must stay traceable across releases), `threshold`, `tools` (which tools to probe), `allowed_tools`, `max_state_chars`, `api_key` / `api_key_env` / `base_url` / `timeout` / `deadline_seconds` / `max_attempts` / `retry_backoff` / `cache_size` / `cache_ttl_seconds` / `instructions` / `criteria`.

Two local validations apply before any network call: a tool not in `allowed_tools` is refused locally without building state (an empty list refuses every tool), and once argument text exceeds `max_state_chars` the call is denied locally — long heredocs and large `write_file` payloads never reach the service. Pointing `guardrails.provider` at TypeSafe **replaces** the allowlist provider: former allow semantics move into `allowed_tools`; deny rules belong to the authorization subsystem, not the guardrail.

The shared `typesafe:` config block supplies client defaults for every TypeSafe consumer (the guardrail gate today; memory pre-screening and signal classification later). Precedence is consumer `config` > `typesafe` block > built-in defaults; within one layer a literal `api_key` wins over that layer's `api_key_env` (`TYPESAFE_API_KEY` by default). Values are validated when the consumer is built, not on first call: `base_url` must be http(s) with no query, fragment, or embedded credentials; keys with surrounding whitespace or non-printable characters are rejected (a key from a mounted secret file may carry a trailing newline); numbers are validated strictly, so `max_attempts: 2` is accepted and `true` is rejected rather than read as `1`.

**Rule**: `tools: ["bash"]` is a smoke-test scope, not a production posture — work can move to an unprobed tool, an MCP tool, or a subagent; probe every tool that can perform the risky work.

## 4. PII redaction

`pii_redaction` (issue #3190) rewrites personally identifiable information **before it reaches the model**, in genuine user messages and remote-content tool results. It is default-off and requires a deployment-scoped `token_secret` (non-empty, at least 16 characters) whenever enabled — placeholders are keyed, value-derived 128-bit HMAC digests encoded over base-26 letters, so the same input always yields the same placeholder (preserving cross-message linkage within the deployment) but cannot be re-derived or brute-forced offline without the secret.

| Detector | Config key (default) | Covers |
|---|---|---|
| Email | `redact_email` (true) | Email addresses |
| API keys / bearer tokens | `redact_api_key` (true) | OpenAI `sk-`, AWS `AKIA`, GitHub `ghp_`/`github_pat_`, Slack `xox-`, Google `AIza` |
| Credit card | `redact_credit_card` (true) | Numbers passing the Luhn checksum |
| Phone | `redact_phone` (true) | International `+CC`, CN mobile, US-formatted |
| National ID | `redact_national_id` (true) | CN resident ID, CPF (with checksum), formatted CUIT/RFC |

Each detector can be toggled independently. The model never sees raw values for enabled detectors; the middleware sits in the model-bound path, not in stored history.

**Rule**: `pii_redaction.enabled=true` without a usable `token_secret` fails config validation — an unkeyed digest would be a publicly computable, globally linkable fingerprint of the raw values.

## 5. Safety finish reason

`safety_finish_reason` is **enabled by default**. Providers sometimes signal a safety-related termination — OpenAI's `finish_reason='content_filter'`, Anthropic refusals, Gemini `SAFETY`/`BLOCKLIST`/`PROHIBITED_CONTENT`/`SPII`/`RECITATION` — while still returning partial tool calls. `SafetyFinishReasonMiddleware` detects this on the model response and suppresses those tool calls so half-truncated arguments never execute. Detectors are loaded by class path (`deerflow.reflection.resolve_variable`, the same loader as `guardrails.provider`); the built-in detector set covers the three providers above, and a non-null `detectors` list fully replaces it. In the lead-agent chain this middleware runs near the end, after `TerminalResponse` and `ModelLengthFinishReason` and before `ask_clarification`.

**Rule**: a tool call that follows a provider safety cutoff never executes.

## 6. Read before write

`read_before_write` (issue #3857, **enabled by default**) is a deterministic version gate: `write_file` (append or overwrite of an existing file) and `str_replace` are blocked unless the file was read via `read_file` after its last modification. The agent must see the file's current state before changing it; the block clears once a fresh read is on record.

Blocked calls keep context cheap: when `elide_blocked_payloads` is true (default), the request copy of a blocked call's payload — `write_file` content, `str_replace` `old_str`/`new_str` — is replaced with a short placeholder for fields at least `elide_min_chars` characters long (default 2000, Python characters, not tokens). Only the model-bound request copy changes: stored message history, tool receipts, and the run journal keep the original arguments. Shorter payloads stay visible so the model can reuse them after re-reading; `0` elides every non-empty payload.

**Rule**: file modification requires a read of the current version first; a blocked call is dead weight and is elided from later model requests, never from history.

## 7. Configuration reference

All keys live in `config.yaml` (`config.example.yaml` documents each with the same defaults). Guardrails, PII redaction, and the other sections here are hot-reloaded with the rest of the per-run config on the next message.

| Section.Key | Default | Meaning |
|---|---|---|
| `guardrails.enabled` | `false` | Install `GuardrailMiddleware` |
| `guardrails.fail_closed` | `true` | Deny tool calls when the provider errors |
| `guardrails.passport` | `null` | OAP passport path or hosted agent ID, passed as `agent_id` |
| `guardrails.provider.use` | `null` | Provider class path |
| `guardrails.provider.config` | `{}` | Provider kwargs |
| `pii_redaction.enabled` | `false` | Enable PII redaction in model-bound context |
| `pii_redaction.redact_email` | `true` | Email detector |
| `pii_redaction.redact_api_key` | `true` | API-key/bearer-token detector |
| `pii_redaction.redact_credit_card` | `true` | Luhn-validated card detector |
| `pii_redaction.redact_phone` | `true` | Phone detector |
| `pii_redaction.redact_national_id` | `true` | National-ID detector |
| `pii_redaction.token_secret` | `null` | Required (non-empty, ≥16 chars) when enabled; HMAC key for placeholders |
| `safety_finish_reason.enabled` | `true` | Suppress tool calls after a safety termination |
| `safety_finish_reason.detectors` | `null` | `null` = built-in detector set; a list fully overrides it |
| `read_before_write.enabled` | `true` | Block writes to files not read at their current version |
| `read_before_write.elide_blocked_payloads` | `true` | Placeholder blocked-call payloads in model-bound requests |
| `read_before_write.elide_min_chars` | `2000` | Minimum payload length (chars) to elide; `0` = all non-empty |
| `typesafe.*` | see `config.example.yaml` | Shared client defaults (`api_key_env`, `base_url`, `model`, `timeout`, `deadline_seconds`, `max_attempts`, `retry_backoff`) |

TypeSafe provider-local keys (`model`, `threshold`, `tools`, `allowed_tools`, `max_state_chars`, cache and retry tuning, `instructions`, `criteria`) sit under `guardrails.provider.config` and override the shared block per consumer.
