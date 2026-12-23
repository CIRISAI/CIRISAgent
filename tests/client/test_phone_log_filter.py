"""A phone's node logs at INFO unless someone asks for more.

The Android entry point set `ciris_edge=debug,leviculum=debug,reticulum_core=debug`. At debug the transport emits
an event per packet (`[leviculum_core::pkt] event="PKT_TX"`, seen on a real iPhone at one per millisecond), and
every layer formats an admitted event before Python drops it by level: a real cost on a call's media path.

Both phone entry points now default RUST_LOG to INFO for every target. An explicit RUST_LOG (environment or .env)
still wins; a packet trace is asked for through `debug.ciris.rust_log`, on a debuggable Android build only.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Callable, Dict, Iterator
from unittest.mock import patch

import pytest
from android.app.src.main.python import mobile_main as mm  # conftest maps this to apps/android's mobile_main.py

from ciris_engine.logic.utils.substrate_logging import DEFAULT_SUBSTRATE_LOG_FILTER, PHONE_RUST_LOG

_IOS_SRC = Path(__file__).resolve().parents[2] / "apps/ios/Resources/app/ciris_ios/ios_main.py"
_spec = importlib.util.spec_from_file_location("ios_main_for_log_filter", _IOS_SRC)
assert _spec is not None and _spec.loader is not None
ios_main = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ios_main)

DEBUG = (True, "test: debuggable")
RELEASE = (False, "test: release")
PACKET_TRACE = "info,leviculum=debug,reticulum_core=debug"


@pytest.fixture
def environment() -> Iterator[None]:
    """Both entry points write os.environ directly; put it back."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _prop(value: str) -> Callable[[str], str]:
    return lambda name: value if name == mm.HARNESS_RUST_LOG_PROP else ""


# ── the default ─────────────────────────────────────────────────────────────


def test_the_phone_default_admits_nothing_below_info() -> None:
    levels = {part.rpartition("=")[2] for part in PHONE_RUST_LOG.split(",")}
    assert levels == {"info"}, f"a phone's default filter must be INFO for every target, not {PHONE_RUST_LOG!r}"
    assert "debug" not in PHONE_RUST_LOG and "trace" not in PHONE_RUST_LOG
    # The transport targets that logged a line per packet are named, at info.
    for target in ("leviculum", "reticulum_core", "ciris_edge"):
        assert f"{target}=info" in PHONE_RUST_LOG


def test_desktop_and_server_keep_their_own_default() -> None:
    assert DEFAULT_SUBSTRATE_LOG_FILTER.startswith("warn,ciris_persist=info,ciris_server=info,ciris_edge=info")
    assert DEFAULT_SUBSTRATE_LOG_FILTER != PHONE_RUST_LOG
    assert "debug" not in DEFAULT_SUBSTRATE_LOG_FILTER and "trace" not in DEFAULT_SUBSTRATE_LOG_FILTER


def _android_setup(tmp_path: Path, getprop: Callable[[str], str], debuggable: bool) -> None:
    home = tmp_path / "ciris"
    (home / "data").mkdir(parents=True)
    os.environ["ANDROID_DATA"] = str(tmp_path / "data")
    with (
        patch("ciris_engine.logic.utils.path_resolution.ensure_ciris_home_env", return_value=home),
        patch("ciris_engine.logic.utils.path_resolution.get_data_dir", return_value=home / "data"),
        patch("ciris_engine.logic.utils.path_resolution.get_logs_dir", return_value=home / "logs"),
        patch.object(mm, "_getprop", getprop),
        patch.object(mm, "_build_is_debuggable", lambda: (debuggable, "test")),
    ):
        # The default argument was bound when the module was loaded: hand the stand-in to the real call.
        real = mm.apply_harness_properties
        with patch.object(mm, "apply_harness_properties", lambda environ: real(environ, getprop)):
            mm.setup_android_environment()


def test_android_defaults_to_info(tmp_path: Path, environment: None) -> None:
    os.environ.pop("RUST_LOG", None)
    _android_setup(tmp_path, _prop(""), debuggable=False)
    assert os.environ["RUST_LOG"] == PHONE_RUST_LOG
    assert "=debug" not in os.environ["RUST_LOG"]


def test_android_keeps_an_explicit_rust_log(tmp_path: Path, environment: None) -> None:
    os.environ["RUST_LOG"] = "warn"
    _android_setup(tmp_path, _prop(PACKET_TRACE), debuggable=True)
    assert os.environ["RUST_LOG"] == "warn"


