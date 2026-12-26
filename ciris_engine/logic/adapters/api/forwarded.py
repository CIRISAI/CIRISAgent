"""Who a request comes from that has passed through the node, or is passed on to it.

The node gives its own machine what it gives its owner, and it sees only this process, on its own machine. So a caller
from elsewhere is named, the way any proxy names one, and the node treats it as a stranger. Everything that passes a
caller's request on takes its headers through here (tests/ciris_engine/logic/adapters/api/test_forwarded.py looks).

The other way round it is the same: what the node hands on to us comes from 127.0.0.1, whoever asked the node. It leaves
the caller's headers as they were and names nobody, but it marks each request, and no caller can take that mark off.
So behind the mark neither the address nor a header that somebody in front of us is trusted to write says anything.
"""

from ipaddress import ip_address
from typing import Dict, Mapping, Optional

from starlette.datastructures import Address


#: The node's mark on every request it hands on (ciris-server 0.7.4 and later).
BY_THE_NODE = "x-ciris-forwarded-by"


def came_by_the_node(headers: Mapping[str, str]) -> bool:
    return any(name.lower() == BY_THE_NODE for name in headers)


def from_whom(headers: Dict[str, str], client: Optional[Address]) -> Dict[str, str]:
    """The headers, with the caller's address in them when the caller is not on this machine."""
    host = client.host if client and not came_by_the_node(headers) else "unknown"
    try:
        address = ip_address(host)
        if (getattr(address, "ipv4_mapped", None) or address).is_loopback:
            return headers
    except ValueError:
        pass  # not an address: not known to be on this machine
    said = next((name for name in headers if name.lower() == "x-forwarded-for"), "X-Forwarded-For")
    return {**headers, said: f"{headers[said]}, {host}" if headers.get(said) else host}
