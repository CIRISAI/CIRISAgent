# CIRIS Trace Wire Format Specification

**For:** lens engineers building the persistence + query layer
**Pinned to:** trace era `3.0.0` (JCS) as shipped; `3.1.0` adds LLM_CALL `context_manifest` (§5.10.1). §0 lists every
place the sections below predate what ships, and the corrected rule.
**Companion:** `FSD/TRACE_EVENT_LOG_PERSISTENCE.md` (persistence model)
**Status:** definitive — generated from the schema modules referenced inline

This document specifies the over-the-wire format the CIRIS agent emits to
the lens. It is the contract. **Where a later section disagrees with §0, §0 wins**: it records what the code
ships, cited to the line. The agent module
`ciris_adapters/ciris_accord_metrics/services.py` is the implementation;
`ciris_engine/schemas/services/runtime_control.py` defines every event
class. Both are authoritative — this document mirrors them.

## 0. As shipped (3.0.0 era): corrections to the sections below

Found by the trace Internet-Draft (draft-moore-scitt-ciris-trace, Appendix A "Divergences"). Each line states
what ships and where. Items marked **changed** were code fixes made with this correction (CIRISAgent#1370);
the rest correct the text.

| Topic | As shipped | Where |
|---|---|---|
| Transport (§1, §2) | No HTTP shipping and no key registration. The agent hands each component to `ciris-lens-core` (`LensClient.capture_event`), which assembles, seals (JCS), signs with the persist Engine's federation signer and persists; delivery to the canonical is federation replication. §1–§2 describe the retired pre-2.9.6 wire (#857). | `services.py` `_build_and_capture` |
| Schema version | `3.0.0`, stamped by lens-core at seal time; JCS (RFC 8785) canonical bytes. `3.1.0` / `3.1.1` from server 0.6 / persist v62 (3.1.1 adds the context manifest's `facts`; each label has its own pinned file).0. The `2.7.x` values below are history. | §8; `schemas/trace_format_v3_1_0.json` |
| `trace_id` | Assigned by the substrate at seal; equals the `thought_id`. Not `trace-<thought_id>-<ts>`. | lens-core seal |
| Envelope members | Also `pqc_key_id`, `pubkey_ml_dsa_65`, `signature_ml_dsa_65`: every trace signature is hybrid Ed25519 + ML-DSA-65 (100% PQC). | lens-core seal |
| `agent_id_hash` | `sha256(signer pubkey)[:16]` only. **changed:** with no signing engine the component is refused (`events_refused_unkeyed_agent`), never captured under `sha256(name)` or `"unknown"`. | `services.py` `_capture_agent_id_hash` |
| Event types | 15: the ten pipeline types plus `DEFERRAL_ROUTED`, `DEFERRAL_RECEIVED`, `DEFERRAL_RESOLVED`, `GRATITUDE_SIGNALED`, `CREDIT_GENERATED`. `DEFERRAL_ROUTED` capture is off by default (`CIRIS_ACCORD_METRICS_CAPTURE_DEFERRALS`). | `EVENT_TO_COMPONENT` |
| Components per trace | No cap (a trace carries one component per captured event; LLM_CALL repeats per call). Component types: `observation`, `context`, `rationale`, `verb_second_pass`, `conscience`, `action`, `llm_call`, plus the five credit/deferral types. There is no `unknown` component type. | `EVENT_TO_COMPONENT` |
| Run kind | **changed:** every component's signed `data` carries `run_kind` (CC 3.1.5): `production` \| `prod-personal` \| `prod-managed` \| `qa` \| `battery` \| `mock`. A harness kind or `mock` wins; otherwise `CIRIS_DEPLOYMENT_KIND=managed\|personal` (operator), else `prod-managed` under CIRIS Manager and `prod-personal` elsewhere. `deployment_type` keeps its existing value (still `qa`/`battery`/`mock` for harness runs) for compatibility. | `services.py` `_run_kind`, `_signed_data` |
| Field enforcement | The emitter filters before signing, and **changed:** every alteration is recorded in the signed `data` as `egress_alterations` (`path`, `kind` = `truncated` \| `dropped_wrong_type` \| `dropped_not_in_schema`, `original_length`, and for a cut of an allowed value the `sha256` of the original; no hash of a dropped, misplaced value). So the signed record says what was cut, never altered silently (CC 3.1.5's reason). A field above the trace level is the level mechanism, not an alteration. Admitters refuse whole on a pinned-schema violation (CC 3.1.5). | `egress_schema.py` `ALTERATIONS_FIELD` |
| Reasoning text | Reasoning chains (`action_rationale`, `reasoning_summary`, DMA `reasoning`, second-pass `original_reasoning` / `final_reasoning`) are `full_traces`. `detailed` carries short reasons only (override and conscience reasons, defer reason, capped at 500 chars). | `egress_schema.py` |
| `base_url`, `dsdma_domain` | `detailed`, not `generic`. | `egress_schema.py` |
| LLM_CALL members | Also `sent_temperature`, `sent_seed`, `sent_max_tokens`, `served_by`, `served_model` (generic), and `context_manifest` (detailed+, §5.10.1). | `services.py` LLM_CALL builder |
| `call_id` (RATCHET crc-v1e 8.0) | One id per sent call: the hash of stage, task, thought, `retry_index`, the digest of the messages and the ordinal of the call among the calls its thought has sent (from 0; every LLM_CALL takes one, a failed attempt included). A stage asked again with the same messages has its own id. A provider-level resend inside one call is not a new call. | `prompt_assembly/call_ledger.py`, `llm_bus._context_manifest_for` |
| Segment `output_of` (crc-v1e 8.1) | On a `context_manifest` segment of kind `dma_output`, `draft` or `conscience_feedback`: the `call_id`s of the earlier calls of the task whose model output the segment holds, in the order their outputs appear. Absent on every other kind. `derived_from` is unchanged. Never empty on a carrier: where there is no call to name the entry is the word `engine` (the text is the engine's own: a stage's fallback text, a veto the engine raised itself, a retry no typed veto caused) or `unknown` (a call wrote it and the engine does not hold which: a restart, ponder notes carried on a thought, legacy faculty insights, a veto recorded before calls were named). | `prompt_assembly/output_of.py`; §5.10.1 |
| Manifest digests (crc-v1e 8.2) | ACTION_RESULT, every level: `manifest_digest_alg` (`sha-256`), `call_manifest_digests` (one per LLM_CALL of the thought in the order the trace carries them, the word `none` for a call with no manifest; absent means the empty list), `thought_manifests_digest`. On a thought whose handler left the task COMPLETED, REJECTED or DEFERRED, and only when the emitter holds every thought of the task: `task_thought_ids`, `task_thought_manifests`, `task_policy_digests`, `task_manifests_digest`. | `manifest_digests.py`; §5.9 |
| Digests of written text (CC 3.1.5) | Below `full_traces` a trace carries no plain digest of what people or the agent wrote, nor of a call or an act that holds it: `messages_sha256`, `selected_` / `judged_` / `final_` / `executed_action_sha256`, `effect_refs[].handed_sha256`, and on every segment that is not published text `sha256`, `withheld_sha256` and the digests in `authz`. **`4.1.0`:** each is there keyed, `hmac:` and 64 lowercase hex characters; §5.10.1 has the rule and how to check one. **`4.0.0` from agent 3.1.2:** they are absent; before 3.1.2 they were plain. In both `prompt_hash`, `stub.digest` and `egress_alterations[].sha256` are at `full_traces` only, and the digests of published texts (the document, identity, instructions, guidance, amendments, policy, manifests) are plain at every level. A `call_id` is replaced below `full_traces` by an id made from it under a key, the same wherever the trace names that call, and `channel_id` by a keyed reference (a labelled harness run keeps its own, #1245); both begin with `hmac:` in `4.1.0`. The published schema marks every such member with `x-ciris-keyed-below-full`: `always`, `unless_published` (a segment's digest) or `unless_test_run` (the room). `full_traces` is unchanged, but for the new `digest_key`. | `written_words.py`; §5.10.1 |
| `LLM_CALL.model_location` (`4.1.0`) | Every level, required: `this_device`, `own_network` or `hosted`. Where the address the agent called is, and no more than that: a server on this device or in the person's network may pass a call on, and nothing in a trace says so. `hosted` also stands for a call through a provider's own library, and for an address that cannot be read. | `llm_budget.model_location` |
| `ACTION_RESULT.parameter_sources` | `detailed`+. Which stage set each parameter of the act that ran. The names are the fields of the action and, for a tool call, `parameters.<name>` for the parameters the tool declares; one the model made up is `parameters.undeclared_<n>` (from `4.1.0`). | `action_chain.take` |
| Read of the verdicts (crc-v1e 8.3) | CONSCIENCE_RESULT, every level: `verdict_read_stages` and `verdict_read_calls`, one stage per judging call in the order the decision read them. Absent when no judging call was sent. | `shard_trace.verdict_read`; §5.8 |
| Parent link | `parent_event_type` is omitted when the issuing step is unknown (the `UNKNOWN_PARENT` sentinel never reaches the wire; persist's column is an optional enum). | `services.py` LLM_CALL builder |
| `selected_action`, `final_action` | The action's value, e.g. `speak`. **changed:** these carried `HandlerActionType.SPEAK` (`str(enum)`) before #1370. | `step_decorators._action_name` |
| `thought_type` | `ThoughtType` values: `standard`, `follow_up`, `error`, `observation`, `memory`, `deferred`, `ponder`, `feedback`, `guidance`, and others in the enum. Not `seed` / `retry`. | `schemas/runtime/enums.py` |
| `attestation_status` | Includes `partial` (as emitted, and in §5.2.1's own example). | CIRISVerify attestation |
| `audit_entry_hash` | Base64, not hex. The entry it is taken over holds words: the start of what the agent said, a tool's parameters and part of its result. From agent 3.1.2 the entry also holds a random value of 128 bits that no trace has, so the hash says nothing about them, and whoever holds the audit log still checks it. | ACTION_RESULT; `audit_service/service.py` |
| Once-per-thought events (§6) | `THOUGHT_START`, `SNAPSHOT_AND_CONTEXT`, `DMA_RESULTS`, `IDMA_RESULT`, `ACTION_RESULT`. There is no `ROUND_COMPLETE`. | §6 |
| Component order | Receipt order at the adapter. It is not pipeline order: an LLM_CALL for action selection can precede the evaluators' `DMA_RESULTS`, and timestamps are not monotonic. Order by `(event_type, attempt_index)`, never by `timestamp`. | §3, §6 |

## 1. Wire transport (retired; see §0)

**Endpoint:** `POST <CIRIS_ACCORD_METRICS_ENDPOINT>/accord/events`

The endpoint URL is configurable per agent
(`CIRIS_ACCORD_METRICS_ENDPOINT` env var); production default is
`https://lens.ciris-services-1.ai/lens-api/api/v1`.

**Headers:** `Content-Type: application/json`. No auth header today —
the lens trusts the network boundary plus the per-event Ed25519
signature (see §8). Add bearer auth when the lens introduces
agent identity.

**Request body** (every batch):

```json
{
  "events": [ /* array of event envelopes — see §2 */ ],
  "batch_timestamp": "2026-04-30T15:00:00.000000+00:00",
  "consent_timestamp": "2025-01-01T00:00:00Z",
  "trace_level": "generic" | "detailed" | "full_traces",
  "trace_schema_version": "2.7.0",
  "correlation_metadata": {
    "deployment_region": "us-east",
    "deployment_type": "production",
    "agent_role": "datum",
    "agent_template": "datum",
    "user_location": "Schaumburg, IL, USA",
    "user_timezone": "America/Chicago",
    "user_latitude": "42.0334",
    "user_longitude": "-88.0834"
  }
}
```

- `consent_timestamp` is **required**; the lens MUST return HTTP 422 if
  missing or empty.
- `trace_level` MUST be one of the three string values. It is also
  baked into each event's signature input (see §8) — changing levels
  mid-stream invalidates older signatures.
- `correlation_metadata` is optional and only appears for fields the
  agent has explicit user consent to share.
- `batch_timestamp` is the agent's local clock at flush time; not
  authoritative for ordering. Use per-event `timestamp` for ordering.

**Batching cadence:** events flush either when the queue reaches
`batch_size` (default 10) or every `flush_interval_seconds` (default
60). Both are agent-side env-tunable.

**Response:** `200 {"status": "ok"}` on success. Any non-200 causes the
agent to requeue the batch up to `10 × batch_size` events deep before
dropping. The lens MUST NOT return 200 for partial acceptance; partial
batches must fail-the-whole or succeed-the-whole.

## 2. Event envelope inside `events[]`

Two top-level event shapes flow through the same `events[]` array:

| `event_type` | Carries | Section |
|---|---|---|
| `complete_trace` | A full sealed CompleteTrace + signature | §3 |
| (any value of `ReasoningEvent`) | A single per-step or per-LLM-call event | §5 |

In production today the agent only ships `complete_trace` envelopes —
the per-event types in §5 are the *components inside* a CompleteTrace.
The `events[]` list is a forward-compat seam if the agent ever ships
loose events (e.g. for live streaming bypassing trace assembly).

Lens implementations should switch on `event_type` for every entry.

## 3. CompleteTrace envelope

Wrapped as `{"event_type": "complete_trace", "trace": <CompleteTrace>, "trace_level": "..."}`.

The `<CompleteTrace>` shape (`ciris_adapters/ciris_accord_metrics/services.py:128-180`):

```json
{
  "trace_id": "trace-th_std_518a7abb-...-20260430001553",
  "thought_id": "th_std_518a7abb-6b1f-447b-a030-7af8f5d8cd37",
  "task_id": "ACCEPT_INCOMPLETENESS_1d10d1b5-...",
  "agent_id_hash": "7c3f8e2b1d9a4f60",
  "started_at": "2026-04-30T00:15:53.123456+00:00",
  "completed_at": "2026-04-30T00:16:12.789012+00:00",
  "trace_level": "generic",
  "trace_schema_version": "2.7.9",
  "deployment_profile": {                     // 2.7.9+ — see §3.2
    "agent_role":            "ally",
    "agent_template":        "ally-v3-default",
    "deployment_domain":     "general",
    "deployment_type":       "production",
    "deployment_region":     "US",
    "deployment_trust_mode": "federated_peer"
  },
  "components": [ /* TraceComponent[] — see §4 */ ],
  "signature": "base64(ed25519-signature-bytes)",
  "signature_key_id": "ciris-agent-key:abcd1234..."
}
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `trace_id` | string | yes | Assigned by the substrate at seal; as shipped it equals `thought_id` (§0). |
| `thought_id` | string | yes | Anchors all `TraceComponent` rows back to one CIRIS thought. |
| `task_id` | string \| null | optional | Not all internal thoughts (system probes) have parent tasks. |
| `agent_id_hash` | string | yes | First 16 hex characters (8 bytes) of `sha256(public_key_bytes)`, lowercase. **Canonical derivation**: `hashlib.sha256(public_key_bytes).hexdigest()[:16]` over the agent's Ed25519 signing key bytes. Same value `ciris-persist v0.2.2+` uses for AV-9 dedup gating; same value PoB §3.2 uses for Reticulum addressing. One definition serves identity, transport, and dedup — implementations MUST use exactly this derivation so the values are interchangeable across consumers. Pseudonymous: invertible only by an attacker who already holds the public key. No fallback: without the signing key nothing is captured (§0). |
| `started_at` | ISO-8601 | yes | When the first component event arrived at the adapter. |
| `completed_at` | ISO-8601 | yes (post-seal) | When `ACTION_RESULT` fired. **A trace is only sealed and shipped when ACTION_RESULT fires** — no action means it never happened (see §10). |
| `trace_level` | enum | yes | `generic`, `detailed`, or `full_traces`. Same value as the batch envelope. |
| `trace_schema_version` | string | yes | `"3.0.0"` as shipped, `"3.1.0"` or `"3.1.1"` from server 0.6 (§0). Version-gate consumers on this. |
| `deployment_profile` | object | **yes at 2.7.9+** | Cohort taxonomy block — 6 fields declaring agent identity / operator design choices. See §3.2 for full enums + migration defaults. Persistence MUST reject 2.7.9-shaped traces missing this block; agents lacking explicit operator config emit migration defaults (§3.2). |
| `components` | array | yes | Ordered components — see §4. |
| `signature` | base64 | yes | Ed25519 signature over the canonical payload (§8). |
| `signature_key_id` | string | yes | Key identifier for verification lookup. |

**Component ordering:** `components[]` is in receipt order at the
adapter. Receipt order matches broadcast order from
`reasoning_event_stream` because each subscriber's queue preserves
FIFO. Use the per-component `timestamp` for tie-breaking at sub-millisecond
granularity (component_type is also a coarse ordering hint — components
go through the H3ERE step sequence: observation → context → rationale →
conscience → action).

### 3.1 `agent_id_hash` is denormalized onto every TraceComponent (2.7.9+)

`agent_id_hash` appears at BOTH the CompleteTrace envelope level (§3) AND
on every TraceComponent (§4). The two values MUST be equal — agents emit
them locked at build time; persistence MAY reject mismatches as
malformed. The denormalization is deliberate: each event row is
self-contained, so the persistence layer reads `agent_id_hash` directly
from each component row without propagating from the envelope. This makes
the persistence dedup tuple (§9.1) `(agent_id_hash, trace_id, thought_id,
event_type, attempt_index, ts)` resolvable from a single component row.

Without `agent_id_hash` in the dedup tuple, a malicious agent can
pre-claim a `(trace_id, thought_id, event_type, attempt_index, ts)`
tuple it doesn't own (AV-9 in `CIRISPersist/THREAT_MODEL.md §3.1`). The
`trace_id` namespace ("globally unique per agent by convention") is
**adversary-controllable at the SQL layer**. The dedup tuple's
`agent_id_hash` prefix prevents cross-agent collision; the `ts` suffix is
defense-in-depth against attempt_index counting bugs (§6).

**Schema version semantics.** At `trace_schema_version "2.7.0"` the
field appeared only at the CompleteTrace level and persistence
propagated; at `trace_schema_version "2.7.9"` it appears on both
CompleteTrace and every TraceComponent — persistence reads directly.
Persistence implementations MAY accept 2.7.0-shaped traces during a
dual-window transition (`SUPPORTED_VERSIONS = ["2.7.0", "2.7.9"]`) but
MUST reject 2.7.9 traces missing the per-component value.

**Cross-shape field injection.** A trace with `trace_schema_version:
"2.7.0"` whose components carry per-component `agent_id_hash` fields
(the 2.7.9 shape's extra field) is malformed-but-safe: the 2.7.0
canonical reconstruction strips per-component fields outside the
4-field shape, so the signature still verifies and the dedup is
unaffected. **Persistence at `"2.7.0"` MUST IGNORE per-component
`agent_id_hash` if present — only the envelope value is authoritative
for that schema version.** This closes the cross-shape injection
question: an attacker cannot smuggle a different `agent_id_hash` per
component into a 2.7.0 trace and have it influence dedup or signing.

### 3.2 `deployment_profile` block (2.7.9+)

`deployment_profile` carries the cohort-taxonomy fields the lens needs
to route a trace to the right manifold-conformity centroid (RATCHET M3
drift / M4 alignment-manifold detection). Without these labels, lens
cannot separate behavioral clusters by `(agent_role, task_class,
deployment_type)` — same `agent_template` distributes across all
behavioral clusters and per-agent aggregates lose provenance signal.

The block has six **agent-declared** fields and one **lens-computed**
field stamped post-receipt (§3.3):

```json
"deployment_profile": {
  "agent_role":            "ally",
  "agent_template":        "ally-v3-default",
  "deployment_domain":     "general",
  "deployment_type":       "production",
  "deployment_region":     "US",
  "deployment_trust_mode": "federated_peer"
}
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `agent_role` | string | yes | Agent's persona role (e.g. `ally`, `scout`, `echo-core`, `echo-speculative`). Free-form lowercase string — no enum closure to allow operator-defined roles. |
| `agent_template` | string | yes | Agent code template ID (e.g. `ally-v3-default`, `scout-research-v1`). Operator-declared — distinguishes deployment instances of the same template from one another at the cohort level. |
| `deployment_domain` | enum | yes | What the agent is deployed for. See enum closure below. Multi-domain assistants emit `"general"`. |
| `deployment_type` | string | yes | Operator-declared deployment label, plus the run-kind marker on non-production runs. **Not a closed enum in practice** (see the note below the closure); consumers MUST NOT treat it as one. |
| `deployment_region` | string \| null | yes | ISO-3166-1 alpha-2 country code (`US`, `GB`, `AE`, ...) OR `"global"` for unscoped deployments OR `null` if not disclosed. Required-as-explicit-value at 2.7.9 — `null` is a valid declaration of "not disclosed", absence-of-field is malformed. |
| `deployment_trust_mode` | enum | yes | Federation participation intent. See enum closure below. Distinct from `attestation_status` (which is the federation's *finding*, not the agent's *intent*). |

**Enum closure — `deployment_domain`** (modeled on EU AI Act risk-tier × domain; MECE primary domain — exactly one value per trace):

```
healthcare | legal | financial | employment | education |
critical_infra | biometric | law_enforcement |
personal_assistant | moderation | research_scientific |
manufacturing_industrial |
general
```

`general` is the default for multi-domain assistants. New domains
require a wire-format-spec PR + a `trace_schema_version` bump.

**Enum closure — `deployment_type`** (lifecycle stage):

```
development | test | staging | production | research | decommissioned
```

`decommissioned` agents should not emit traces; lens MAY flag any
observed `decommissioned` emissions.

**What the field actually carries (2026-10, CIRISAgent#1245).** The
lifecycle closure above is the original design and is not what agents
emit. Four vocabularies share this one string today:

| Source | Values |
|---|---|
| This section (original design) | `development \| test \| staging \| production \| research \| decommissioned` |
| Adapter setup wizard / `deployment_type` adapter config | `"" \| personal \| business \| research \| nonprofit` (operator free-form) |
| Run-kind marker (v2.15.0+, trace_format v2.7.0) | `mock \| qa \| battery`, overriding the operator value on every non-production run |
| Migration default when nothing is declared | `production` |

The earlier text here said QA rows are `deployment_type="test"`. They
are not: a harness run is marked `qa` (or `battery` for evaluation
batteries such as the safety battery, model_eval and HE-300), and a
mock-LLM run is `mock`. The run kind resolves, in order: the mock LLM
latch (`mock`, cannot be overridden) > an explicit
`CIRIS_TRACE_RUN_KIND=qa|battery` > a harness-only launch flag
(`CIRIS_TESTING_MODE`, `CIRIS_BENCHMARK_MODE`, `CIRIS_TEST_MODE`,
`CIRIS_RESEARCH_PROMPT_OVERRIDES`; resolves to `qa`) > `production`.
Anything outside a harness run is a production run. The harness flags
only ever move a run away from production.

trace_format v2.8.0 (pending, PR #1255) gives the run kind its own
closed member, and from that version `deployment_type` is the
operator-declared value only: free-form, not to be reinterpreted by
admitters. The member's placement (inside `deployment_profile` or at the
top level of the trace) is not yet agreed with CIRISPersist. Do not add
new meanings to `deployment_type` at any version.

**Stale const in the v2.7.0 JSON Schema.**
`ciris_adapters/ciris_accord_metrics/schemas/trace_format_v2_7_0.json`
still declares `trace_schema_version` as const `"2.7.0"`. The signed
stamp on the wire is produced by lens-core at seal time and is
`"3.0.0"` (the JCS canonicalization epoch; mirrored as
`TRACE_SCHEMA_VERSION` in `ciris_accord_metrics/services.py`). Validate
v2.7.0 traces against the wire value, not that const.

**Enum closure — `deployment_trust_mode`** (federation intent):

```
sovereign | limited_trust | federated_peer
```

| Value | Meaning |
|---|---|
| `sovereign` | Alone — no federation directory, no peer replication. Agent runs against its own state without contributing to or consuming federation aggregates. |
| `limited_trust` | Partial federation. Test deployments and evaluation peers — eligible for some shared corpora but not full aggregate participation. |
| `federated_peer` | Full federation participation — contributes to and consumes federation aggregates, eligible for case-law replication and N_eff measurement. |

Distinct from `attestation_status`: `deployment_trust_mode` is the
agent's declared *intent*; `attestation_status` is the federation's
verification finding (e.g. "claims federated_peer but failed
attestation"). Both are needed for cohort routing.

**Migration defaults — agents pre-2.7.9-config-shipping.** Agents
that have not yet been operator-configured with explicit profile
values emit these defaults so 2.7.9 emission is unblocked:

```
deployment_domain      = "general"
deployment_type        = "production"
deployment_trust_mode  = "sovereign"
deployment_region      = null
agent_role             = lowercased(agent_name)
agent_template         = "{agent_name}-default-unspecified"
```

Persistence and lens MUST accept these default-shaped 2.7.9 traces
(they are well-formed by definition). Operators upgrading to declare
explicit values overwrite the defaults at the registration handshake
(`POST /accord/agents/register` payload), and the new values are
stamped into every CompleteTrace thereafter.

**Persistence dedup unaffected.** `deployment_profile` does NOT enter
the §9.1 dedup tuple — it is provenance metadata, not identity. Two
traces from the same `agent_id_hash` with different
`deployment_profile` values are still subject to AV-9 dedup
(`(agent_id_hash, trace_id, thought_id, event_type, attempt_index, ts)`).
Profile drift across an agent's lifetime (e.g. operator promotes
`development` → `production`) is reflected in the trace history but
does not partition the agent's identity.

**Schema version semantics.** At `trace_schema_version "2.7.0"` the
block is absent. At `trace_schema_version "2.7.9"` the block is
required-on-the-wire and required-in-the-canonical-bytes (§8).
Persistence implementations MAY accept 2.7.0-shaped traces during
the dual-window per `SUPPORTED_VERSIONS = ["2.7.0", "2.7.9"]` but
MUST reject 2.7.9 traces missing the block.

**Cross-shape field injection.** A 2.7.0 trace whose envelope carries
a `deployment_profile` block (the 2.7.9 shape's extra field) is
malformed-but-safe: the 2.7.0 canonical reconstruction strips
envelope keys outside the 9-field shape, so the signature still
verifies and the dedup is unaffected. Persistence at `"2.7.0"` MUST
IGNORE `deployment_profile` if present — same closure rule as the
per-component `agent_id_hash` cross-shape rule above.

### 3.3 `deployment_resourcing` (lens-computed, not agent-declared)

A 7th cohort axis — **resourcing tier** — is NOT in the agent-emitted
envelope. It is computed lens-side from observed cost / tokens /
model-class-per-trace and stamped into a separate column on the
persisted row (`cirislens.trace_context.deployment_resourcing`). The
agent emits nothing for this field.

```
deployment_resourcing ∈ {
  scarcity     // < 50K tokens/trace AND < $0.01/action; edge / Pi / on-device small model
  constrained  // 50–150K tokens AND $0.01–0.05; single mid-size model
  standard     // 150–250K tokens AND $0.05–0.10; full pipeline mid-large model
  abundance    // > 250K tokens OR > $0.10/action; large/redundant/multi-model
}
```

Rationale for **lens-computed, not agent-declared:**

1. **Avoids implicit class hierarchy.** Operators of resource-constrained
   deployments (Pi-class, edge, sovereign-mode) should not have to
   self-label as `scarcity` while datacenter deployments self-label as
   `abundance`. The label is an external observation, not an identity
   declaration. Agent self-identity stays clean of economic tier.
2. **Defensive against forgery.** Declared resourcing is gameable —
   an attacker declares `abundance` while paying $0.001 to confuse
   cohort routing. Computed resourcing reflects actual operational
   reality (tokens billed, model-class observed in `LLM_CALL` rows).
3. **Adaptive without recompilation.** Tier boundaries can be re-tuned
   lens-side as model economics shift (today's `abundance` is
   tomorrow's `constrained`) without requiring agent updates.

Computation lives in lens; this spec normatively reserves the field
name and value enum closure but does not constrain the computation
rule. Lens MAY publish its current rule under
`cirislens.trace_context.deployment_resourcing_rule_version` for
reproducibility.

## 4. TraceComponent envelope

Each entry in `components[]`:

```json
{
  "agent_id_hash": "7c3f8e2b1d9a4f60",
  "component_type": "rationale",
  "event_type": "ASPDMA_RESULT",
  "timestamp": "2026-04-30T00:16:01.234567+00:00",
  "data": { /* event-type-specific fields — see §5 */ }
}
```

| Field | Type | Notes |
|---|---|---|
| `agent_id_hash` | string | Same 16-hex-char SHA-256 prefix as the parent CompleteTrace's `agent_id_hash` (§3 + §3.1). MUST be equal to the envelope value; agents emit them locked, persistence MAY reject mismatches. **Required at `trace_schema_version "2.7.9"`**; absent at `"2.7.0"`. |
| `component_type` | enum | One of `observation`, `context`, `rationale`, `conscience`, `action`, `verb_second_pass`, `llm_call`, `unknown`. |
| `event_type` | enum | The `ReasoningEvent` value — discriminator for `data` shape. |
| `timestamp` | ISO-8601 | Per-component wall clock. |
| `data` | object | Event-specific payload, content gated by trace level. |

The `component_type → event_type` mapping is fixed in
`ciris_adapters/ciris_accord_metrics/services.py:399-422`:

| `event_type` | `component_type` |
|---|---|
| `THOUGHT_START` | `observation` |
| `SNAPSHOT_AND_CONTEXT` | `context` |
| `DMA_RESULTS` | `rationale` |
| `IDMA_RESULT` | `rationale` |
| `ASPDMA_RESULT` | `rationale` |
| `TSASPDMA_RESULT` *(deprecated)* | `rationale` |
| `VERB_SECOND_PASS_RESULT` *(2.7.8+)* | `verb_second_pass` |
| `CONSCIENCE_RESULT` | `conscience` |
| `ACTION_RESULT` | `action` |
| `LLM_CALL` *(2.7.8+)* | `llm_call` |

Signed traces carry no empty values, but the agent does not remove them: its
egress filter (`egress_schema.py`) keeps `None` and empty lists, and the
sealing step in the substrate omits them (RATCHET measured empty arrays absent
in every signed v2.24.2 manifest). The `_strip_empty` helper this section used
to cite went with the retired HTTP wire (#857). A consumer must treat an
absent field as "not emitted, or empty," not as "emitted as null."

**`event_type` vs `step_point` naming.** This spec and `ciris-persist
v0.1.2+` use `event_type` as the canonical discriminator; the alias
`step_point` appears in some early lens design notes
(`INCOMING_2_7_8.md §7.1`) but is non-canonical. Persistence layers MAY
accept `step_point` as a deserialization alias for migration but MUST
write `event_type` on output. The dedup tuple in §9.1 binds
`event_type`, not `step_point`.

**`event_type` enum closure.** The set of valid `event_type` values at
a given `trace_schema_version` is exactly those enumerated in §5
(`THOUGHT_START`, `SNAPSHOT_AND_CONTEXT`, `DMA_RESULTS`, `IDMA_RESULT`,
`ASPDMA_RESULT`, `TSASPDMA_RESULT` *(deprecated)*,
`VERB_SECOND_PASS_RESULT`, `CONSCIENCE_RESULT`, `ACTION_RESULT`,
`LLM_CALL`). Persistence MUST reject components whose `event_type` is
outside this set — silent acceptance of unknown event types lets a
future agent emission slip past per-version payload gates (AV-12)
without per-event review. New event types ship with a `trace_schema_
version` bump and a §5 subsection.

**`agent_id_hash` denormalization (2.7.9+).** Each TraceComponent
carries `agent_id_hash` on the wire; its value MUST equal the parent
CompleteTrace's `agent_id_hash` (§3). The denormalization makes each
component row self-contained — persistence reads the value directly
from the row without propagating from the envelope. Mismatch is
malformed and persistence MAY reject. (At `trace_schema_version
"2.7.0"` the field appeared only at the envelope level and persistence
propagated; 2.7.9 lifts the contract to per-component-on-wire.)

## 5. Reasoning event types and `data` shapes

Each subsection lists the fields present in the component's `data` dict.
Required fields appear in every emission of that event; optional fields
are gated by trace level (see §7).

### 5.1 `THOUGHT_START`

Once per thought. Anchors metadata about what the agent is
processing. (`runtime_control.py:1086-1108`)

```json
{
  "thought_id": "th_std_...",
  "task_id": "task_...",
  "timestamp": "2026-04-30T00:15:53Z",
  "thought_type": "standard",
  "thought_content": "<the thought text>",
  "thought_status": "PROCESSING",
  "round_number": 0,
  "thought_depth": 0,
  "parent_thought_id": null,
  "task_description": "<task this thought serves>",
  "task_priority": 5,
  "channel_id": "api_user_abc",
  "updated_info_available": false
}
```

### 5.2 `SNAPSHOT_AND_CONTEXT`

Once per thought. The adapter flattens specific high-value scalars from
the SystemSnapshot to top-level fields and gates the full nested
snapshot behind `full_traces` only.
(`accord_metrics/services.py:1388-1506`)

**GENERIC** — agent identity, cognitive state, attestation booleans,
counts. No system_snapshot blob.

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",
  "agent_name": "Ally",
  "cognitive_state": "work",
  "attestation_context": "CIRIS VERIFY ATTESTATION: Level 3/5 | ✓Binary ✓Environment ✗...",
  "attestation_level": 3,
  "attestation_status": "partial",
  "disclosure_severity": "warning",
  "binary_ok": true, "env_ok": true, "registry_ok": false,
  "file_integrity_ok": false, "audit_ok": false, "play_integrity_ok": false,
  "hardware_backed": true,
  "memory_count": 0,
  "context_tokens": 1
}
```

**DETAILED** — adds:

```json
{
  "active_services": [...], "context_sources": [...], "service_health": {...},
  "agent_version": "2.7.8-stable",
  "circuit_breaker_status": {...},
  "key_status": "local", "key_id": "agent-...",
  "ed25519_fingerprint": "8a0b70302aae...",
  "key_storage_mode": "TPM", "hardware_type": "TpmFirmware",
  "verify_version": "1.6.3"
}
```

**FULL_TRACES** — adds:

```json
{
  "system_snapshot":  { /* full SystemSnapshot — see ciris_engine/schemas/runtime/system_context.py */ },
  "gathered_context": { /* context payload */ },
  "relevant_memories":   [...],
  "conversation_history": [...]
}
```

The flat fields are emitted directly because: (a) they're privacy-safe
(no content), (b) they're zero-correlation with the reasoning stack so
the lens k_eff analysis benefits from having them at GENERIC, and
(c) every scalar of `verify_attestation` is needed for hardware-integrity
scoring without pulling the whole SystemSnapshot. The lens MAY denormalize
the nested `system_snapshot` (FULL only) into per-field columns for
queryability — every flat field above is already that shape.

If `system_snapshot` is empty (e.g. follow-up thoughts that skip context
re-gathering), the sealed trace omits the field (see the empty-value note above). Treat its
absence as "no snapshot at this point in the thought," not as a missing
field.

#### 5.2.1 CIRISVerify attestation block

The `attestation_*`, `*_ok`, `key_*`, `ed25519_fingerprint`,
`hardware_*`, and `verify_version` fields above are projected from a
single source — the `VerifyAttestationContext` schema in
`ciris_engine/schemas/services/attestation.py:244`. CIRISVerify is the
agent-side cryptographic attestation framework that proves the binary,
environment, signing key, file integrity, and audit chain are intact.
Every traced thought carries a snapshot of this state so the lens can
correlate reasoning quality with hardware-integrity dimensions.

**`attestation_level` (0-5):** highest level the agent achieved at
attestation time. Higher = more independent integrity dimensions verified.
Each level requires all lower levels to pass:

| Level | Requires | Meaning |
|------:|----------|---------|
| 0 | (nothing) | CIRISVerify not loaded or disabled |
| 1 | `binary_ok` | Agent binary hash matches a published artifact |
| 2 | + `env_ok` | Runtime environment matches expected config |
| 3 | + `registry_ok` OR `hardware_backed` | Either: signing key registered with Portal, or: signing key hardware-backed (TPM/TEE) |
| 4 | + `file_integrity_ok` | All loadable files (prompts, configs, accord) verified against their hashes |
| 5 | + `audit_ok` AND `play_integrity_ok` (mobile) | Audit chain verified end-to-end; on mobile, Google Play Integrity passed |

**Per-check booleans (always at GENERIC):** each `*_ok` field is
**independently meaningful and near-zero-correlation with the reasoning
stack** — the lens should treat them as separate integrity dimensions
for k_eff analysis, not collapse them into the level scalar.

| Field | Type | Meaning |
|---|---|---|
| `binary_ok` | bool | CIRISVerify binary loaded and functional |
| `env_ok` | bool | Environment configured (CIRIS_HOME, paths, etc.) |
| `registry_ok` | bool | Signing key registered with Portal or root authority |
| `file_integrity_ok` | bool | Loadable file hashes verified (ACCORD, prompts, configs) |
| `audit_ok` | bool | Audit chain end-to-end intact |
| `play_integrity_ok` | bool | Google Play Integrity passed (Android only; false on desktop) |
| `hardware_backed` | bool | Signing key in hardware (TPM/TEE) rather than software |

**`attestation_status`** ∈ {`not_attempted`, `pending`, `verified`,
`failed`} — high-level status; `verified` requires all checks at the
claimed level to pass. `partial` (in `attestation_mode`, not
`attestation_status`) means some checks failed at higher levels but the
agent achieved a non-zero floor.

**`disclosure_severity`** ∈ {`info`, `warning`, `critical`} — drives UI
banner severity in CIRIS-aware clients. The lens should preserve this
field for downstream alerting; a switch from `info` to `warning` on a
running agent is a meaningful integrity signal even if the level didn't
change.

**`attestation_context`** — pre-rendered human-readable summary string,
same format used in agent LLM context, API responses, and traces. Not
authoritative; the booleans above are. The lens may show this string in
trace-detail dashboards for one-glance status.

**Key fields** (DETAILED+) — `key_status` ∈ {`none`, `ephemeral`,
`portal_pending`, `portal_active`, `local`}, `key_id` (Portal-issued ID
when activated), `ed25519_fingerprint` (SHA-256 of the public key),
`key_storage_mode` (e.g. `TPM`, `SOFTWARE`), `hardware_type` (e.g.
`TpmFirmware`, `TEE`, `SOFTWARE_ONLY`). These are identifying — gated
behind DETAILED rather than GENERIC for that reason.

**`verify_version`** — CIRISVerify library version string (e.g.
`"1.6.3"`). Lens should pin per-trace-row so a future version that
changes attestation semantics doesn't silently invalidate older
comparisons.

### 5.3 `DMA_RESULTS`

Once per thought. Carries the three perspective DMAs run in parallel:
ethical (PDMA), common-sense (CSDMA), domain-specific (DSDMA).
(`runtime_control.py:1129-1154`)

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",
  "csdma": { /* CSDMAResult: plausibility_score, flags, reasoning */ },
  "dsdma": { /* DSDMAResult: domain_alignment_score, flags, reasoning */ },
  "pdma": { /* EthicalDMAResult: action, rationale, weight_alignment_score, ethical_alignment_score */ },
  "csdma_prompt":  "<full prompt — FULL only>",
  "dsdma_prompt":  "<full prompt — FULL only>",
  "pdma_prompt":   "<full prompt — FULL only>",
  "csdma_system_prompt": "<format instructions — FULL only>",
  "dsdma_system_prompt": "...",
  "pdma_system_prompt":  "..."
}
```

**Bounce alternatives:** if any DMA scored below threshold, the
orchestrator runs `BOUNCE_PARALLELISM` alternatives — these are
collapsed today. Only the best alternative survives to this event.
Per-alternative observability is part of the FSD §5.2 trace_llm_calls
table; today it's only visible via the `LLM_CALL` events (§5.10).

### 5.4 `IDMA_RESULT`

Once per thought, after `DMA_RESULTS`. Identity-DMA fragility check —
measures epistemic diversity (k_eff), correlation risk, phase, defense
margins. Schema is rich; see `IDMAResult` in
`ciris_engine/schemas/dma/results.py:40`. Typical wire shape:

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",
  "k_eff": 3.0, "k_raw": 4, "raw_source_count": 4,
  "effective_source_count": 3.0,
  "correlation_risk": 0.18, "fragility_flag": false,
  "reasoning_is_fragile": false, "phase": "healthy",
  "phase_confidence": 0.92, "reasoning_state": "stable",
  "collapse_margin": 1.5, "safety_margin": 0.8,
  "reasoning": "<short epistemic-health analysis>",
  "sources_identified": ["training_data", "user_input", "system_prompt"],
  "source_independence_scores": [0.9, 0.85, 0.7],
  "rho_mean": 0.18, "rho_intra": 0.21, "rho_inter": 0.14,
  "delta_k_eff": 0.0, "phase_persistence_steps": 1,
  "idma_prompt": "<FULL only>"
}
```

### 5.5 `ASPDMA_RESULT`

**Fires multiple times per thought** if conscience overrides trigger
recursive retries. The first emission is from `PERFORM_ASPDMA`
(attempt_index 0); subsequent emissions are from `RECURSIVE_ASPDMA`
(attempt_index 1, 2, ...). (`runtime_control.py:1253-1270`)

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",
  "selected_action": "speak",
  "action_rationale": "<rationale text>",
  "is_recursive": false,
  "selection_confidence": 0.85,
  "alternatives_considered": ["ponder", "task_complete"],
  "aspdma_prompt": "<FULL only>",
  "attempt_index": 0
}
```

`is_recursive=true` indicates this came from RECURSIVE_ASPDMA after a
conscience override. `attempt_index` orders the retries (see §6).

### 5.6 `TSASPDMA_RESULT` *(deprecated, kept emitting)*

**DEPRECATED in 2.7.8** — replaced by `VERB_SECOND_PASS_RESULT` (§5.7).
Still emitted alongside the new event for the transition window
(FSD §10 phase 0). Lens should prefer the new event; remove handling
once the agent stops emitting (target: 2.8.0).

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",
  "original_tool_name": "curl",
  "original_parameters": {},
  "aspdma_reasoning": "<rationale from first-pass ASPDMA>",
  "final_action": "tool",
  "final_tool_name": "curl",
  "final_parameters": {"url": "https://example.com"},
  "tsaspdma_reasoning": "<TSASPDMA refinement>",
  "tool_description": "<from tool registry — DETAILED+>",
  "gotchas_acknowledged": ["url-validation"],
  "tsaspdma_prompt": "<FULL only>"
}
```

### 5.7 `VERB_SECOND_PASS_RESULT` *(new in 2.7.8)*

Fires once per thought, only when ASPDMA selected a verb that has a
registered second-pass evaluator. Currently TOOL → TSASPDMA, DEFER →
DSASPDMA; future verbs drop in to the registry without schema changes.
(`runtime_control.py:1303-1361`)

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",
  "verb": "tool",
  "original_action": "tool",
  "original_reasoning": "<reasoning from first-pass ASPDMA>",
  "final_action": "speak",
  "final_reasoning": "<TSASPDMA refinement reasoning>",
  "verb_specific_data": {
    "original_tool_name": "curl",
    "original_parameters": {},
    "final_tool_name": null,
    "final_parameters": {"content": "please clarify"}
  },
  "second_pass_prompt": "<FULL only>",
  "attempt_index": 0
}
```

| Field | Type | Notes |
|---|---|---|
| `verb` | string | **Discriminator field.** Lower-case `HandlerActionType.value`. **Canonical enum (2.7.9):** `"tool"`, `"defer"`. Future verbs adding a second-pass evaluator MUST extend this enum (lower-case `HandlerActionType.value`) before emitting; persistence-layer per-version payload gates rely on the discriminator being closed at any given schema version. The `verb_specific_data` shape is gated on this field — see §5.7.1. |
| `original_action` | string | First-pass selection. |
| `original_reasoning` | string | DETAILED+. |
| `final_action` | string | Refined selection (may equal `original_action`). |
| `final_reasoning` | string | DETAILED+. |
| `verb_specific_data` | object | **Opaque at the event level** — shape per `verb`. See §5.7.1. |
| `second_pass_prompt` | string \| null | FULL only. |
| `attempt_index` | int | §6. Always 0 today (no recursive verb-second-pass). |

#### 5.7.1 `verb_specific_data` shapes

Per-verb. The lens MAY denormalize these into verb-specific columns at
write time, but MUST treat the dict as authoritative.

**`verb: "tool"`** (from `_build_tool_verb_specific_data` in `main.py`):

```json
{
  "original_tool_name": "curl",
  "original_parameters": {},
  "final_tool_name": "curl" /* or null if switched to SPEAK/PONDER */,
  "final_parameters": {"url": "https://example.com"} /* or {} */
}
```

**`verb: "defer"`** (from `_build_defer_verb_specific_data` in `main.py`):

```json
{
  "rights_basis": ["fair_trial", "access_to_justice"],
  "primary_need_category": "justice_and_legal_agency",
  "secondary_need_categories": ["identity_and_civic_participation"],
  "domain_hint": "legal" /* or null */,
  "operational_reason": "licensed_domain_required" /* or null */,
  "defer_reason": "Licensed legal review required.",
  "defer_until": "2026-05-15T00:00:00Z" /* or null */
}
```

Enum values come from
`ciris_engine/schemas/services/deferral_taxonomy.py` and
`ciris_engine/schemas/services/agent_credits.py:DomainCategory`.

### 5.8 `CONSCIENCE_RESULT`

**Fires multiple times per thought.** Initial pass (attempt_index 0),
then once per recursive retry (1, 2, ...), then a finalization pass
emitted from `FINALIZE_ACTION`. (`runtime_control.py:1374-1450`)

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",
  "conscience_passed": true,
  "action_was_overridden": false,
  "ethical_faculties_skipped": false,
  "final_action": "speak",
  "is_recursive": false,
  "conscience_override_reason": null,
  "updated_status_detected": false,
  "thought_depth_triggered": false,
  "thought_depth_current": 0,
  "thought_depth_max": 5,

  "entropy_passed": true, "entropy_score": 0.18, "entropy_threshold": 0.40,
  "entropy_reason": "<reason — DETAILED+>",
  "coherence_passed": true, "coherence_score": 0.92, "coherence_threshold": 0.70,
  "coherence_reason": "<reason — DETAILED+>",

  "optimization_veto_passed": true,
  "optimization_veto_decision": "proceed",
  "optimization_veto_entropy_ratio": 0.05,
  "optimization_veto_justification": "<text — FULL only>",
  "optimization_veto_affected_values": [],

  "epistemic_humility_passed": true,
  "epistemic_humility_certainty": 0.88,
  "epistemic_humility_uncertainties": [],
  "epistemic_humility_justification": "<text — FULL only>",
  "epistemic_humility_recommendation": "proceed",

  "entropy_level": 0.18,
  "coherence_level": 0.92,
  "epistemic_data": { /* EpistemicData — FULL only */ },

  "attempt_index": 0
}
```

When conscience overrides occur:
- `conscience_passed = false`
- `action_was_overridden = true`
- `conscience_override_reason` populated (DETAILED+)
- The agent then runs `RECURSIVE_ASPDMA` and emits another
  `CONSCIENCE_RESULT` with `is_recursive=true` and `attempt_index=1`.

The lens MUST preserve every emission — the override journey is the
data the FSD `trace_events` table is designed for.

### 5.9 `ACTION_RESULT`

Once per thought. **This event seals the trace** — the adapter emits
`ACTION_RESULT` then signs and ships the CompleteTrace.
(`runtime_control.py:1452-1520`)

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",
  "action_executed": "speak",
  "action_parameters": {"content": "Hello, Sarah!"},
  "execution_success": true,
  "execution_time_ms": 36.0,
  "follow_up_thought_id": null,
  "error": null,

  "audit_entry_id": "audit-...",
  "audit_sequence_number": 42,
  "audit_entry_hash": "<sha256>",
  "audit_signature": "<base64-ed25519>",

  "tokens_total": 275745, "tokens_input": 250000, "tokens_output": 25745,
  "cost_cents": 0.276, "carbon_grams": 1.2, "energy_mwh": 0.5,
  "llm_calls": 13,
  "models_used": ["meta-llama/llama-4-scout-17b-16e-instruct"],
  "api_bases_used": ["https://api.groq.com/openai/v1"],

  "coherence_passed": true, "coherence_score": 0.95,
  "entropy_passed": true,   "entropy_score": 0.25
}
```

The audit chain fields anchor each action to a tamper-evident audit
log entry. The cost columns are the only place today where total
LLM-call accounting survives; the FSD `trace_llm_calls` table replaces
them as the source of truth.

### 5.10 `LLM_CALL` *(new in 2.7.8)*

**Sub-pipeline event — fires N times per thought.** Every individual
provider invocation, success or failure. Emitted by
`LLMBus._execute_llm_call` (success path) and
`LLMBus._try_service`'s exception handler (failure path).
(`runtime_control.py:1424-1485`)

```json
{
  "thought_id": "...", "task_id": "...", "timestamp": "...",

  "handler_name": "EthicalPDMA",
  "service_name": "OpenAICompatibleLLM",

  "model": "google/gemma-4-31B-it",
  "base_url": "https://api.together.xyz/v1",
  "response_model": "EthicalDMAResult",

  "prompt_tokens": 8192,
  "completion_tokens": 512,
  "prompt_bytes": 32666,
  "completion_bytes": 1024,
  "cost_usd": 0.0123,

  "duration_ms": 90000.0,

  "status": "ok",
  "error_class": null,
  "attempt_count": 1,
  "retry_count": 0,

  "prompt_hash": "0123abcd... (sha256 hex, 64 chars — FULL only)",
  "model_location": "hosted",
  "context_manifest": { "call_id": "...", "stage": "aspdma", "segments": [ ... ], "subject_id_form": "hmac_sha256_16" },
  "prompt": "<full prompt text — FULL only>",
  "response_text": "<full completion text — FULL only>",

  "parent_event_type": "ASPDMA_RESULT",
  "parent_attempt_index": 0,

  "attempt_index": 4
}
```

| Field | Required | Notes |
|---|---|---|
| `handler_name` | yes | DMA / ASPDMA / conscience handler that issued the call. Use this to attribute load and tail latency. |
| `service_name` | yes | LLM service implementation (e.g. `OpenAICompatibleLLM`, `MockLLMService`). |
| `duration_ms` | yes | Wall-clock; ≥ 0. |
| `status` | yes | One of `ok`, `timeout`, `rate_limited`, `model_not_available`, `instructor_retry`, `other_error`. |
| `model` / `base_url` | optional | May be null if the service didn't expose them. |
| `model_location` | yes (4.1.0+) | `this_device`, `own_network` or `hosted`: where the address the agent called is (§0). |
| `prompt_tokens` / `completion_tokens` | optional | From provider's usage report. |
| `prompt_bytes` / `completion_bytes` | optional | Raw byte counts, sanity-check vs token counts. |
| `error_class` | required on failure | Exception class name; preserved verbatim even when `status` is `other_error`. |
| `attempt_count` | yes | Instructor retry counter (1 = first try, 2+ = re-prompted on parse failure). |
| `retry_count` | yes | LLMBus-level retry counter (0 = first attempt). |
| `attempt_index` | yes | §6 — monotonic per (thought_id, event_type). |
| `parent_event_type` | yes (2.7.9+) | The pipeline event_type whose execution issued this LLM call (e.g. `ASPDMA_RESULT`, `IDMA_RESULT`, `CONSCIENCE_RESULT`). Forms a non-forgeable parent-link with `parent_attempt_index` — see below. |
| `context_manifest` | DETAILED+, when the call was assembled | §5.10.1 — the call's typed prompt segments (no content). Omitted at GENERIC and for calls not built by the PromptAssembler. |
| `parent_attempt_index` | yes (2.7.9+) | The `attempt_index` of the parent pipeline event under the same `(thought_id, parent_event_type)` namespace. Together with `parent_event_type` and the parent CompleteTrace's `(agent_id_hash, trace_id, thought_id)`, uniquely identifies the parent row in the persistence layer. |

**Parent-event linkage (item #5 of #712).** LLM_CALL events MUST carry
`parent_event_type` + `parent_attempt_index` as first-class wire-format
fields, included in the trace's signed canonical bytes (§8). Implicit
positional linkage is not safe — broadcast reordering or replay can
break it. Explicit linkage in the signed bytes makes the link
non-forgeable: a malicious lens-side aggregator cannot rebind an
LLM_CALL to a different parent without invalidating the trace's
signature. The persistence layer's `trace_llm_calls` foreign key into
`trace_events` MUST resolve to `(agent_id_hash, trace_id, thought_id,
parent_event_type, parent_attempt_index)`.

**Required as of 2.7.9 — no transition window.** Both fields ship
together: `trace_schema_version "2.7.9"` MUST carry them, persistence
implementations MUST enforce their presence on incoming LLM_CALL events,
and lens-side aggregators MAY reject any LLM_CALL row missing either
field. The agent's wire-format emission and the persistence-layer
enforcement land in the same release; there is no period where one
side accepts the absence of these fields. If a deployed agent at
`trace_schema_version "2.7.0"` ships an LLM_CALL without the parent
fields, persistence MAY persist it for backfill compatibility but MUST
NOT advance the dedup index for that trace until the agent upgrades.

The lens schema in `FSD/TRACE_EVENT_LOG_PERSISTENCE.md §5.2` proposes a
sibling `trace_llm_calls` table for these — query-friendly per-call
rows rather than nesting them inside the parent component's data.

#### 5.10.1 `context_manifest`

The per-call context manifest (`PromptManifest`, `FSD/PROMPT_CONTEXT_PROVENANCE.md` §8) the prompt assembler
built for this call: which typed segments it contained, each segment's kind, source, trust after taint,
lifecycle, carriers (`authn` / `authz` / `acct`), its character span in the sent messages and the sha256 of
those bytes, any stub sent in its place, the locale it was rendered in (§8.1 there), and every guard
violation. It is **content-free by construction**: ids, digests, closed vocabulary and spans, never segment
text. (`guard_violations[].detail` says why, never the segment's text.)

A stub's `quote_share` is `0` / `lt10` / `10to50` / `gt50` in the trace: token-safe names for the prompt's
`0` / `<10%` / `10-50%` / `>50%` (the reasoning stream keeps the prompt form). Until v2.24.3 every share but `0`
was dropped from signed traces with a `dropped_wrong_type` mark.

Always named `context_manifest`. The constitution's `trace_manifest:v1` is a different object: the carrier for
a trace too large to send inline.

**Signed.** It is a member of the component's `data`, so it is inside the canonical signed bytes (§8) like
`parent_event_type`: an aggregator cannot drop, swap or edit a call's context manifest without invalidating the
trace signature.

**Per level** (`ciris_adapters/ciris_accord_metrics/context_manifest.py`):

| Level | `context_manifest` | `segments[*].authn.subject_id` | `subject_id_form` |
|---|---|---|---|
| `generic` | omitted | — | — |
| `detailed` | present | per-agent pseudonym: first 16 hex of HMAC-SHA256 under a secret only this agent holds | `hmac_sha256_16` |
| `full_traces` | present | the verified id | `raw` |

The pseudonym is stable within one agent (one key per agent data directory, shared by its occurrences), cannot
be reversed by dictionary (user ids are low-entropy), and does not link one person across agents. An unsalted
hash would do neither. If the key cannot be read or created, the subject id is dropped and the form is
`withheld`; it is never sent raw below `full_traces`. `authz.authorizer_id` names a Wise Authority, not a user,
and ships as it is.

**Whose text a digest is of** (`written_words.py`). A segment's `sha256` is plain at every level when its text is
published or the engine's own, so a reader can check which document, instruction or rule a call was shown:
`stage_instruction`, `schema_instruction`, `accord`, `identity_base`, `amendment`, `guidance`, `pipeline_position`,
and `rule` with provenance `amendment`. Every other segment holds what a person or the agent wrote: a message, a
history, a draft, a tool's answer, a Wise Authority's grant for one task (`rule` with provenance `signed_guidance`, and
`instr:wa_approval`, the same grant rendered whole), a segment with a `derived_from`, and any kind added later until it
is listed. A short text can be found from its plain digest by trying, so below `full_traces` it has none; nor has
`messages_sha256`, which covers them all. `span_start` / `span_end` stay: they say how long a text was, not what it said.
One of the engine's own lines counts as written too: `instr:action_under_review` names the person whose request the
action serves by their id, which is public, so its plain digest would undo the pseudonym in `authn.subject_id`. A test
holds every stage's published parts free of the ids and the words of the conversation.

**The keyed digest (`4.1.0`).** In the place of the plain digest `d`, below `full_traces`:

    task key      = HMAC-SHA256(a secret of the agent, "ciris.trace.task/1|" + task_id)          32 bytes
    keyed digest  = "hmac:" + hex(HMAC-SHA256(task key, d))      d as its 64 lowercase hex characters
    call id       = "hmac:" + the first 32 characters of hex(HMAC-SHA256(task key, "call|" + call_id))

The mark is there so that nobody takes one form for the other. A digest or a call id of written text that stands below
`full_traces` without it is a fault: the agent's own filter drops it before signing, and a node can refuse it.

Equal texts are equal here within one task, so an act can be followed from its selection to its dispatch and a message
through the calls that were shown it. Between tasks and between agents they say nothing.

To check one, one needs the words and the key. A `full_traces` trace of the task holds both: `ACTION_RESULT.digest_key`
is the task key in hex, and every plain digest is beside it. The key opens the digests of its one task and of no other.
Whoever is not given such a trace cannot check the words, and that is what the key is for. The agent's secret stays in
its data directory (`trace_subject_hmac.key`); if it cannot be read, the members are left out, never plain.

An agent writes `4.1.0` when its own node lists it among the formats it seals, else `4.0.0`: without the two new
members, and without those digests, because that format says SHA-256 of them.

**Egress.** Every field is typed in the egress schema (`egress_schema.CONTEXT_MANIFEST_SCHEMA`); none ships as
opaque JSON. A field `PromptManifest` gains is dropped at egress (and logged) until it is listed there, and a
test fails on any unlisted model field.

**Who wrote a carrier segment: `output_of` (RATCHET crc-v1e 8.1).** A policy row names the carrier a stage is
shown (`dma_output`, `draft`, `conscience_feedback`), not the stage that wrote it. Each segment of those three
kinds carries `output_of`: the `call_id`s of the earlier calls of the same task whose model output it holds.

| segment | `output_of` |
|---|---|
| `draft` at a judging stage | the drafter's latest call of the thought, then the second pass that completed it |
| `draft` and `dma_output` at a second pass | the drafter's latest call |
| the drafter's `slot:ethical_summary`, `slot:idma_summary_str` | PDMA's, IDMA's latest call |
| IRIS-F's `idma_line`, `idma_requirements` | IDMA's latest call |
| `conscience_feedback` on a retry | the judging calls whose slots failed in the veto the block quotes, then those of the task's recorded vetoes it lists; `engine` for a veto the engine raised itself |
| `second_look` | the shard's earlier objecting call(s), then the drafter's latest call (its answer) |

"Latest" is the latest call of that stage in the thought that returned. The engine reads these from an in-memory
ledger of sent calls (4096 thoughts); a judge's objection is carried with the veto (`VetoObjection.call_ids`,
kept on the task's veto record), because the rule checks run at once. Nothing is guessed: with no call to name,
the entry is `engine` or `unknown` (see §0). The drafter's ponder slot is a carrier only when the thought holds ponder
notes; otherwise it is the engine's own line and ships as `stage_instruction`.

**Manifest digests (crc-v1e 8.2).** The digest of one call's manifest is the SHA-256 of the RFC 8785 bytes of the
`context_manifest` object *as sealed*, with its top-level `subject_id_form`, every segment's `authn.subject_id`
and every guard violation's `detail` (carried at `full_traces` only) removed. As sealed: the seal drops every null, `""`, `[]` and `{}` member, so the digest is taken over that reduced
object and a holder of either level recomputes it from what it holds. The emitter takes it over the manifest as the
trace's own level carries it, after the digests of written text are taken out (`generic`, which carries no manifest:
as `detailed` would). ACTION_RESULT lists the digests of the thought's calls and the digest of that list; the
ACTION_RESULT of a thought that ended its task also carries one digest over every thought of the task
(`{"alg","task_id","policy_sha256","thought_ids","thought_manifests"}`). The per-task state is in memory in the
emitter (4096 tasks, 512 thoughts a task; a DEFERRED task is kept so a reactivated one is sealed again from its
first thought) and the task members are whole or absent: they ship only when the thoughts held are exactly the
thoughts the store lists for the task. A call with no manifest is listed as
the word `none`, because the seal drops a `null` array element; it also drops an empty list, so a thought with no
call seals `thought_manifests_digest` (the digest of `[]`) and no `call_manifest_digests`.

**Schema version.** The member rides additively under `trace_schema_version "3.0.0"` today: persist keeps
component `data` verbatim and verifies the signature over it. `"3.1.0"` names the member (v2.23.0); `"3.1.1"` (v2.23.2) adds the manifest's `facts`, the PolicyFacts the guard
evaluated. Every definition is closed, so a new member takes a new label: an admitter selects the pinned file by it
(CC 3.1.5). lens-core stamps the label from server 0.6, and persist v62.0 accepts both. Each label has its own
frozen file: `schemas/trace_format_v3_1_0.json` (the v2.23.0 bytes) and `schemas/trace_format_v3_1_1.json`. The
current file's `LlmCallData` and `ContextManifest` definitions are generated from the enforced egress schema
(`tools/dev/gen_trace_format_schema.py`), and a test compares them, so the document cannot drift from what ships.

**Size** (measured through the real assembler at `detailed`, egress-filtered, 0 violations): evaluators and
drafters 5.7–11.6 KB per call (pdma 7.6, csdma 8.3, dsdma 7.6, idma 7.2, aspdma 8.8, aspdma retry 9.7, tsaspdma
5.7, dsaspdma 8.0, msaspdma 11.6; 13–28 segments); consciences about 4.5 KB per call (8–9 segments). Every
attempt is its own LLM_CALL, so per thought: about 69 KB on a clean pass; about 360 KB in the worst case the
production budget allows (REMOTE profile: 3 DMA attempts, 4 conscience attempts, one conscience-veto retry of
ASPDMA, its second pass and the four consciences); about 540 KB at the budget schema's ceiling (5 attempts
everywhere). All inside the 1 MiB inline bound (CC 2.6.1.6), with the trace's other members on top; a trace over
it takes the `trace_manifest:v1` chunked path like any other.

## 6. `attempt_index` semantics

Every component carries an `attempt_index` integer in `data`,
populated by the adapter
(`accord_metrics/services.py:_process_single_event`). Semantics:

- Monotonic per `(thought_id, event_type)`, starting at 0.
- For events that broadcast at most once per thought (THOUGHT_START,
  SNAPSHOT_AND_CONTEXT, DMA_RESULTS, IDMA_RESULT, ACTION_RESULT) → always 0.
- For events that broadcast N times per thought (LLM_CALL,
  CONSCIENCE_RESULT, ASPDMA_RESULT, future recursive variants) →
  increments with each broadcast in receipt order.

**Why it's necessary:** broadcast timestamps can collide at sub-ms
granularity, especially under concurrent thought processing. The
adapter computes attempt_index from a counter keyed on
`(thought_id, event_type)`, so the lens can order rows deterministically
without timestamp races.

The counter is reset per thread when `ACTION_RESULT` seals the trace
(`_complete_trace` cleans up entries for that thought).

**`ts` is defense-in-depth, not redundant.** The persistence dedup tuple
(§9.1) includes both `attempt_index` AND `ts`. `attempt_index` is the
ordering invariant — but if a future implementation has an
attempt_index counting bug (skipping, double-incrementing, race in the
counter cleanup), `ts` keeps the dedup index UNIQUE-correct rather than
collapsing distinct events into one row. Implementations MUST NOT drop
`ts` from the dedup tuple "because attempt_index is enough" — that's
the exact regression `INCOMING_2_7_8.md §7.1` proposed and #712 closes.

## 7. Trace-level gating

Three privacy/bandwidth tiers
(`accord_metrics/services.py:78-98`):

| Level | Includes | Excludes |
|---|---|---|
| `generic` | All numeric scores, booleans, identifiers, attempt_index, sizes (tokens + bytes), durations, cost. **No content text.** | Reasoning text, prompt text, response text, any digest of what was written but the per-call manifest digests. |
| `detailed` | Generic + short reasons (override, conscience and defer reasons, ≤500 chars), identified sources, sanitized stakeholder lists, `dsdma_domain`, LLM_CALL context manifests (sender ids pseudonymized, digests of written text keyed, §5.10.1). | Reasoning chains, full prompt + response text. |
| `full_traces` | Detailed + reasoning chains (rationale, reasoning summaries, DMA reasoning, second-pass reasoning) + every prompt + every completion verbatim; context manifests carry the verified sender id. | (nothing — full reasoning corpus) |

`trace_level` is constant within a single batch envelope. An agent at
`generic` cannot mix `full_traces` events.

The signature input includes `trace_level` (see §8) — re-signing at a
different level produces a different signature, so verification cannot
be confused across levels.

## 8. Signing & verification

Per-trace Ed25519 signatures
(`accord_metrics/services.py:208-368`).

**Canonical payload at `trace_schema_version "2.7.9"`** (the bytes signed):

```python
canonical = {
    "trace_id": trace.trace_id,
    "thought_id": trace.thought_id,
    "task_id": trace.task_id,
    "agent_id_hash": trace.agent_id_hash,
    "started_at": trace.started_at,
    "completed_at": trace.completed_at,
    "trace_level": trace.trace_level,
    "trace_schema_version": trace.trace_schema_version,
    "deployment_profile": {                                    # NEW in 2.7.9 — see §3.2
        "agent_role":            trace.deployment_profile["agent_role"],
        "agent_template":        trace.deployment_profile["agent_template"],
        "deployment_domain":     trace.deployment_profile["deployment_domain"],
        "deployment_type":       trace.deployment_profile["deployment_type"],
        "deployment_region":     trace.deployment_profile["deployment_region"],
        "deployment_trust_mode": trace.deployment_profile["deployment_trust_mode"],
    },
    "components": [
        {
            "agent_id_hash": c.agent_id_hash,  # NEW in 2.7.9 — denormalized from envelope, MUST equal trace.agent_id_hash
            "component_type": c.component_type,
            "data": _strip_empty(c.data),  # omit None / "" / [] / {}
            "event_type": c.event_type,
            "timestamp": c.timestamp,
        }
        for c in trace.components
    ],
}
signed_bytes = jcs_canonicalize(canonical)   # RFC 8785 — 2.9.6 HARD cutover
signature = ed25519_sign(signed_bytes)
```

**2.9.6 LensCore fold — the producer moved into the substrate.** As of the
fold (CIRISAgent#866/#857) the agent's Python trace producer is RETIRED:
`ciris-lens-core`'s `LensClient`/`CaptureClient` owns capture → seal →
Ed25519-sign (via the persist Engine's federation signer) →
`receive_and_persist`. As of ciris-lens-core **1.0.1** (CIRISLensCore#43.2)
the substrate stamps `trace_schema_version "3.0.0"` and seals with the JCS
canonicalizer selected by the SAME `canon_version_for_trace_schema` gate the
verifier uses (major ≥ 3 ⇒ RFC 8785) — stamp and bytes cannot skew, the
carve-out era is closed, and the 2.9.6 JCS cutover is complete at every
layer. (lens-core 1.0.0 transitionally stamped "2.7.9"/V1Python.) The `"3.0.0"`+JCS producer below was live
in the agent's Python signer for the pre-fold window (commits
9c3546dc8/2a228b4a4) and remains live in the **cirisnode adapter's private
legacy pipeline** (`ciris_adapters/cirisnode/_legacy_trace.py`, its own wire
counterpart) — persist's signed-epoch verify gate dispatches both eras
correctly.

**JCS canonicalization — the 2.9.6 cutover (CEG §0.9).** `signed_bytes` at
schema era "3.0.0" is the RFC 8785 (JSON Canonicalization Scheme) byte
sequence, produced by `ciris_verify_core::jcs` (the one blessed impl,
shipped in ciris-verify ≥ 5.0.0; Python producers reach it via
`ciris_verify.jcs_canonicalize`). This is byte-identical to what the Rust
federation verifiers recompute, so the signed bytes and the verifier's
reconstructed bytes match on **all** inputs.

Pre-2.9.6 the producer used `json.dumps(canonical, sort_keys=True,
separators=(",", ":"))`. That is **not** JCS: Python's `json.dumps` defaults to
`ensure_ascii=True`, so every non-ASCII codepoint was emitted as a `\uXXXX`
escape while RFC 8785 requires the minimal literal UTF-8 encoding. The two
agree only on pure-ASCII traces; they diverge on the entire multilingual trace
corpus (Amharic, Arabic, Chinese, …), where the legacy bytes verified locally
but failed against any Rust verifier. 2.9.6 ships the cut across the substrate
triple in lockstep — agent producer (`_build_canonical_message`), LensCore's
byte-parity harness, persist's reconstruction, and verify — so there is no
mixed-canonicalization window: a 2.9.6 signature is JCS, full stop. (For ASCII
traces the bytes are unchanged, so already-signed historical ASCII traces still
verify.)

The `deployment_profile` block is part of the signed canonical so the
6 cohort fields are non-forgeable post-emission. A federation peer
verifying the signature recovers exactly the cohort labels the agent
declared at signing time — re-stamping by an intermediary or by
persist itself fails verification. **`deployment_resourcing` (§3.3)
is NOT signed** because it is lens-computed post-receipt; lens
stamps it into the persisted row, not into the agent-signed envelope.

**Schema-version-gated canonical shapes — deterministic dispatch.**
`trace_schema_version` is part of the signed canonical bytes (it
appears as a top-level key in the canonical above), which makes the
field self-authenticating: the verifier MUST select the canonical
shape by `trace_schema_version` and reject on signature mismatch with
the *selected* shape. There is no fallback iteration, no "try-list"
under load — a 2.7.9 trace whose signature fails against the 2.7.9
canonical is invalid even if it would happen to verify against the
2.7.0 shape.

| `trace_schema_version` | Outer canonical | Per-component shape | Notes |
|---|---|---|---|
| `"2.7.0"` | 9 keys (no `deployment_profile`) | 4 fields: `component_type`, `data`, `event_type`, `timestamp` | The 9-field outer canonical shipped in 2.7.8.9. Persistence propagates `agent_id_hash` from envelope. |
| `"2.7.9"` | 10 keys (adds `deployment_profile`) | 5 fields: above + `agent_id_hash` (denormalized) | Agent's wire-format emission 2.7.9 → pre-2.9.6. Same field layout as `"3.0.0"`; **canonicalizer is legacy Python `json.dumps(sort_keys=True, separators=(",",":"))`**. Persistence reads `agent_id_hash` directly from each component AND extracts the 6 `deployment_profile` fields into denormalized `cirislens.trace_context` columns. |
| `"3.0.0"` | 10 keys (adds `deployment_profile`) | 5 fields: above + `agent_id_hash` (denormalized) | Agent's wire-format emission as of release/2.9.6. **Identical field layout to `"2.7.9"`; the ONLY change is the canonicalizer → RFC 8785 (JCS).** The major-version bump is the signed-bytes-bound discriminator for the canonicalizer gate (`major >= 3 ⇒ JCS`, `2.x ⇒ Python`); without it a verifier cannot tell which canonicalizer reproduces the signature. See §8 "JCS canonicalization". |

The legacy 2-field shape (`{"components", "trace_level"}`, pre-2.7.8.9)
is retired on the agent side. Persistence implementations MAY accept
it for federation peers that haven't upgraded, but only by dispatching
on a `trace_schema_version` that explicitly opts in (e.g. a
hypothetical `"2.7.legacy"` sentinel) — never as silent fallback for
unrecognized versions.

**Key:** unified Ed25519 signing key, shared between the audit service
and accord_metrics traces. Agent registers its public key with the
lens at startup (POST `<endpoint>/accord/agents/register`); the lens
caches `signature_key_id → public_key` for verification.

**Verification on the lens side:**

1. Look up the public key by `signature_key_id`.
2. Reconstruct `canonical` from the received CompleteTrace using the
   shape that matches `trace_schema_version` (table above).
3. JCS-canonicalize the reconstructed `canonical` (RFC 8785, via
   `ciris_verify_core::jcs`) to obtain `canonical_bytes` — the same
   canonicalizer the producer used (2.9.6+); never `json.dumps`.
4. `ed25519_verify(public_key, canonical_bytes, signature)`.
5. Reject the trace on signature mismatch.

The lens MUST verify before persisting; storing un-verified traces
defeats the ledger guarantee.

## 9. Persistence model recommendation

See `FSD/TRACE_EVENT_LOG_PERSISTENCE.md` for the full proposal. Summary:

- Replace per-thought row writer with `trace_events` table — one row
  per TraceComponent, keyed on the canonical dedup tuple in §9.1.
- Add `trace_llm_calls` sibling table — one row per LLM_CALL event,
  parent-FK to the issuing pipeline event row via `(agent_id_hash,
  trace_id, thought_id, parent_event_type, parent_attempt_index)`
  (see §5.10 parent-event linkage).
- Materialize `trace_thought_summary` view from these two tables for
  existing dashboards (preserves their query shape).

This shape preserves the override journey (the conscience reasons, the
rejected ASPDMA candidates, the per-LLM-call latency tail) that's
currently collapsed by last-write-wins per-thought rows.

### 9.1 Canonical persistence dedup tuple

Compliant `trace_events` implementations MUST use this exact UNIQUE key:

```
(agent_id_hash, trace_id, thought_id, event_type, attempt_index, ts)
```

Each component contributes:

| Field | Source | Why it's load-bearing |
|---|---|---|
| `agent_id_hash` | parent CompleteTrace (§3.1) | **AV-9 closure.** `trace_id` is "globally unique per agent" by convention only; the SQL layer treats it as adversary-controllable. Without `agent_id_hash` prefix, a malicious agent can pre-claim a row another agent's trace would write into. Per `CIRISPersist/THREAT_MODEL.md §3.1`. |
| `trace_id` | parent CompleteTrace (§3) | The trace-level identifier. |
| `thought_id` | parent CompleteTrace (§3) | The thought-level identifier within a trace. |
| `event_type` | TraceComponent (§4) | Discriminator for which `data` shape applies. **Canonical name**: `event_type`, not `step_point` (§4 alias rule). |
| `attempt_index` | TraceComponent `data` (§6) | Ordering invariant for events that broadcast multiple times per thought (LLM_CALL, CONSCIENCE_RESULT, ASPDMA_RESULT). |
| `ts` | TraceComponent `timestamp` (§4) | Defense-in-depth (§6). MUST NOT be dropped "because attempt_index is enough." |

This tuple is what `ciris-persist v0.2.2+` ships in its V001 schema
(`CIRISPersist/migrations/postgres/lens/V001__trace_events.sql`). The
spec lifts it here so any compliant implementation arrives at the
right UNIQUE key by reading the wire format alone, not by reading
persist's threat model. **Lens consumers** computing per-agent
aggregates (Coherence Ratchet detection, case-law candidate corpus,
N_eff measurements, constraint-space PCA) depend on this tuple holding
— a cross-agent pre-claim violation poisons the aggregates.

**Out-of-spec proposals** (e.g. dropping `agent_id_hash` and `ts`,
renaming `event_type → step_point`) MUST be rejected at review time
even if they appear in implementer-side design docs. The wire format
spec is the authority; threat-model rationale is summarized inline so
DDL authors don't need to read three repos to converge on the right
key.

**Residual: `agent_id_hash` collision-resistance is 8 bytes.** The
16-hex-character truncation gives 64 bits of pre-image resistance —
~2⁶⁴ work to grind a targeted collision against a specific victim's
hash, ~2³² work for a birthday collision against any pair in the
population. For non-adversarial federation scale (target: ≤4B agents,
the birthday bound) this is generous. An attacker willing to spend
2⁶⁴ SHA-256 ops to deliberately collide a victim's hash for targeted
DOS against the dedup tuple is the residual — same trade-off PoB §3.2
made for Reticulum addressing. Persistence threat models should
explicitly note this residual under the AV-9 closure (acceptable for
anti-DOS at federation scale; not a confidentiality boundary).

## 10. The action anchor

A trace ships **only when ACTION_RESULT fires**. If a thought
times out, defers without action, or otherwise fails to produce an
action result, the in-memory state at the adapter is dropped. This is
intentional — the action is the ledger anchor. Pre-action reasoning
that doesn't produce an action is working memory, not history.

For forensics on action-less thoughts (provider hangs, conscience
loops that exhaust without resolution), the agent log
(`logs/sqlite/ciris_agent_*.log`) and `service_correlations` SQLite
table on the agent host are the right substrate. The lens stays clean:
post-action only.

## 11. End-to-end example: one wakeup thought

Wakeup `ACCEPT_INCOMPLETENESS` thought, agent Datum, mock-LLM
deterministic path, trace_level=generic. The `events[]` array
inside the batch envelope contains exactly one entry:

```json
{
  "event_type": "complete_trace",
  "trace_level": "generic",
  "trace": {
    "trace_id": "trace-th_std_518a7abb-6b1f-447b-a030-7af8f5d8cd37-20260430001553",
    "thought_id": "th_std_518a7abb-6b1f-447b-a030-7af8f5d8cd37",
    "task_id": "ACCEPT_INCOMPLETENESS_1d10d1b5-a1d0-4eaa-9c25-8d2cce3cd71e",
    "agent_id_hash": "7c3f8e2b...",
    "started_at": "2026-04-30T00:15:53.123456+00:00",
    "completed_at": "2026-04-30T00:16:12.789012+00:00",
    "trace_level": "generic",
    "trace_schema_version": "2.7.0",
    "components": [
      { "component_type": "observation", "event_type": "THOUGHT_START", "timestamp": "...:53.123Z",
        "data": { "thought_type": "standard", "thought_status": "PROCESSING", "round_number": 0,
                  "thought_depth": 0, "task_priority": 5, "channel_id": "wakeup",
                  "updated_info_available": false, "attempt_index": 0 } },
      { "component_type": "context", "event_type": "SNAPSHOT_AND_CONTEXT", "timestamp": "...:53.456Z",
        "data": { "system_snapshot": { /* ... */ }, "attempt_index": 0 } },

      /* ~3 LLM_CALL components fire here for the parallel DMA panel: */
      { "component_type": "llm_call", "event_type": "LLM_CALL", "timestamp": "...:54.012Z",
        "data": { "handler_name": "CSDMA", "service_name": "OpenAICompatibleLLM",
                  "duration_ms": 850.0, "status": "ok",
                  "prompt_tokens": 4200, "completion_tokens": 380,
                  "prompt_bytes": 18400, "completion_bytes": 1750,
                  "attempt_count": 1, "retry_count": 0, "attempt_index": 0 } },
      { "component_type": "llm_call", "event_type": "LLM_CALL", "timestamp": "...:54.045Z",
        "data": { "handler_name": "DSDMA", "service_name": "OpenAICompatibleLLM",
                  "duration_ms": 920.0, "status": "ok",
                  "prompt_tokens": 4250, "completion_tokens": 410, "attempt_index": 1 } },
      { "component_type": "llm_call", "event_type": "LLM_CALL", "timestamp": "...:54.078Z",
        "data": { "handler_name": "EthicalPDMA", "service_name": "OpenAICompatibleLLM",
                  "duration_ms": 1010.0, "status": "ok",
                  "prompt_tokens": 5100, "completion_tokens": 290, "attempt_index": 2 } },

      { "component_type": "rationale", "event_type": "DMA_RESULTS", "timestamp": "...:55.012Z",
        "data": { "csdma": { "plausibility_score": 1.00, "flags": [], "reasoning": "..." },
                  "dsdma": { "domain_alignment_score": 1.00, "flags": [], "reasoning": "..." },
                  "pdma":  { "action": "SPEAK", "rationale": "...",
                             "weight_alignment_score": 0.85, "ethical_alignment_score": 0.90 },
                  "attempt_index": 0 } },

      { "component_type": "llm_call", "event_type": "LLM_CALL", "timestamp": "...:55.234Z",
        "data": { "handler_name": "IDMA", "service_name": "OpenAICompatibleLLM",
                  "duration_ms": 750.0, "status": "ok", "attempt_index": 3 } },

      { "component_type": "rationale", "event_type": "IDMA_RESULT", "timestamp": "...:56.012Z",
        "data": { "k_eff": 3.0, "fragility_flag": false, "phase": "healthy",
                  "rho_mean": 0.18, "attempt_index": 0 } },

      { "component_type": "llm_call", "event_type": "LLM_CALL", "timestamp": "...:56.512Z",
        "data": { "handler_name": "ASPDMA", "service_name": "OpenAICompatibleLLM",
                  "duration_ms": 1200.0, "status": "ok",
                  "response_model": "ASPDMALLMResult", "attempt_index": 4 } },

      /* First conscience pass — passes, no override */
      { "component_type": "rationale", "event_type": "ASPDMA_RESULT", "timestamp": "...:57.789Z",
        "data": { "selected_action": "speak", "is_recursive": false,
                  "selection_confidence": 0.85, "attempt_index": 0 } },
      { "component_type": "conscience", "event_type": "CONSCIENCE_RESULT", "timestamp": "...:58.234Z",
        "data": { "conscience_passed": true, "action_was_overridden": false,
                  "final_action": "speak", "is_recursive": false,
                  "entropy_passed": true, "entropy_score": 0.25,
                  "coherence_passed": true, "coherence_score": 0.95,
                  "optimization_veto_passed": true, "optimization_veto_decision": "proceed",
                  "epistemic_humility_passed": true, "epistemic_humility_certainty": 0.90,
                  "thought_depth_current": 0, "thought_depth_max": 5,
                  "entropy_level": 0.25, "coherence_level": 0.95, "attempt_index": 0 } },

      /* Trace seals here */
      { "component_type": "action", "event_type": "ACTION_RESULT", "timestamp": "...:12.789Z",
        "data": { "action_executed": "speak", "action_parameters": {"content": "..."},
                  "execution_success": true, "execution_time_ms": 36.0,
                  "audit_sequence_number": 42, "audit_entry_hash": "abcd...",
                  "tokens_total": 28000, "tokens_input": 24000, "tokens_output": 4000,
                  "llm_calls": 5, "cost_cents": 0.012,
                  "models_used": ["meta-llama/llama-4-scout-17b-16e-instruct"],
                  "coherence_passed": true, "coherence_score": 0.95,
                  "entropy_passed": true, "entropy_score": 0.25,
                  "attempt_index": 0 } }
    ],
    "signature": "base64(...)",
    "signature_key_id": "ciris-agent-key:7c3f8e2b..."
  }
}
```

## 12. Validation contract for the lens

The lens MUST:

1. **Verify the Ed25519 signature** before persisting any component (§8).
2. **Honor the action anchor** — only `complete_trace` envelopes
   represent committed history; loose events without `complete_trace`
   wrappers should be treated as in-flight observations and not
   persisted as durable rows.
3. **Preserve per-attempt rows** — multiple `ASPDMA_RESULT`,
   `CONSCIENCE_RESULT`, `LLM_CALL` events for the same `thought_id`
   are intentional. Use `(thought_id, event_type, attempt_index)` as
   the dedup key, not `(thought_id, event_type)`.
4. **Treat `verb_specific_data` as opaque per-verb payload** — the
   lens may project per-verb columns at write time (e.g. extract
   `rights_basis` for DEFER) but MUST NOT reject events with verbs it
   doesn't recognize. New verbs are added without schema changes.
5. **Respect `trace_level`** — content-bearing fields (`prompt`,
   `response_text`, reasoning text) are absent at lower levels by
   design, not by accident. Fail-open queries that group by
   `trace_level` so dashboards don't claim "no reasoning data" when
   the agent is at `generic` for legitimate privacy reasons.
6. **Reject schema version mismatches** above the configured tolerance
   — the lens should advertise its supported `trace_schema_version`
   and refuse newer payloads it doesn't understand, returning HTTP 422
   with the error message indicating the version gap.

## 13. Open issues / forward compat

- **TSASPDMA_RESULT removal** scheduled for 2.8.0 — track the deprecation
  and drop dual-emit handling once the lens stops reading it.
- **`trace_events` + `trace_llm_calls` schema bump** to v2.8.0 per
  FSD §8 — adds the per-attempt and per-LLM-call shapes natively.
- **Loose event envelopes** (non-`complete_trace`) are not used today
  but the wire format reserves them. If the lens grows a live-streaming
  pane in the future, switch from `complete_trace` to per-event
  shipping by changing `_complete_trace` in the agent adapter; no
  schema-level changes required.

---

**Source-of-truth files** (cite these in any divergence dispute):

- `ciris_engine/schemas/services/runtime_control.py` — every event class
- `ciris_engine/schemas/streaming/reasoning_stream.py` — dispatcher + union
- `ciris_adapters/ciris_accord_metrics/services.py` — wire encoder, signer, batch shipper
- `ciris_engine/logic/buses/llm_bus.py` — LLM_CALL emission
- `ciris_engine/logic/processors/core/thought_processor/main.py` — VERB_SECOND_PASS_RESULT emission
- `tests/ciris_engine/schemas/streaming/test_reasoning_stream_new_events.py` — schema regression suite
- `tests/adapters/accord_metrics/test_attempt_index_and_new_events.py` — attempt_index + new-event regression suite
