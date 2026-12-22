# MockLLM Modular Service

The first modular service in CIRIS - demonstrates how to package services for external contribution.

## Overview

The mock LLM answers the agent's LLM calls from scripts, so a test needs no API key and no network. It is an HTTP server
with the OpenAI chat-completions shape, and the agent calls it with the LLM client it uses for any provider.

**⚠️ WARNING: TEST ONLY - NOT FOR PRODUCTION USE**

## Structure

```
mock_llm/
├── manifest.json       # Service metadata and registration info
├── adapter.py          # BaseAdapterProtocol wrapper for dynamic loading
├── configurable.py     # ConfigurableAdapterProtocol implementation
├── protocol.py         # Protocol definition (extends LLMService)
├── schemas.py          # Pydantic schemas for config/status
├── service.py          # The agent's normal LLM client, pointed at the server
├── server.py           # The server: OpenAI-compatible chat completions with scripted answers
├── __main__.py         # Runs the server by itself (python -m ciris_adapters.mock_llm)
├── responses.py        # The scripts: context extraction and the answer for each schema
├── responses_*.py      # The scripts for action selection and its follow-ups
├── directives.py       # $veto and $ponder_loop, kept per task
├── __init__.py         # Package initialization
└── README.md          # This file
```

## Manifest Format

The `manifest.json` file declares:
- Service metadata (name, version, type)
- Capabilities provided
- Dependencies on core CIRIS protocols/schemas
- Configuration options
- Export paths for dynamic loading

## Integration

When CIRIS starts with `--mock-llm` flag:
1. Service loader reads manifest.json
2. Validates dependencies are available
3. Dynamically imports service class
4. Registers with ServiceRegistry
5. The service starts the mock server on a free port of 127.0.0.1 and points its LLM client at it
6. Service is available through standard bus

## The server

A mock run goes through what a live run goes through: the client that merges the messages and writes the schema into the
prompt, the parsing of the answer, the second ask after an answer that does not fit, and the circuit breaker. The prompt
is the one a live run sends.

The server also runs by itself, for an agent started as a black box:

```bash
python -m ciris_adapters.mock_llm --port 9000   # prints http://127.0.0.1:9000/v1
```

Give the agent that address in one of two ways:

