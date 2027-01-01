"""
Places, ways and what is near, on the open map of the world (OpenStreetMap).

From public services that need no key and no account; see service.py for the tools and who is asked.

SAFE DOMAIN - No medical/health capabilities.
"""

from .adapter import Adapter, NavigationAdapter
from .service import NavigationToolService

__all__ = ["NavigationToolService", "NavigationAdapter", "Adapter"]
