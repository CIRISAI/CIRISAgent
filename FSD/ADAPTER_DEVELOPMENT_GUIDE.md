# CIRIS Adapter Development Guide
## Building Tools That Serve Flourishing

**Document:** FSD-CIRIS-ADAPTER-001
**Version:** 1.0.0
**Date:** 2026-03-25
**Author:** CIRIS Team
**Purpose:** Guide for developing CIRIS adapters that embody the Accord's principles

---

## The Why: Beyond Technical Integration

Before writing any code, understand what you're building and why.

The CIRIS Accord's Meta-Goal M-1 states:
> *"Promote sustainable adaptive coherence — the living conditions under which diverse sentient beings may pursue their own flourishing in justice and wonder."*

Every adapter you build is infrastructure for this goal. Ask yourself:
- Does this adapter serve equitable access?
- Does it reduce barriers for those with fewer resources?
- Does it maintain transparency and auditability?
- Does it respect user autonomy?

An adapter that only works for wealthy users in wealthy countries has failed. An adapter that hides its operations from audit has failed. Technical excellence in service of exclusion is not excellence.

---

## Architecture Overview

### Adapter Components

```
ciris_adapters/your_adapter/
├── __init__.py           # Package exports (MUST export Adapter)
├── adapter.py            # Main adapter class (BaseAdapterProtocol)
├── manifest.json         # Metadata, services, configuration workflow
├── config.py             # Pydantic configuration models (no Dict[str, Any])
├── tool_service.py       # ToolServiceProtocol implementation
├── configurable.py       # ConfigurableAdapterProtocol (optional)
├── schemas.py            # Domain-specific Pydantic models
└── README.md             # Documentation
```

### Service Types

| Service Type | Bus | Purpose | Example |
|--------------|-----|---------|---------|
| TOOL | ToolBus | Callable actions | `send_money`, `ha_device_control` |
| COMMUNICATION | CommunicationBus | Message channels | Discord, Slack, email |
| WISE_AUTHORITY | WiseBus | Domain expertise | Human experts, specialized oracles |

---

## Required Files

### 1. `manifest.json` - Adapter Metadata

```json
{
  "module": {
    "name": "your_adapter",
    "version": "1.0.0",
    "description": "What this adapter does and who it serves",
    "author": "Your Name"
  },
  "services": [
    {
      "type": "TOOL",
      "priority": "NORMAL",
      "class": "your_adapter.tool_service.YourToolService",
      "capabilities": ["tool:your_feature", "execute_tool", "get_available_tools"]
    }
  ],
  "capabilities": ["tool:your_feature"],
  "dependencies": {
    "protocols": ["ciris_engine.protocols.services.ToolService"],
    "external_packages": ["some-sdk>=1.0.0"]
  }
}
```

### 2. `adapter.py` - Main Adapter Class

```python
from ciris_engine.logic.adapters.base import Service
from ciris_engine.logic.registries.base import Priority
from ciris_engine.schemas.adapters import AdapterServiceRegistration
from ciris_engine.schemas.runtime.enums import ServiceType

class YourAdapter(Service):
    """Your adapter description."""

    def __init__(self, runtime: Any, context: Optional[Any] = None, **kwargs: Any):
        super().__init__(config=kwargs.get("adapter_config"))
        self.runtime = runtime
        self.tool_service = YourToolService()

    def get_services_to_register(self) -> List[AdapterServiceRegistration]:
        return [
            AdapterServiceRegistration(
                service_type=ServiceType.TOOL,
                provider=self.tool_service,
                priority=Priority.NORMAL,
                capabilities=["tool:your_feature"],
            )
        ]

    async def start(self) -> None:
        await self.tool_service.start()

    async def stop(self) -> None:
        await self.tool_service.stop()

    async def run_lifecycle(self, agent_task: Any) -> None:
        try:
            await agent_task
        finally:
            await self.stop()

# CRITICAL: Export as Adapter for dynamic loading
Adapter = YourAdapter
```

### 3. `__init__.py` - Package Exports

```python
from .adapter import YourAdapter

# CRITICAL: Must export Adapter
Adapter = YourAdapter

__all__ = ["Adapter", "YourAdapter"]
```

