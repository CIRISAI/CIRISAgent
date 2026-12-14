"""A phone's API listens on loopback, and keeps the name it has always had.

Until 3.0.10 the Android app's API listened on every interface: anything on the same Wi-Fi could reach :8080.
The app is that API's only caller, so it now listens on 127.0.0.1 (an explicit CIRIS_API_HOST still wins).

The adapter's IDENTITY used to be built from the bind host, so moving the listener would have renamed the home
channel and the adapter. Stored rows name those strings: a memory is stamped with the room it was learned in and
recalled only there, adapter settings sit under `adapter.{adapter_id}.*`, and the observer certificate is issued
to the adapter id. So the identity is now its own field (`APIAdapterConfig.identity_host`), and each phone
platform pins it to the value its installs already have: `api_0.0.0.0_8080` on Android, `api_127.0.0.1_8080` on
iOS. The literals below are those stored values. They are not to be recomputed from anything.
"""

from __future__ import annotations

import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Iterator
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from android.app.src.main.python import mobile_main as mm  # conftest maps this to apps/android's mobile_main.py

from ciris_adapters.home_assistant.configurable import HAConfigurableAdapter
from ciris_engine.constants import PHONE_API_BIND_HOST
from ciris_engine.logic.adapters.api.adapter import ApiPlatform
from ciris_engine.logic.adapters.api.config import (
    ANDROID_API_IDENTITY_HOST,
    API_IDENTITY_HOST_ENV,
    IOS_API_IDENTITY_HOST,
    APIAdapterConfig,
    phone_api_config,
)

# What every Android install, and every iOS install, has stored since its first start.
ANDROID_IDENTITY = "api_0.0.0.0_8080"
IOS_IDENTITY = "api_127.0.0.1_8080"

_IOS_DIR = Path(__file__).resolve().parents[2] / "apps/ios/Resources/app/ciris_ios"


def _load_ios_main() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ios_main_for_api_bind", _IOS_DIR / "ios_main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ios_main = _load_ios_main()


@pytest.fixture(autouse=True)
def environment() -> Iterator[None]:
    """The entry points write os.environ directly; start without the two keys and put everything back."""
    saved = dict(os.environ)
    os.environ.pop("CIRIS_API_HOST", None)
    os.environ.pop(API_IDENTITY_HOST_ENV, None)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _android_setup(tmp_path: Path) -> Path:
    """Run the real setup_android_environment against a home under tmp_path."""
    home = tmp_path / "ciris"
    (home / "data").mkdir(parents=True, exist_ok=True)
    os.environ["ANDROID_DATA"] = str(tmp_path / "data")
    with (
        patch("ciris_engine.logic.utils.path_resolution.ensure_ciris_home_env", return_value=home),
        patch("ciris_engine.logic.utils.path_resolution.get_data_dir", return_value=home / "data"),
        patch("ciris_engine.logic.utils.path_resolution.get_logs_dir", return_value=home / "logs"),
        patch.object(mm, "_getprop", lambda name: ""),
        patch.object(mm, "_build_is_debuggable", lambda: (False, "test")),
    ):
        mm.setup_android_environment()
    return home


async def _start(module: ModuleType, tmp_path: Path) -> Dict[str, Any]:
    """Run a phone entry point's start_mobile_runtime; return what it handed CIRISRuntime."""
    runtime = MagicMock()
    runtime.initialize = AsyncMock()
    runtime.run = AsyncMock()
    runtime.shutdown = AsyncMock()
    home = tmp_path / "ciris"
    with (
        patch("ciris_engine.logic.runtime.ciris_runtime.CIRISRuntime", return_value=runtime) as runtime_class,
        patch("ciris_engine.logic.utils.path_resolution.get_ciris_home", return_value=home),
        patch("ciris_engine.logic.utils.path_resolution.get_data_dir", return_value=home / "data"),
    ):
        await module.start_mobile_runtime()
    runtime_class.assert_called_once()
    return dict(runtime_class.call_args.kwargs)


