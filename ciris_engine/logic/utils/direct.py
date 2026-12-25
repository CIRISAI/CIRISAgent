"""Calls to this machine's own node go there directly, whatever proxy the machine is set up with.

httpx and urllib take the proxy of HTTP_PROXY, or of the system on Windows and macOS, for 127.0.0.1 as well. The agent
then asks a proxy for its own node: sessions pass through it, and to the node the request comes from somewhere else. Where
the proxy can't reach this machine nothing works at all, the reading of a halt included.

For httpx it is `trust_env=False` at each client that speaks to the node; for urllib it is `open_direct`.
tests/ciris_engine/logic/utils/test_direct.py asks each of them with a proxy set that leads nowhere.
"""

import urllib.request
from typing import Any, Optional, Union

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def open_direct(request: Union[str, urllib.request.Request], data: Optional[bytes] = None, *, timeout: float) -> Any:
    """`urllib.request.urlopen`, without a proxy."""
    return _opener.open(request, data=data, timeout=timeout)