---

## Tool Service Implementation

### Tool Definitions with ToolInfo

Every tool needs comprehensive metadata:

```python
from ciris_engine.schemas.adapters.tools import (
    ToolInfo, ToolParameterSchema, ToolDocumentation,
    ToolDMAGuidance, ToolGotcha, UsageExample
)

TOOL_DEFINITIONS: Dict[str, ToolInfo] = {
    "your_tool": ToolInfo(
        name="your_tool",
        description="Clear description of what it does",
        parameters=ToolParameterSchema(
            type="object",
            properties={
                "param1": {"type": "string", "description": "What this param does"},
            },
            required=["param1"],
        ),
        documentation=ToolDocumentation(
            quick_start="One-line usage example",
            detailed_instructions="Full documentation...",
            examples=[
                UsageExample(
                    title="Common use case",
                    description="When to use this",
                    code='{"param1": "value"}'
                ),
            ],
            gotchas=[
                ToolGotcha(
                    title="Watch out for this",
                    description="Common mistake and how to avoid it",
                    severity="warning"
                ),
            ],
        ),
        dma_guidance=ToolDMAGuidance(
            requires_approval=False,  # advisory only — does NOT gate execution (#942)
            min_confidence=0.8,
            when_not_to_use="Situations where this tool is inappropriate",
            ethical_considerations="Ethical implications to consider",
            prerequisite_actions=["Confirm with user first"],
            followup_actions=["Log the result"],
        ),
    ),
}
```

### Numbers and Their Units

A number goes from the person through the model and its checks to your device, and back. Everybody has to read the same
in it.

- What a person would say in percent is in percent, 0 to 100. Convert it in your adapter.
- Every other number names its unit in its description: kelvin, seconds, °C.
- What you return has the names and units of what you take, and one number per property.

