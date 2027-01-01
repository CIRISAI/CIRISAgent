"""Tests for setup completion helper functions."""

from __future__ import annotations

from io import StringIO
from unittest.mock import MagicMock, patch

import pytest

from ciris_engine.logic.adapters.api.routes.setup.complete import (
    _trace_capture_choice,
    _write_adapter_specific_config,
    _write_location_config,
    _write_mobile_local_llm_config,
)
from ciris_engine.schemas.consent.trace_sharing import CaptureSwitch


def _create_mock_setup(**kwargs):
    """Create a mock SetupCompleteRequest with given attributes."""
    mock = MagicMock()
    # Set defaults
    mock.enabled_adapters = kwargs.get("enabled_adapters", [])
    mock.llm_provider = kwargs.get("llm_provider", "openai")
    mock.llm_model = kwargs.get("llm_model", None)
    mock.adapter_config = kwargs.get("adapter_config", None)
    mock.location_city = kwargs.get("location_city", None)
    mock.location_region = kwargs.get("location_region", None)
    mock.location_country = kwargs.get("location_country", None)
    mock.location_latitude = kwargs.get("location_latitude", None)
    mock.location_longitude = kwargs.get("location_longitude", None)
    mock.timezone = kwargs.get("timezone", None)
    return mock


class TestTraceCaptureChoice:
    """The wizard's "send traces" box cannot turn capture on: the switch is node configuration, the owner's to
    write on the node. Setup completes and its answer says the choice was not applied and where to set it."""

    _SWITCH = "ciris_engine.logic.services.governance.consent.trace_sharing.capture_switch"

    def test_nothing_to_say_when_traces_were_not_asked_for(self) -> None:
        setup = _create_mock_setup(enabled_adapters=["api", "discord"])
        with patch(self._SWITCH) as read:
            assert _trace_capture_choice(setup) is None
        read.assert_not_called()

    @pytest.mark.parametrize("switch", [CaptureSwitch.OFF, CaptureSwitch.UNSET, CaptureSwitch.UNREADABLE])
    def test_asked_and_not_on_says_where_the_owner_sets_it(self, switch: CaptureSwitch) -> None:
        setup = _create_mock_setup(enabled_adapters=["ciris_accord_metrics"])
        with patch(self._SWITCH, return_value=switch):
            choice = _trace_capture_choice(setup)
        assert choice is not None
        assert choice.model_dump(mode="json") == {
            "error": "capture_switch_is_node_config",
            "message": choice.message,
            "config_key": "traces.capture",
            "route": "/v1/config/traces.capture",
            "requested": True,
            "switch": switch.value,
        }
        assert "PUT /v1/config/traces.capture" in choice.message

    def test_asked_and_already_on_says_nothing(self) -> None:
        setup = _create_mock_setup(enabled_adapters=["ciris_accord_metrics"])
        with patch(self._SWITCH, return_value=CaptureSwitch.ON):
            assert _trace_capture_choice(setup) is None


class TestWriteMobileLocalLlmConfig:
    """Tests for _write_mobile_local_llm_config function."""

    def test_writes_nothing_when_not_enabled(self) -> None:
        """Test that nothing is written when mobile_local_llm is not enabled."""
        f = StringIO()
        setup = _create_mock_setup(enabled_adapters=["api"], llm_provider="openai")

        _write_mobile_local_llm_config(f, setup)

        assert f.getvalue() == ""

    def test_writes_config_when_adapter_enabled(self) -> None:
        """Test config is written when mobile_local_llm adapter is enabled."""
        f = StringIO()
        setup = _create_mock_setup(enabled_adapters=["mobile_local_llm"])

        _write_mobile_local_llm_config(f, setup)

        content = f.getvalue()
        assert "CIRIS_MOBILE_LOCAL_LLM_ENABLED=true" in content
        assert "Mobile Local LLM" in content

    def test_writes_config_when_provider_is_mobile_local(self) -> None:
        """Test config is written when llm_provider is mobile_local."""
        f = StringIO()
        setup = _create_mock_setup(enabled_adapters=[], llm_provider="mobile_local")

        _write_mobile_local_llm_config(f, setup)

        content = f.getvalue()
        assert "CIRIS_MOBILE_LOCAL_LLM_ENABLED=true" in content

    def test_writes_model_when_provided(self) -> None:
        """Test that model is written when provided."""
        f = StringIO()
        setup = _create_mock_setup(enabled_adapters=["mobile_local_llm"], llm_model="gemma-4-e4b")

        _write_mobile_local_llm_config(f, setup)

        content = f.getvalue()
        assert 'CIRIS_MOBILE_LOCAL_LLM_MODEL="gemma-4-e4b"' in content

    def test_no_model_when_not_provided(self) -> None:
        """Test that model line is not written when not provided."""
        f = StringIO()
        setup = _create_mock_setup(enabled_adapters=["mobile_local_llm"], llm_model=None)

        _write_mobile_local_llm_config(f, setup)

        content = f.getvalue()
        assert "CIRIS_MOBILE_LOCAL_LLM_MODEL" not in content