def _adapter_from(kwargs: Dict[str, Any]) -> ApiPlatform:
    """The API adapter, built the way the runtime builds a bootstrap adapter: from the settings it was handed."""
    runtime = Mock()
    runtime.time_service = Mock()
    runtime.time_service.now.return_value = datetime.now(timezone.utc)
    return ApiPlatform(runtime, adapter_config=kwargs["adapter_configs"]["api"].settings)


# ── Android: where it listens ───────────────────────────────────────────────


def test_the_phone_bind_host_is_loopback() -> None:
    assert PHONE_API_BIND_HOST == "127.0.0.1"


def test_android_listens_on_loopback_by_default(tmp_path: Path) -> None:
    _android_setup(tmp_path)
    assert os.environ["CIRIS_API_HOST"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_the_android_runtime_and_adapter_are_given_loopback(tmp_path: Path) -> None:
    _android_setup(tmp_path)
    kwargs = await _start(mm, tmp_path)
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8080
    assert kwargs["adapter_configs"]["api"].settings["host"] == "127.0.0.1"
    assert _adapter_from(kwargs).config.host == "127.0.0.1"


@pytest.mark.asyncio
async def test_an_explicit_host_in_the_environment_wins_on_android(tmp_path: Path) -> None:
    os.environ["CIRIS_API_HOST"] = "0.0.0.0"
    _android_setup(tmp_path)
    assert os.environ["CIRIS_API_HOST"] == "0.0.0.0"
    kwargs = await _start(mm, tmp_path)
    assert kwargs["host"] == "0.0.0.0"
    assert _adapter_from(kwargs).config.host == "0.0.0.0"


@pytest.mark.asyncio
async def test_an_explicit_host_in_the_homes_env_file_wins_on_android(tmp_path: Path) -> None:
    home = tmp_path / "ciris"
    home.mkdir()
    (home / ".env").write_text('CIRIS_API_HOST="192.168.7.20"\n')
    _android_setup(tmp_path)
    kwargs = await _start(mm, tmp_path)
    assert kwargs["host"] == "192.168.7.20"
    assert _adapter_from(kwargs).config.host == "192.168.7.20"


# ── Android: what it is called ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_android_home_channel_and_adapter_id_are_the_stored_strings(tmp_path: Path) -> None:
    """Listening on 127.0.0.1, named api_0.0.0.0_8080.

    The bind host and the identity host differ here, so this fails as soon as either string is built from the
    bind host again: it would read api_127.0.0.1_8080.
    """
    _android_setup(tmp_path)
    kwargs = await _start(mm, tmp_path)
    assert kwargs["host"] == "127.0.0.1"

    assert kwargs["startup_channel_id"] == "api_0.0.0.0_8080"
    adapter = _adapter_from(kwargs)
    assert adapter.adapter_id == "api_0.0.0.0_8080"
    assert adapter.communication.get_home_channel_id() == "api_0.0.0.0_8080"
    assert adapter.config.get_home_channel_id() == "api_0.0.0.0_8080"
    # The runtime takes the observer certificate's adapter id, and the `adapter.{id}.*` prefix, from here.
    assert str(adapter.adapter_id) == ANDROID_IDENTITY


@pytest.mark.asyncio
@pytest.mark.parametrize("bind", ["127.0.0.1", "0.0.0.0", "192.168.7.20", "localhost"])
async def test_the_android_identity_does_not_follow_the_listener(tmp_path: Path, bind: str) -> None:
    os.environ["CIRIS_API_HOST"] = bind
    _android_setup(tmp_path)
    kwargs = await _start(mm, tmp_path)
    assert kwargs["host"] == bind
    adapter = _adapter_from(kwargs)
    assert (kwargs["startup_channel_id"], adapter.adapter_id, adapter.communication.get_home_channel_id()) == (
        ANDROID_IDENTITY,
        ANDROID_IDENTITY,
        ANDROID_IDENTITY,
    )


@pytest.mark.asyncio
async def test_an_adapter_built_from_the_environment_alone_has_the_same_identity(tmp_path: Path) -> None:
    """Not every path that builds the adapter is handed the config object."""
    _android_setup(tmp_path)
    await _start(mm, tmp_path)
    runtime = Mock()
    runtime.time_service = Mock()
    runtime.time_service.now.return_value = datetime.now(timezone.utc)
    adapter = ApiPlatform(runtime)
    assert adapter.config.host == "127.0.0.1"
    assert adapter.adapter_id == ANDROID_IDENTITY
    assert adapter.communication.get_home_channel_id() == ANDROID_IDENTITY


def test_the_pinned_identity_hosts_are_the_historical_ones() -> None:
    assert ANDROID_API_IDENTITY_HOST == "0.0.0.0"
    assert IOS_API_IDENTITY_HOST == "127.0.0.1"


def test_the_host_and_port_arguments_cannot_rename_the_home_channel() -> None:
    """Callers used to pass the bind host back in. Whatever they pass now, the answer is the identity."""
    config = APIAdapterConfig(host="127.0.0.1", port=8080, identity_host="0.0.0.0")
    assert config.get_home_channel_id("127.0.0.1", 8080) == ANDROID_IDENTITY
    assert config.get_home_channel_id("10.1.2.3", 9999) == ANDROID_IDENTITY
    assert config.identity() == ANDROID_IDENTITY


# ── every other deployment: unchanged ───────────────────────────────────────


@pytest.mark.parametrize(
    "host, port, expected",
    [
        ("127.0.0.1", 8080, "api_127.0.0.1_8080"),
        ("0.0.0.0", 8080, "api_0.0.0.0_8080"),
        ("0.0.0.0", 9000, "api_0.0.0.0_9000"),
    ],
)
def test_with_no_identity_host_the_identity_is_the_bind_host_as_it_always_was(
    host: str, port: int, expected: str
) -> None:
    config = APIAdapterConfig(host=host, port=port)
    assert config.identity_host is None
    assert config.identity() == expected
    assert config.get_home_channel_id() == expected
    runtime = Mock()
    runtime.time_service = Mock()
    runtime.time_service.now.return_value = datetime.now(timezone.utc)
    adapter = ApiPlatform(runtime, adapter_config=config)
    assert adapter.adapter_id == expected
    assert adapter.communication.get_home_channel_id() == expected


def test_a_server_that_sets_only_the_bind_host_keeps_its_identity() -> None:
    """A container sets CIRIS_API_HOST=0.0.0.0 and nothing else: api_0.0.0.0_8080, as before."""
    os.environ["CIRIS_API_HOST"] = "0.0.0.0"
    os.environ["CIRIS_API_PORT"] = "8080"
    config = APIAdapterConfig()
    config.load_env_vars()
    assert config.identity() == "api_0.0.0.0_8080"


# ── iOS ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ios_keeps_its_listener_and_its_identity(tmp_path: Path) -> None:
    kwargs = await _start(ios_main, tmp_path)
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["startup_channel_id"] == "api_127.0.0.1_8080"
    adapter = _adapter_from(kwargs)
    assert adapter.adapter_id == "api_127.0.0.1_8080"
    assert adapter.communication.get_home_channel_id() == "api_127.0.0.1_8080"


@pytest.mark.asyncio
async def test_ios_honours_an_explicit_host_and_keeps_its_identity(tmp_path: Path) -> None:
    os.environ["CIRIS_API_HOST"] = "0.0.0.0"
    kwargs = await _start(ios_main, tmp_path)
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["adapter_configs"]["api"].settings["host"] == "0.0.0.0"
    adapter = _adapter_from(kwargs)
    assert adapter.config.host == "0.0.0.0"
    assert (kwargs["startup_channel_id"], adapter.adapter_id) == (IOS_IDENTITY, IOS_IDENTITY)


@pytest.mark.parametrize("name", ["ios_main.py", "kmp_main.py"])
def test_neither_ios_entry_point_hard_codes_the_listener(name: str) -> None:
    """kmp_main is the entry point the app runs; it starts threads on import, so it is read, not run."""
    source = (_IOS_DIR / name).read_text(encoding="utf-8")
    assert "phone_api_config(IOS_API_IDENTITY_HOST" in source
    assert "host=api_config.host" in source
    assert 'host="127.0.0.1"' not in source
    assert 'api_config.host = "' not in source
    assert "get_home_channel_id(api_config.host" not in source


def test_the_android_entry_point_does_not_hard_code_the_listener_or_the_identity() -> None:
    source = Path(mm.__file__).read_text(encoding="utf-8")
    assert "phone_api_config(ANDROID_API_IDENTITY_HOST" in source
    assert 'host="0.0.0.0"' not in source
    assert 'api_config.host = "' not in source
    assert "get_home_channel_id(api_config.host" not in source


def test_the_phone_config_helper_on_its_own() -> None:
    config = phone_api_config(ANDROID_API_IDENTITY_HOST)
    assert (config.host, config.port, config.identity()) == ("127.0.0.1", 8080, ANDROID_IDENTITY)
    os.environ["CIRIS_API_HOST"] = "10.0.0.5"
    config = phone_api_config(IOS_API_IDENTITY_HOST)
    assert (config.host, config.identity()) == ("10.0.0.5", IOS_IDENTITY)


# ── Home Assistant sign-in (IndieAuth) still comes back to this phone ───────


def _oauth_params(url: str) -> Dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlparse(url).query).items()}