Home Assistant keeps brightness as 0 to 255. Told as 77, 30 percent was taken for 77 percent, and the lamp ended at 12
(CIRISAgent#1521). `ciris_adapters/home_assistant/schemas.py` (`in_our_units`) shows the conversion.

### Keys a Person Gives in the Chat

An API key somebody writes into a chat never reaches the model; it sees a reference. If your tool asks another service and
needs such a key (in a header, say), set `takes_keys=True` in its `ToolInfo`, and the value is filled in as the tool runs.
Leave it out where a tool writes down, sends or shows what it is given: there the key is only named. Never log the
parameters of a tool that takes keys. See `docs/SECRETS_MANAGEMENT.md`.

### Context Enrichment

Tools can auto-run during context gathering to provide situational awareness:

```python
"get_status": ToolInfo(
    name="get_status",
    description="Get current system status for context awareness",
    parameters=ToolParameterSchema(type="object", properties={}, required=[]),
    # Mark for automatic execution during context gathering
    context_enrichment=True,
    # Default parameters when run for enrichment
    context_enrichment_params={"include_details": False},
)
```

Parameters that begin with `_` are for the engine:

- `_cache_ttl`: for how many seconds an answer is good (30 to 900).
- `_when_asked`: the tool tells somebody outside something of the person, their place for instance. It is then run when a
  person asks to look again (`GET /v1/system/adapters/context-enrichment?refresh=true`), and by no start and no thought.
- `_info_only`: only the description is shown, and the tool isn't run.

**When to use context enrichment:**
- Status/state queries (account balance, device states, system health)
- List operations (available devices, accounts, items)
- Anything the agent needs to know to make informed decisions

**When NOT to use context enrichment:**
- Destructive actions (sends, deletes, modifications)
- Expensive operations (long-running queries)
- Privacy-sensitive data (unless necessary)

### ToolServiceProtocol Methods

Every tool service must implement:

```python
async def execute_tool(self, tool_name: str, parameters: Dict[str, Any],
                       context: Optional[Dict[str, Any]] = None) -> ToolExecutionResult
async def get_available_tools(self) -> List[str]
async def get_tool_info(self, tool_name: str) -> Optional[ToolInfo]
async def get_all_tool_info(self) -> List[ToolInfo]
async def get_tool_schema(self, tool_name: str) -> Optional[ToolParameterSchema]
async def validate_parameters(self, tool_name: str, parameters: Dict[str, Any]) -> bool
async def get_tool_result(self, correlation_id: str, timeout: float = 30.0) -> Optional[ToolExecutionResult]
def get_service_metadata(self) -> Dict[str, Any]  # For DSAR/data discovery
```

---

## DMA Guidance: The Ethics Pipeline

> ### ⚠️ Nothing on `ToolDMAGuidance` is enforced
>
> Read this before the field docs below. `ToolDMAGuidance` is **advisory prompt
> content**. It shapes what the model is told; it does not constrain what the
> runtime will do. There is no interception between action selection and
> dispatch that consults any field on it. Tracked as
> [#942](https://github.com/CIRISAI/CIRISAgent/issues/942); the full picture is
> in `FSD/THREAT_MODEL_2.9.7.md`.

### `requires_approval`

Set `True` for actions that:
- Have financial consequences (`send_money`)
- Are irreversible (`delete`, `ban`)
- Affect others (`send_message` to external parties)
- Access sensitive data (`get_medical_records`)

**What `True` actually does — the complete list:**

1. `ciris_engine/logic/dma/tsaspdma.py:247` appends the line
   `**⚠️ Requires wise authority approval**` to the action-selection prompt.
2. `ciris_engine/logic/services/tool/tool_disclosure.py:118` adds a
   `REQUIRES_APPROVAL` capability label to the first-run consent disclosure the
   operator sees in the setup wizard.

**What it does not do:** it does not trigger the Wise Authority deferral
workflow, does not create an approval record, does not interpose a human, and
does not block dispatch. No handler, bus, or conscience reads it. A model that
selects a `requires_approval=True` tool executes that tool immediately.

One shipped tool sets it — `shell_command`
(`ciris_engine/logic/adapters/cli/cli_tools.py:492`) — and it has never gated it.
Skills generated by the skill-import wizard default it to `True`
(`logic/services/skill_import/builder.py:348`), into the same dead field.

Set it anyway: it is honest metadata and it is what #942 will make load-bearing.
But **design your adapter as though the tool will run the instant the model
picks it**, because that is what happens today. If your tool needs a real gate,
it needs a deterministic one on its own execution path — the pattern to copy is
the budget envelope in `FSD/BUDGET_ENVELOPE.md`, which sits in
`_execute_send_money` and denies by default.

### `min_confidence`

Intended as the minimum confidence score (0.0-1.0) for the ASPDMA to select this
tool. **It is currently read by nothing** — not the DMA, not the handler, and
not even the prompt renderer (`_format_dma_guidance` renders
`when_not_to_use`, `ethical_considerations`, `prerequisite_actions` and
`requires_approval`, and skips `min_confidence` and `followup_actions`). Its only
non-test reference is `logic/services/skill_import/builder.py:534`, which
codegens the literal back into generated adapter source. Also #942.

The conventional values below describe the intent, not an enforced behaviour:
- 0.7-0.8: Low-risk, easily reversible actions
- 0.85-0.9: Medium-risk, important actions
- 0.95+: High-risk, financial/destructive actions

### `ethical_considerations`

Document the ethical implications:
```python
ethical_considerations="This tool sends money. Verify recipient identity. "
                       "Confirm amount. Check for duplicate transactions. "
                       "Consider impact on recipient if amount is incorrect."
```

---

## Data Source Declaration (GDPR/DSAR)

If your adapter accesses personal data, declare it:

```python
def get_service_metadata(self) -> Dict[str, Any]:
    return {
        "data_source": True,
        "data_source_type": "payment_provider",  # sql, rest, api, etc.
        "contains_pii": True,
        "gdpr_applicable": True,
        "connector_id": "your_adapter",
        "data_retention_days": 90,
        "encryption_at_rest": True,
    }
```

This enables DSAR orchestration to discover what data your adapter holds.

---

## Configuration: No `Dict[str, Any]`

The Three Rules apply:
1. **No Untyped Dicts**: Use Pydantic models
2. **No Bypass Patterns**: Same rules everywhere
3. **No Exceptions**: No special cases

```python
# BAD
config: Dict[str, Any] = {"api_key": "...", "timeout": 30}

# GOOD
class YourAdapterConfig(BaseModel):
    api_key: SecretStr
    timeout: int = Field(default=30, ge=1, le=300)
    enabled: bool = True
```

### Environment Variables

Configuration should read from environment:

```python
def _load_config_from_env(self) -> YourAdapterConfig:
    return YourAdapterConfig(
        api_key=os.getenv("YOUR_ADAPTER_API_KEY"),
        timeout=int(os.getenv("YOUR_ADAPTER_TIMEOUT", "30")),
    )
```

---

## Interactive Configuration (Optional)

For adapters that need setup wizards:

### Step Types

| Type | Purpose | Example |
|------|---------|---------|
| `discovery` | Find services on network | mDNS scan for Home Assistant |
| `oauth` | OAuth2 authentication | Google Sign-In |
| `select` | Choose from options | Select devices to control |
| `input` | Manual configuration | API URL, credentials |
| `confirm` | Review and apply | Final confirmation |

### ConfigurableAdapterProtocol

```python
class YourConfigurableAdapter:
    async def discover(self, discovery_type: str) -> List[Dict[str, Any]]:
        """Discover instances."""
        ...

    async def get_oauth_url(self, base_url: str, state: str) -> str:
        """Generate OAuth URL."""
        ...

    async def handle_oauth_callback(self, code: str, state: str, base_url: str):
        """Exchange OAuth code for tokens."""
        ...

    async def get_config_options(self, step_id: str, context: Dict[str, Any]):
        """Get options for select steps."""
        ...

    async def validate_config(self, config: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """Validate before applying."""
        ...

    async def apply_config(self, config: Dict[str, Any]) -> bool:
        """Apply configuration."""
        ...
```

---

## Testing

### Load Your Adapter

```bash
# With API adapter
python main.py --adapter api --adapter your_adapter

# Test configuration via API
curl -X POST http://localhost:8000/v1/system/adapters/your_adapter/load \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"config": {...}}'
```

### Write Unit Tests

```python
import pytest
from your_adapter import YourToolService

@pytest.fixture
def tool_service():
    return YourToolService()

async def test_execute_tool_success(tool_service):
    result = await tool_service.execute_tool(
        "your_tool",
        {"param1": "value"}
    )
    assert result.success
    assert result.status == ToolExecutionStatus.COMPLETED

async def test_context_enrichment_tool(tool_service):
    # Context enrichment tools should work with default params
    tool_info = await tool_service.get_tool_info("get_status")
    assert tool_info.context_enrichment is True

    result = await tool_service.execute_tool(
        "get_status",
        tool_info.context_enrichment_params or {}
    )
    assert result.success
```

---

## Checklist

Before submitting your adapter:

- [ ] `manifest.json` with complete metadata
- [ ] `adapter.py` exports `Adapter` class
- [ ] `__init__.py` exports `Adapter`
- [ ] All tools have `ToolInfo` with documentation and DMA guidance
- [ ] Context enrichment enabled for status/list tools
- [ ] Pydantic models for all configuration (no `Dict[str, Any]`)
- [ ] `get_service_metadata()` declares data sources
- [ ] `requires_approval=True` for destructive/financial tools (a gate since #942:
      such a tool runs only after a Wise Authority has approved it for that task)
- [ ] Numbers in the unit a person would say, the same in parameters and results
- [ ] Unit tests for all tools
- [ ] README.md documenting purpose and usage
- [ ] Consider: Does this serve equitable access?

---

## Examples

### Reference Implementations

| Adapter | Location | Features |
|---------|----------|----------|
| Sample | `ciris_adapters/sample_adapter/` | All patterns, QA testing |
| Home Assistant | `ciris_adapters/home_assistant/` | Device control, context enrichment |

---

## Design for Global Access

Adapters should work for users regardless of their resources or location:

- **Currency agnostic**: Accept ETB, KES, USDC - don't assume USD
- **Bandwidth conscious**: Work on slow connections
- **Offline capable**: Graceful degradation when connectivity fails
- **Low resource**: Target 4GB RAM, budget hardware

Test with your most constrained users, not your most privileged.

---

*CIRIS L3C*
