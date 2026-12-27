"""An agent is stopped without being asked only at stewardship tiers 1 and 2 (CC 7.5.5). It was a comment before."""

from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml
from pydantic import ValidationError

from ciris_engine.schemas.config.agent import AgentTemplate

TEMPLATES = Path(__file__).resolve().parents[3] / "ciris_engine" / "ciris_templates"


def _scout(tier: Optional[int], mode: str) -> Dict[str, Any]:
    data: Dict[str, Any] = yaml.safe_load((TEMPLATES / "scout.yaml").read_text(encoding="utf-8"))
    data["cognitive_state_behaviors"]["shutdown"]["mode"] = mode
    if tier is None:
        del data["stewardship"]
    else:
        data["stewardship"]["stewardship_tier"] = tier
    return data


@pytest.mark.parametrize("tier", [1, 2])
def test_tiers_1_and_2_may(tier: int) -> None:
    template = AgentTemplate(**_scout(tier, "instant"))
    assert template.cognitive_state_behaviors is not None
    assert template.cognitive_state_behaviors.shutdown.mode == "instant"


@pytest.mark.parametrize("tier", [3, 4, 5, 0, None])
def test_every_other_template_is_refused(tier: Optional[int]) -> None:
    with pytest.raises(ValidationError, match="only stewardship tiers 1 and 2 allow"):
        AgentTemplate(**_scout(tier, "instant"))


@pytest.mark.parametrize("mode", ["always_consent", "conditional"])
def test_an_agent_that_is_asked_may_have_any_tier(mode: str) -> None:
    assert AgentTemplate(**_scout(5, mode)).stewardship.stewardship_tier == 5  # type: ignore[union-attr]


def test_every_template_that_comes_with_ciris_keeps_the_rule() -> None:
    paths = sorted(TEMPLATES.glob("*.yaml"))
    assert len(paths) >= 9
    for path in paths:
        AgentTemplate(**yaml.safe_load(path.read_text(encoding="utf-8")))
