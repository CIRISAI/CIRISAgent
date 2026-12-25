# CIRIS Covenant Metrics Adapter

> **3.0.0:** CSDMA and DSDMA are removed. The first pass runs two evaluators: PDMA (the weighing: ethics, realism, scope) and IDMA (the signed rules, the sender and the record). Text below that names CSDMA or DSDMA describes releases before 3.0.0.

This adapter provides covenant compliance metrics collection for CIRISLens, reporting WBD (Wisdom-Based Deferral) events and PDMA decision events as specified in the CIRIS Covenant Section II.

## Trace Detail Levels

A trace holds one thought: what the agent was asked in numbers and kinds, how it was checked, what it did. How much of it
is written down depends on the level.

| Level | What a trace holds |
|-------|--------------------|
| `generic` (default) | Numbers, yes or no, and words from fixed lists: scores, counts, times and cost; which action and which tool; how each check ended; what kind of thing a deferral touched. Which model answered each call (`LLM_CALL.model`), whether the address asked was on this device, in its network or elsewhere (`LLM_CALL.model_location`) and, where a router reports it, which company served it (`LLM_CALL.served_by`). Who asked: the owner, somebody else or nobody, and a pseudonym that only this agent can link to a person. The agent's name and what it states about its own verification. Powers [ciris.ai/ciris-scoring](https://ciris.ai/ciris-scoring). |
| `detailed` | Also identifiers: thought, task, channel, audit entries, keys, names of services, the names of a tool call's parameters. And for each model call which parts its prompt had, by id and fixed words, and in which language: never their text. The published parts (the document, instructions, rules in force) also by digest, so it can be checked which ones they were. What you, others or the agent wrote has no plain digest here, because a short text could be found from it by trying: only one under a key that stays with the agent, so it can be seen that a text is the same in two places of a task, and not what it says. |
| `full_traces` | Also what was written: messages, prompts, answers, reasons, a tool's parameters with their values, the memory and the conversation that went in. And the address of the model's provider. |

**Free text written by a person or a model is in `full_traces` only.** So is every address of a provider, because it can
name a private machine.

Every field, and the lowest level it may leave at, is in one place: `EVENT_SCHEMAS` in
[`egress_schema.py`](egress_schema.py). What is not listed there does not leave the agent. This page doesn't repeat the
list, so that it cannot say something else than the code.

## Privacy-First Design

**CRITICAL**: This adapter requires **EXPLICIT opt-in** via the setup wizard. No data is collected or sent without your consent.

### What is collected

With your consent, one trace for each thought that led to an action, signed with the agent's key. It names its own level
(`trace_level`) and what kind of run it was (`run_kind`). A thought without an action leaves no trace. The events in it,
in the order they happen: `THOUGHT_START`, `SNAPSHOT_AND_CONTEXT`, `DMA_RESULTS`, `IDMA_RESULT`, `ASPDMA_RESULT`,
`VERB_SECOND_PASS_RESULT`, `CONSCIENCE_RESULT`, `ACTION_RESULT`, with an `LLM_CALL` for every call to a model, and
`DEFERRAL_ROUTED` when a question went to a Wise Authority.

### Egress Schema (enforced before signing)

Every component is checked against its trace level's schema in
`egress_schema.py` before it reaches the signer. A field the level doesn't
allow is dropped. So is a value of the wrong type, such as free text where a
number, enum token, bool or hash belongs. Over-long text and lists are capped.
Every violation is logged once as a WARNING (`[TRACE-SCHEMA]`, naming the event,
field path, level and kind, never the value) and counted in
`schema_violations_*` metrics. A violation is a bug in the code that produced the
field: fix it there, and don't rely on the filter.

| Level | Allowed |
|---|---|
| `generic` | Numbers, booleans and short enum-like tokens (no whitespace, at most 64 chars). One named exception: `attestation_context`, agent-authored and required at every level by FSD-001, capped at 1024 chars. No LLM text, no user text, no URLs, no channel ids. Inside `verb_specific_data`, only enum, boolean and tool-name members. |
| `detailed` | Everything in `generic`, plus identifiers (channel, thought and audit ids, key ids, model names) and lists of them (at most 32 items, each one line of at most 128 chars). No free text: a reason, an error or a recommendation is what somebody wrote, and is at `full_traces` only since trace format 3.3.0. No provider address either. |
| `full_traces` | Everything, still bounded: free text at most 65,536 chars, opaque JSON at most 8 levels deep, 256 items, 8,192 chars per string. |

What this does **not** do: it can't recognise a person's name in the text a full
trace may hold. That is the work of the substrate's scrubber, not of this filter.

### Mock LLM and Synthetic Runs

- **Mock LLM** (`CIRIS_MOCK_LLM`, `--mock-llm`, the mock_llm module or
  service loaded, or an answer from the mock LLM server): traces never leave the node. They are sealed, signed and
  written to the local tee (`CIRIS_ACCORD_METRICS_LOCAL_COPY_DIR`) but never
  persisted into the federation store, so no later replication grant can
  promote them, and no ship grant is authored. The edge transport and the
  delivery controller still run, because session verification
  (`resolve_bearer`) needs them, but they have no mock trace to carry. Only the local tee and loopback endpoints may receive
  mock traces. Consent and config can't lift this (CIRISAgent#1244).
