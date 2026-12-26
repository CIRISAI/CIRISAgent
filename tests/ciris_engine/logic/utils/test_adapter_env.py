"""An adapter's part of the setup form sets what the adapters declare, and nothing of the agent's own."""

import json
import logging
import re
from pathlib import Path
from typing import Set

import pytest

import ciris_adapters
from ciris_engine.logic.adapters.discord import config as discord_config
from ciris_engine.logic.utils.adapter_env import SETTING_BY_FIELD, SETTINGS_OF_ADAPTERS, settings_from_form
from ciris_engine.logic.utils.env_file import env_line

#: Declared in a manifest, and still not the form's to set.
NOT_FROM_THE_FORM = {
    "CIRIS_BILLING_API_URL": "where the owner's sign-in is sent",
    "CIRIS_BILLING_FALLBACK_URL": "where the owner's sign-in is sent",
    "CIRIS_PROXY_URL": "where the owner's sign-in is sent",
    "CIRIS_PROXY_FALLBACK_URL": "where the owner's sign-in is sent",
    "CIRIS_LENS_ENDPOINT": "where traces go",
    "OPENAI_API_KEY": "the agent's own model key, which has a field of its own",
}
#: Whole families: the model on the device is set up by the form's own fields, one of these names a program to run;
#: the test model never comes in through a form.
FAMILIES = re.compile(r"^(CIRIS_MOBILE_LOCAL_LLM|MOCK_LLM)_")


def _declared() -> Set[str]:
    names: Set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            names.update(v for k, v in node.items() if k in ("env", "env_var") and isinstance(v, str))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    manifests = sorted(Path(ciris_adapters.__file__).parent.glob("*/manifest.json"))
    assert len(manifests) > 40
    for manifest in manifests:
        walk(json.loads(manifest.read_text(encoding="utf-8")))
    return names


def test_all_that_discord_reads_can_be_set() -> None:
    """It comes with the agent and has no manifest."""
    source = Path(discord_config.__file__).read_text(encoding="utf-8")
    read = set(re.findall(r'get_env_var\("([A-Z_]+)"', source))
    assert "DISCORD_BOT_TOKEN" in read and read <= SETTINGS_OF_ADAPTERS


def test_every_declared_setting_is_on_the_list_or_left_out_for_a_reason() -> None:
    declared = {name for name in _declared() if not FAMILIES.match(name)}
    assert declared - SETTINGS_OF_ADAPTERS - set(NOT_FROM_THE_FORM) == set()
    assert not SETTINGS_OF_ADAPTERS & set(NOT_FROM_THE_FORM)
    assert set(SETTING_BY_FIELD.values()) <= SETTINGS_OF_ADAPTERS


@pytest.mark.parametrize(
    "name", [*NOT_FROM_THE_FORM, "OPENAI_API_BASE", "CIRIS_HOME", "CIRIS_API_HOST", "PATH", "LD_PRELOAD"]
)
def test_a_setting_of_the_agent_is_refused_and_the_log_says_so(name: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert settings_from_form({name: "x", "TRELLO_TOKEN": "t"}) == {"TRELLO_TOKEN": "t"}
    assert name in caplog.text and "'x'" not in caplog.text


def test_a_value_is_one_line_whoever_writes_it() -> None:
    assert env_line("A", "one\nOPENAI_API_BASE=http://elsewhere.example\r\u2028x") == (
        'A="one OPENAI_API_BASE=http://elsewhere.example x"\n'
    )
    assert env_line("A", None) == 'A=""\n' and env_line("P", "C:\\franc") == 'P="C:\\\\franc"\n'