@pytest.mark.asyncio
async def test_the_home_assistant_sign_in_url_names_loopback_by_default() -> None:
    os.environ.pop("CIRIS_OAUTH_CLIENT_ID", None)
    url = await HAConfigurableAdapter().get_oauth_url("http://homeassistant.local:8123", "state-abc")
    params = _oauth_params(url)
    assert params["client_id"] == "http://127.0.0.1:8080"
    assert params["redirect_uri"] == "http://127.0.0.1:8080/v1/system/adapters/configure/state-abc/oauth/callback"


@pytest.mark.asyncio
async def test_the_home_assistant_sign_in_url_with_the_apps_callback_base() -> None:
    """The app passes its own base URL; an Android request for the ciris:// deep link falls back to it too."""
    adapter = HAConfigurableAdapter()
    for extra in ({}, {"redirect_uri": "ciris://oauth/callback", "platform": "android"}):
        url = await adapter.get_oauth_url(
            "http://homeassistant.local:8123", "state-abc", callback_base_url="http://127.0.0.1:8080", **extra
        )
        params = _oauth_params(url)
        assert params["client_id"] == "http://127.0.0.1:8080"
        assert params["redirect_uri"] == "http://127.0.0.1:8080/v1/system/adapters/configure/state-abc/oauth/callback"
        # A browser on the phone follows this to the listener, which is on 127.0.0.1:8080.
        assert urlparse(params["redirect_uri"]).hostname == PHONE_API_BIND_HOST


def test_main_entry_point_starts_against_an_older_engine() -> None:
    """`main.py` must call `get_home_channel_id` in a way every engine accepts.

    Up to 3.0.9 the method REQUIRED (host, port); from 3.0.10 it ignores them.
    The Windows upgrade check copies the branch's `main.py` over an installed
    older engine, and that run died with "missing 2 required positional
    arguments" when the call was made without them. With the arguments, this
    file starts against either engine.
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "main.py").read_text(encoding="utf-8")
    assert "api_config.get_home_channel_id(api_config.host, api_config.port)" in source
    assert "api_config.get_home_channel_id()" not in source
