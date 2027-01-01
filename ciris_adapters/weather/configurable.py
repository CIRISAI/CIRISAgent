"""
What a person can choose about the weather: the units it is told in. Everything else works by itself.
"""

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class WeatherConfigurableAdapter:
    """Implements ConfigurableAdapterProtocol for the weather."""

    UNIT_OPTIONS = {
        "local": (
            "As people say it where you live",
            "°F and mph in the United States, °C and km/h nearly everywhere else",
        ),
        "metric": ("Metric (°C, km/h)", "Celsius and kilometres per hour"),
        "imperial": ("Imperial (°F, mph)", "Fahrenheit and miles per hour"),
    }

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}
        self._applied_config: Optional[Dict[str, Any]] = None

    async def get_config_options(self, step_id: str, context: Dict[str, Any]) -> List[Dict[str, Any]]:
        if step_id != "select_units":
            return []
        return [
            {"id": key, "label": label, "description": text, "metadata": {"default": key == "local"}}
            for key, (label, text) in self.UNIT_OPTIONS.items()
        ]

    async def validate_config(  # NOSONAR - the configurable adapter's interface is async
        self, config: Dict[str, Any]
    ) -> Tuple[bool, Optional[str]]:
        units = (config or {}).get("units")
        if units and units not in self.UNIT_OPTIONS:
            return False, f"Invalid units: {units} (one of: {', '.join(self.UNIT_OPTIONS)})"
        return True, None

    async def apply_config(self, config: Dict[str, Any]) -> bool:
        self._applied_config = dict(config)
        units = config.get("units")
        if units:
            os.environ["CIRIS_WEATHER_UNITS"] = units
            self._persist_to_env("CIRIS_WEATHER_UNITS", units)
        return True

    def get_applied_config(self) -> Optional[Dict[str, Any]]:
        return self._applied_config

    def _persist_to_env(self, key: str, value: str) -> None:
        """Write it down for the next start."""
        try:
            from ciris_engine.logic.utils.env_file import set_env_values
            from ciris_engine.logic.utils.path_resolution import get_env_file_path

            env_path = get_env_file_path()
            if env_path and env_path.exists():
                set_env_values(env_path, {key: value})
        except Exception as error:
            logger.exception("%s could not be written down for the next start", key)