- **Run kind**: `deployment_type` carries `mock` (always, under the mock LLM),
  or `qa` / `battery` when the harness sets `CIRIS_TRACE_RUN_KIND`, even
  with a real model (CIRISAgent#1245). Production runs keep the operator's
  value, or the default `production`.

### Privacy Controls

1. **Anonymization**: Agent IDs are SHA-256 hashed
2. **Level-gated egress**: the schema above, enforced before signing; at `generic`, free text never ships
3. **Consent Required**: Nothing leaves the node without explicit consent (and never under the mock LLM)
4. **Revocable**: Disable the adapter to stop collection immediately

## Usage

### 1. Load the Adapter

```bash
python main.py --adapter api --adapter ciris_covenant_metrics
```

### 2. Complete Setup Wizard

The adapter requires completing the setup wizard which includes:

1. **Data Disclosure**: Review exactly what data will be collected
2. **Explicit Consent**: Check the consent box (required)
3. **Endpoint Config**: Configure CIRISLens URL (optional, has default)
4. **Confirmation**: Review and enable

### 3. Verify Status

Check adapter status via the API:
```bash
curl http://localhost:8000/v1/system/adapters/ciris_covenant_metrics
```

## Configuration

Environment variables:
- `CIRIS_ACCORD_METRICS_ENDPOINT`: CIRISLens API URL (default: `https://lens.ciris-services-1.ai/lens-api/api/v1`)
- `CIRIS_ACCORD_METRICS_CONSENT`: Set to `true` to enable (for QA testing)
- `CIRIS_ACCORD_METRICS_TRACE_LEVEL`: One of `generic`, `detailed`, `full_traces` (default: `generic`)

Wizard/config file settings:
- `consent_given`: Boolean - must be true to collect data
- `consent_timestamp`: ISO timestamp when consent was given
- `trace_level`: One of `generic`, `detailed`, `full_traces` (default: `generic`)
- `batch_size`: Number of events to batch (1-100, default: 10)
- `flush_interval_seconds`: Seconds between batch sends (10-300, default: 60)

## How It Works

### WBD Event Collection

1. Adapter registers as a `WISE_AUTHORITY` service with `send_deferral` capability
2. When any component calls `WiseBus.send_deferral()`, it broadcasts to ALL services with this capability
3. The CovenantMetricsService receives the deferral and queues it for transmission
4. Events are batched and sent to CIRISLens API

### Event Batching

- Events are queued in memory
- Sent when batch reaches `batch_size` OR `flush_interval_seconds` elapsed
- Failed batches are re-queued up to 10x batch size
- All events are flushed on adapter stop

## Revoking Consent

To stop data collection:

1. **Via Setup Wizard**: Re-run wizard and uncheck consent
2. **Disable Adapter**: Remove from command line arguments
3. **Immediate**: Data collection stops immediately when consent is revoked

## CIRISLens API

Events are sent to:
```
POST {endpoint}/covenant/events
```

Request body:
```json
{
  "events": [...],
  "batch_timestamp": "2026-01-15T14:00:00Z",
  "consent_timestamp": "2025-12-15T13:00:00Z",
  "trace_level": "generic",
  "correlation_metadata": {
    "deployment_region": "na",
    "deployment_type": "business",
    "agent_role": "customer_support",
    "agent_template": "discord-moderator"
  }
}
```

### Batch Payload Fields

| Field | Type | Description |
|-------|------|-------------|
| `events` | array | Array of trace/event objects |
| `batch_timestamp` | string | ISO timestamp when batch was sent |
| `consent_timestamp` | string | ISO timestamp when user gave consent |
| `trace_level` | string | Detail level: `generic`, `detailed`, or `full_traces` |
| `correlation_metadata` | object | Optional early warning correlation data (see below) |

### Early Warning Correlation Metadata

These optional fields help power the CIRIS Early Warning System by enabling correlation analysis across the network. All fields are anonymous and optional.

| Field | Values | Description |
|-------|--------|-------------|
| `deployment_region` | `na`, `eu`, `uk`, `apac`, `latam`, `mena`, `africa`, `oceania` | Geographic region for timezone/regulatory correlation |
| `deployment_type` | operator free-form; the wizard offers `personal`, `business`, `research`, `nonprofit` | Deployment context for risk pattern analysis. On a non-production run (trace_format v2.7.0) the agent overrides it with the run kind `mock`, `qa` or `battery` (`CIRIS_TRACE_RUN_KIND`, CIRISAgent#1245); a production run carries the operator's value, or `production` in the signed profile when none is set. |
| `agent_role` | `assistant`, `customer_support`, `content`, `coding`, `research`, `education`, `moderation`, `automation`, `other` | Primary agent function for role-specific risk detection |
| `agent_template` | string | CIRIS template name if using a standard template (e.g., `discord-moderator`) |

Only non-empty fields are included in the payload. If no correlation metadata is configured, the `correlation_metadata` object is omitted entirely.

## Covenant References

- **Section II, Chapter 2**: Principled Decision-Making Algorithm (PDMA)
- **Section II, Chapter 3**: Wisdom-Based Deferral (WBD)
- **Section II, Chapter 5**: Intuition DMA and Coherence Collapse Analysis (CCA)

**Research Papers:**
- CIRIS Architecture: [DOI 10.5281/zenodo.18137161](https://doi.org/10.5281/zenodo.18137161)
- Coherence Ratchet Theory: [DOI 10.5281/zenodo.18142668](https://doi.org/10.5281/zenodo.18142668)

For more information about the CIRIS Covenant, see: https://ciris.ai/ciris_covenant.pdf

## Support

- Privacy Policy: https://ciris.ai/privacy
- Issues: https://github.com/CIRISAI/CIRISAgent/issues