def test_android_takes_rust_log_from_the_homes_env_file(tmp_path: Path, environment: None) -> None:
    os.environ.pop("RUST_LOG", None)
    home = tmp_path / "ciris"
    home.mkdir()
    (home / ".env").write_text('RUST_LOG="info,ciris_edge=debug"\n')
    _android_setup(tmp_path, _prop(""), debuggable=False)
    assert os.environ["RUST_LOG"] == "info,ciris_edge=debug"


def test_on_a_debuggable_android_build_the_property_raises_it(tmp_path: Path, environment: None) -> None:
    os.environ.pop("RUST_LOG", None)
    _android_setup(tmp_path, _prop(PACKET_TRACE), debuggable=True)
    assert os.environ["RUST_LOG"] == PACKET_TRACE


def test_on_a_release_android_build_the_property_is_ignored(tmp_path: Path, environment: None) -> None:
    """The negative: a release build never takes its log filter from a system property."""
    os.environ.pop("RUST_LOG", None)
    _android_setup(tmp_path, _prop(PACKET_TRACE), debuggable=False)
    assert os.environ["RUST_LOG"] == PHONE_RUST_LOG


# ── the property itself ─────────────────────────────────────────────────────


def test_the_property_is_honoured_and_logged_on_a_debuggable_build(caplog: pytest.LogCaptureFixture) -> None:
    env: Dict[str, str] = {}
    with caplog.at_level("INFO"):
        applied = mm.apply_harness_properties(env, _prop(PACKET_TRACE), DEBUG)
    assert applied == ["RUST_LOG"] and env == {"RUST_LOG": PACKET_TRACE}
    assert f"debug.ciris.rust_log={PACKET_TRACE}" in caplog.text


def test_the_property_is_refused_on_a_release_build(caplog: pytest.LogCaptureFixture) -> None:
    env: Dict[str, str] = {}
    with caplog.at_level("WARNING"):
        assert mm.apply_harness_properties(env, _prop(PACKET_TRACE), RELEASE) == []
    assert env == {} and "not a debuggable build" in caplog.text


def test_the_property_never_beats_the_environment() -> None:
    env = {"RUST_LOG": "warn"}
    assert mm.apply_harness_properties(env, _prop(PACKET_TRACE), DEBUG) == []
    assert env == {"RUST_LOG": "warn"}


@pytest.mark.parametrize("value", ["info; rm -rf /", "info leviculum=debug", "$(id)", "x" * 401])
def test_a_value_that_is_not_a_filter_is_refused(value: str) -> None:
    env: Dict[str, str] = {}
    assert mm.apply_harness_properties(env, _prop(value), DEBUG) == []
    assert env == {}


# ── iOS ─────────────────────────────────────────────────────────────────────


def _ios_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "Documents" / "ciris"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ios_main.Path, "home", classmethod(lambda cls: tmp_path))
    for key in ("CIRIS_HOME", "CIRIS_DATA_DIR", "CIRIS_DB_PATH", "CIRIS_LOG_DIR"):
        os.environ.pop(key, None)
    ios_main.setup_ios_environment()
    return home


def test_an_iphone_defaults_to_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: None) -> None:
    os.environ.pop("RUST_LOG", None)
    _ios_setup(tmp_path, monkeypatch)
    assert os.environ["RUST_LOG"] == PHONE_RUST_LOG
    assert "=debug" not in os.environ["RUST_LOG"]


def test_an_iphone_keeps_rust_log_from_its_launch_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: None
) -> None:
    """The iOS debug channel: `devicectl ... --environment-variables`, as CIRIS_SLEEP_IN_BACKGROUND arrives."""
    os.environ["RUST_LOG"] = PACKET_TRACE
    _ios_setup(tmp_path, monkeypatch)
    assert os.environ["RUST_LOG"] == PACKET_TRACE


def test_an_iphone_takes_rust_log_from_the_homes_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: None
) -> None:
    os.environ.pop("RUST_LOG", None)
    home = tmp_path / "Documents" / "ciris"
    home.mkdir(parents=True)
    (home / ".env").write_text('RUST_LOG="warn"\n')
    _ios_setup(tmp_path, monkeypatch)
    assert os.environ["RUST_LOG"] == "warn"
