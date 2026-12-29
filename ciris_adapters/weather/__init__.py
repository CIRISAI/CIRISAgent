"""
Weather for any place on earth: now, the next days, and official warnings.

From public weather services that need no key and no account; see service.py for the tools and sources.py for who is
asked.

SAFE DOMAIN - No medical/health capabilities.
"""

from .adapter import Adapter, WeatherAdapter
from .configurable import WeatherConfigurableAdapter
from .service import WeatherToolService

__all__ = ["WeatherToolService", "WeatherAdapter", "Adapter", "WeatherConfigurableAdapter"]
