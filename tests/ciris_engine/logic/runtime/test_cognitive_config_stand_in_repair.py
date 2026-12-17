"""An upgraded Ally kept the no-template stand-in and ran a shutdown decision on every stop (2026-12-16)."""

from types import SimpleNamespace
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, patch

import pytest

from ciris_engine.logic.processors.support.shutdown_condition_evaluator import ShutdownConditionEvaluator
from ciris_engine.logic.runtime.config_migration import (
    migrate_cognitive_state_behaviors_to_graph,
    no_template_cognitive_behaviors,
)
from ciris_engine.schemas.config.cognitive_state_behaviors import CognitiveStateBehaviors
from ciris_engine.schemas.processors.context import ProcessorContext

#: The row found on an upgraded home, 3.0.11.
STORED_STAND_IN: Dict[str, Any] = {
    "dream": {"auto_schedule": True, "enabled": True, "min_interval_hours": 6, "rationale": None},
    "play": {"enabled": True, "rationale": None},
    "shutdown": {
        "instant_shutdown_otherwise": False,
        "mode": "always_consent",
        "rationale": None,
        "require_consent_when": [],
    },
    "solitude": {"enabled": True, "rationale": None},
    "state_preservation": {"enabled": True, "rationale": None, "resume_silently": False},
    "wakeup": {"enabled": False, "rationale": "No template loaded - ally-style seamless startup"},
}


async def _migrate(stored: Optional[Dict[str, Any]], agent_id: str = "Ally") -> Optional[CognitiveStateBehaviors]:
    """Run the migration as an upgraded home does (identity stored, no template loaded); return what it saved."""
    entry = SimpleNamespace(value=SimpleNamespace(dict_value=stored)) if stored else None
    config_service = SimpleNamespace(get_config=AsyncMock(return_value=entry), set_config=AsyncMock())
    runtime = SimpleNamespace(
        service_initializer=SimpleNamespace(config_service=config_service),
        identity_manager=SimpleNamespace(agent_template=None),
        agent_identity=SimpleNamespace(agent_id=agent_id),
        essential_config=SimpleNamespace(default_template="default"),
    )
    with patch("ciris_engine.logic.setup.first_run.is_first_run", return_value=False):
        await migrate_cognitive_state_behaviors_to_graph(runtime)
    if not config_service.set_config.called:
        return None
    return CognitiveStateBehaviors.model_validate(config_service.set_config.call_args.kwargs["value"])


async def _needs_a_shutdown_thought(behaviors: CognitiveStateBehaviors) -> bool:
    required, _ = await ShutdownConditionEvaluator().requires_consent(behaviors, ProcessorContext(origin="shutdown"))
    return required


@pytest.mark.asyncio
async def test_the_stand_in_is_what_makes_the_shutdown_thought() -> None:
    assert await _needs_a_shutdown_thought(CognitiveStateBehaviors.model_validate(STORED_STAND_IN))


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [STORED_STAND_IN, None], ids=["stand-in saved", "nothing saved"])
async def test_an_upgraded_ally_gets_its_template(stored: Optional[Dict[str, Any]]) -> None:
    saved = await _migrate(stored)
    assert saved is not None
    assert saved.shutdown.mode == "conditional" and saved.dream.auto_schedule is False
    assert not await _needs_a_shutdown_thought(saved)


@pytest.mark.asyncio
async def test_a_config_anyone_changed_is_left_alone() -> None:
    changed = {**STORED_STAND_IN, "play": {"enabled": False, "rationale": None}}
    assert await _migrate(changed) is None


@pytest.mark.asyncio
async def test_another_agents_template_is_not_used() -> None:
    assert await _migrate(STORED_STAND_IN, agent_id="Echo") == no_template_cognitive_behaviors()