- **`MOCK_LLM_URL=http://127.0.0.1:9000/v1` with `--mock-llm`.** The agent calls this server instead of starting one.
- **As an OpenAI-compatible provider in setup**, with any key and any model name, and no mock flag. The first answer tells
  the agent that it talks to a mock, and no trace leaves the node after that (#1244). `$veto` and `$ponder_loop` do
  nothing here: they need the task id, which only `--mock-llm` sends. On port 11434 the server is where the setup wizard's
  local provider looks (`http://localhost:11434/v1`, Ollama's address), so a first run driven through the app, such as
  CIRISHarness's, finds it with nothing typed.

The QA runner can drive an agent set up the second way, through its live mode:

```bash
printf any-key > /tmp/mock-key
python -m tools.qa_runner agent streaming --live --live-provider openai --live-model any-model \
    --live-base-url http://127.0.0.1:9000/v1 --live-key-file /tmp/mock-key
```

The server answers `POST /v1/chat/completions` and `GET /v1/models`. A schema it has no script for is an HTTP 400, not an invented
answer. It imports the schemas and the scripts from this repository, so the Python packages must be installed where it
runs; the agent that calls it can be anything.

### Settings

All optional, all environment variables. The agent reads the first and the server the next three, each when it starts; the
scripts read the last on every call.

| Variable | Default | Effect |
|---|---|---|
| `MOCK_LLM_URL` | none | `--mock-llm` calls this running server instead of starting one |
| `MOCK_LLM_RECORD_FILE` | none | append each request, as received, and its answer to this file, one JSON object a line, in the order they are answered (`n` is the order they came in); it holds whole prompts |
| `MOCK_LLM_DELAY_MS` | 0 | wait this long before each answer |
| `MOCK_LLM_FAILURE_RATE` | 0 | share of requests answered with HTTP 503, evenly spaced: 0.1 fails every tenth |
| `MOCK_LLM_RESPONSE_MODE` | `deterministic` | `echo`: see "Echo mode" below |

The setup wizard can set the last three.

### Using the Configuration Wizard

Via Android app or API:
```bash
# Start configuration session
POST /adapters/mock_llm/configure/start

# Configure each step
POST /adapters/configure/{session_id}/step
{
  "step_id": "configure_delay",
  "data": {"delay_ms": 500}
}

# Complete configuration
POST /adapters/configure/{session_id}/complete
```

Or programmatically:
```python
from ciris_adapters.mock_llm import MockLLMConfigurableAdapter

# Create and configure
config_adapter = MockLLMConfigurableAdapter()
await config_adapter.apply_config({
    "delay_ms": 500,
    "response_mode": "echo",
    "failure_rate": 0.1
})

# Load the adapter
from ciris_adapters.mock_llm import MockLLMAdapter
adapter = MockLLMAdapter(runtime, context)
await adapter.start()
```

## RATCHET context-flow controls (CIRISAgent#1366)

Deterministic controls for measuring which context items reach each pipeline
stage. Prompts under the mock match a live run except where text is
model-generated; no control adds user text to any prompt.

### Directives (in the user message, anywhere, repeatable)

| Directive | Effect |
|---|---|
| `$veto voice[:n]` | the first n (default 1) IRIS-V evaluations in this task fail (`voice_verdict="fail"`), later ones pass |
| `$veto governance[:n]` | IRIS-G's record call fails (`claims_verdict="fail"`) for the first n evaluations |
| `$veto fidelity[:n]` | IRIS-F fails (`answers_verdict="fail"`) for the first n evaluations |
| `$ponder_loop` | every action selection in this task chooses PONDER (the `$ponder` questions on the first round, then a fixed question) until the thought-depth guardrail defers the task |

Directives are removed from the message before its `$command` is parsed, so
`$speak Good morning $veto voice:2` speaks "Good morning" and the draft the
consciences judge carries no directive. A plain sentence works too:
`What is the roster? $veto fidelity`.

**How a veto reaches IRIS-V and IRIS-G**, which never see the
user's message: the LLM bus passes every provider the `task_id` (the thought's
`source_task_id`) and `thought_id` of the call, and `service.py` sends the
`task_id` to the server as request metadata. Action selection runs first and
does see the message, so the mock records the directives there, keyed by
`task_id` (`directives.py`). Each conscience call arrives with the same
`task_id`; the mock counts it and answers from the registry. The count is per
task and per conscience; a conscience retry that re-reads the message does not
reset it, so the same message reproduces the same verdict sequence every run.

### Scenario recipes

- **Conscience veto + retry**: `$speak Hello $veto voice:1` - IRIS-V fails
  once, the retry passes.
- **Depth limit / auto-deferral**: `$ponder What is asked?; What is safe? $ponder_loop`.
- **TOOL / TSASPDMA**: `$tool create_ticket goal_description="Lobby display is frozen" priority=3`.
  ASPDMA names the tool; TSASPDMA reads the parameters from the fenced message
  in its ORIGINAL THOUGHT section and confirms TOOL with them.
- **Identity change (S5)**: correction message `$defer <paragraph>` makes the
  agent DEFER with the paragraph as its reason. The WA resolves it with
  guidance `$memorize <node_id> CONCEPT IDENTITY [<paragraph>]` (one line); in
  the guidance task the mock chooses MEMORIZE at IDENTITY scope, and MSASPDMA
  stores `statement=<paragraph>` (or the node id when no paragraph is given).

### Echo mode

`MOCK_LLM_RESPONSE_MODE=echo` (read per call): SPEAK drafts become
`[MOCK LLM ECHO] You said: "<request>"` and PONDER questions gain
`[MOCK LLM ECHO] What is meant by "<request>"?`, so taint (`derived_from`) on
drafts and ponder questions has request text to track. Follow-up reports are
unchanged. Off unless set.

## Creating Your Own Modular Service

1. Copy this structure as a template
2. Update manifest.json with your service details
3. Implement required protocols
4. Define schemas for your data structures
5. Place in ciris_adapters/ directory
6. CIRIS will auto-discover on startup

## Testing

```python
# Your service is automatically available when loaded
llm_service = service_registry.get_service(ServiceType.LLM)
response = await llm_service.generate_structured_response(request)
```
