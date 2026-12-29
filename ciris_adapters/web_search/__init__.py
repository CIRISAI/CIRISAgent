"""
The web without a key or an account: search it, read a page, hear the news.

See service.py for the tools, search.py for who is asked, page.py for how a page is read.
"""

from .adapter import Adapter, WebSearchAdapter
from .service import WebToolService

__all__ = ["WebToolService", "WebSearchAdapter", "Adapter"]
