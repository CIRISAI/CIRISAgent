"""The QA harness's debug.ciris.* properties on Android (mobile_main.apply_harness_properties).

An Android app takes no environment from `am start`, so the harness writes system properties: the node's identity
TTL and the mock LLM. They are honoured only on a debuggable build, only with valid values, and never over a value
the environment already has.
"""

from typing import Dict

import pytest

from android.app.src.main.python import mobile_main as mm  # conftest maps this to apps/android's mobile_main.py

DEBUG = (True, "test: debuggable")
RELEASE = (False, "test: release")


def _props(**values: str):
    table: Dict[str, str] = {mm.HARNESS_TTL_PROP: values.get("ttl", ""), mm.HARNESS_MOCK_LLM_PROP: values.get("mock", "")}
    return lambda name: table.get(name, "")


def test_honoured_on_a_debuggable_build(caplog: pytest.LogCaptureFixture) -> None:
    env: Dict[str, str] = {}
    with caplog.at_level("INFO"):
        applied = mm.apply_harness_properties(env, _props(ttl="2700", mock="true"), DEBUG)
    assert env == {"CIRIS_NODE_IDENTITY_TTL_S": "2700", "CIRIS_MOCK_LLM": "true"}
    assert applied == ["CIRIS_NODE_IDENTITY_TTL_S", "CIRIS_MOCK_LLM"]
    # each honoured property is logged with its name and value: an accidental mock is never silent
    assert "debug.ciris.node_identity_ttl_s=2700" in caplog.text
    assert "debug.ciris.mock_llm=true" in caplog.text


def test_mock_llm_accepts_1() -> None:
    env: Dict[str, str] = {}
    mm.apply_harness_properties(env, _props(mock="1"), DEBUG)
    assert env == {"CIRIS_MOCK_LLM": "true"}


def test_ignored_on_a_release_build() -> None:
    env: Dict[str, str] = {}
    assert mm.apply_harness_properties(env, _props(ttl="2700", mock="true"), RELEASE) == []
    assert env == {}


@pytest.mark.parametrize("ttl", ["599", "0", "-700", "2700.5", "abc", " 900x"])
def test_a_bad_ttl_is_ignored(ttl: str) -> None:
    env: Dict[str, str] = {}
    assert mm.apply_harness_properties(env, _props(ttl=ttl), DEBUG) == []
    assert env == {}


@pytest.mark.parametrize("mock", ["yes", "True", "on", "false", "0", "2"])
def test_a_bad_mock_value_is_ignored(mock: str) -> None:
    env: Dict[str, str] = {}
    assert mm.apply_harness_properties(env, _props(mock=mock), DEBUG) == []
    assert env == {}


def test_an_existing_environment_variable_wins() -> None:
    env = {"CIRIS_NODE_IDENTITY_TTL_S": "86400", "CIRIS_MOCK_LLM": "false"}
    assert mm.apply_harness_properties(env, _props(ttl="2700", mock="true"), DEBUG) == []
    assert env == {"CIRIS_NODE_IDENTITY_TTL_S": "86400", "CIRIS_MOCK_LLM": "false"}


def test_no_properties_means_no_build_check(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise AssertionError("the build check runs only when a property is set")

    monkeypatch.setattr(mm, "_build_is_debuggable", boom)
    assert mm.apply_harness_properties({}, _props(), None) == []


def test_the_package_name_is_the_fallback_check(monkeypatch: pytest.MonkeyPatch) -> None:
    # off-device there is no Chaquopy `java` bridge, so the package name decides
    monkeypatch.setattr(mm, "ANDROID_PACKAGE_NAME", "ai.ciris.mobile.debug")
    assert mm._build_is_debuggable() == (True, "package name 'ai.ciris.mobile.debug'")
    monkeypatch.setattr(mm, "ANDROID_PACKAGE_NAME", "ai.ciris.mobile")
    assert mm._build_is_debuggable()[0] is False


def test_the_harness_host_sets_the_properties_this_reads() -> None:
    from tools.qa_runner import harness_adapters as ha

    assert ha.ANDROID_PROPS["CIRIS_NODE_IDENTITY_TTL_S"] == mm.HARNESS_TTL_PROP
    assert dict(ha.android_props({}, "qa"))[mm.HARNESS_MOCK_LLM_PROP] == "true"
