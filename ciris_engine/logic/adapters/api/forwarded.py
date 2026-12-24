"""Who a request that is passed on to the node comes from.

The node gives its own machine what it gives its owner, and it sees only this process, on its own machine. So a caller
from elsewhere is named, the way any proxy names one, and the node treats it as a stranger. Everything that passes a
caller's request on takes its headers through here (tests/ciris_engine/logic/adapters/api/test_forwarded.py looks).
"""

from ipaddress import ip_address
from typing import Dict, Optional

from starlette.datastructures import Address


def from_whom(headers: Dict[str, str], client: Optional[Address]) -> Dict[str, str]:
    """The headers, with the caller's address in them when the caller is not on this machine."""
    host = client.host if client else "unknown"
    try:
        address = ip_address(host)
        if (getattr(address, "ipv4_mapped", None) or address).is_loopback:
            return headers
    except ValueError:
        pass  # not an address: not known to be on this machine
    said = next((name for name in headers if name.lower() == "x-forwarded-for"), "X-Forwarded-For")
    return {**headers, said: f"{headers[said]}, {host}" if headers.get(said) else host}