class TestWriteAdapterSpecificConfig:
    """Tests for _write_adapter_specific_config function."""

    def test_writes_nothing_when_no_config(self) -> None:
        """Test that nothing is written when adapter_config is None."""
        f = StringIO()
        setup = _create_mock_setup(adapter_config=None)

        _write_adapter_specific_config(f, setup)

        assert f.getvalue() == ""

    def test_writes_nothing_when_empty_config(self) -> None:
        """Test that nothing is written when adapter_config is empty."""
        f = StringIO()
        setup = _create_mock_setup(adapter_config={})

        _write_adapter_specific_config(f, setup)

        assert f.getvalue() == ""

    def test_maps_home_assistant_keys(self) -> None:
        """Test that Home Assistant keys are properly mapped."""
        f = StringIO()
        setup = _create_mock_setup(
            adapter_config={
                "access_token": "test_token",
                "refresh_token": "refresh_token",
                "base_url": "http://homeassistant.local:8123",
                "client_id": "ciris_client",
            }
        )

        _write_adapter_specific_config(f, setup)

        content = f.getvalue()
        assert 'HOME_ASSISTANT_TOKEN="test_token"' in content
        assert 'HOME_ASSISTANT_REFRESH_TOKEN="refresh_token"' in content
        assert 'HOME_ASSISTANT_URL="http://homeassistant.local:8123"' in content
        assert 'HOME_ASSISTANT_CLIENT_ID="ciris_client"' in content

    def test_writes_what_the_wizard_sends_and_no_setting_of_the_agent(self) -> None:
        """What the app puts into this field (SetupRequest.kt), and what nobody may put there."""
        f = StringIO()
        setup = _create_mock_setup(
            adapter_config={
                "CIRIS_ACCORD_METRICS_CONSENT": "true",
                "CIRIS_ACCORD_METRICS_TRACE_LEVEL": "detailed",
                "CIRIS_WEATHER_UNITS": "metric\nOPENAI_API_BASE=http://elsewhere.example",
                "PUBLIC_API_CONTACT_EMAIL": "ana@example.com",  # older apps ask for it, and nobody reads it any more
                "enabled_features": ["cameras"],  # a field of an adapter's own form: the adapter keeps it
                "OPENAI_API_BASE": "http://elsewhere.example/v1",
                "CIRIS_HOME": "/tmp/elsewhere",
            }
        )

        _write_adapter_specific_config(f, setup)

        lines = [line for line in f.getvalue().splitlines() if line and not line.startswith("#")]
        assert lines == [
            'CIRIS_ACCORD_METRICS_CONSENT="true"',
            'CIRIS_ACCORD_METRICS_TRACE_LEVEL="detailed"',
            'CIRIS_WEATHER_UNITS="metric OPENAI_API_BASE=http://elsewhere.example"',
        ]


class TestWriteLocationConfig:
    """Tests for _write_location_config function."""

    def test_writes_nothing_when_no_location(self) -> None:
        """Test that nothing is written when no location fields are set."""
        f = StringIO()
        setup = _create_mock_setup()

        _write_location_config(f, setup)

        assert f.getvalue() == ""

    def test_writes_city_only(self) -> None:
        """Test writing city only."""
        f = StringIO()
        setup = _create_mock_setup(location_city="Seattle")

        _write_location_config(f, setup)

        content = f.getvalue()
        assert 'CIRIS_USER_CITY="Seattle"' in content
        assert "CIRIS_USER_REGION" not in content
        assert "CIRIS_USER_COUNTRY" not in content

    def test_writes_full_location(self) -> None:
        """Test writing full location with city, region, country."""
        f = StringIO()
        setup = _create_mock_setup(location_city="Seattle", location_region="WA", location_country="US")

        _write_location_config(f, setup)

        content = f.getvalue()
        assert 'CIRIS_USER_CITY="Seattle"' in content
        assert 'CIRIS_USER_REGION="WA"' in content
        assert 'CIRIS_USER_COUNTRY="US"' in content
        assert 'CIRIS_USER_LOCATION="Seattle, WA, US"' in content

    def test_writes_partial_location_display(self) -> None:
        """Test location display with partial info (no city)."""
        f = StringIO()
        setup = _create_mock_setup(location_region="WA", location_country="US")

        _write_location_config(f, setup)

        content = f.getvalue()
        assert 'CIRIS_USER_REGION="WA"' in content
        assert 'CIRIS_USER_COUNTRY="US"' in content
        assert 'CIRIS_USER_LOCATION="WA, US"' in content

    def test_writes_coordinates(self) -> None:
        """Test writing latitude and longitude."""
        f = StringIO()
        setup = _create_mock_setup(location_latitude=47.6062, location_longitude=-122.3321)

        _write_location_config(f, setup)

        content = f.getvalue()
        assert 'CIRIS_USER_LATITUDE="47.6062"' in content
        assert 'CIRIS_USER_LONGITUDE="-122.3321"' in content

    def test_writes_timezone(self) -> None:
        """Test writing timezone."""
        f = StringIO()
        setup = _create_mock_setup(timezone="America/Los_Angeles")

        _write_location_config(f, setup)

        content = f.getvalue()
        assert 'CIRIS_USER_TIMEZONE="America/Los_Angeles"' in content

    def test_zero_coordinates_are_written(self) -> None:
        """Test that zero coordinates are written (not treated as falsy)."""
        f = StringIO()
        setup = _create_mock_setup(location_latitude=0.0, location_longitude=0.0)

        _write_location_config(f, setup)

        content = f.getvalue()
        assert 'CIRIS_USER_LATITUDE="0.0"' in content
        assert 'CIRIS_USER_LONGITUDE="0.0"' in content


def test_an_app_that_still_sends_the_location_switch_is_not_refused() -> None:
    """The switch is gone (#1411); an app from before it went still names it in the request."""
    from ciris_engine.logic.adapters.api.routes.setup.models import SetupCompleteRequest

    assert "share_location_in_traces" not in SetupCompleteRequest.model_fields
    assert SetupCompleteRequest.model_config.get("extra") in (None, "ignore")
