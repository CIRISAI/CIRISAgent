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


#: The mark on every request that has been handed on once: the node's on what it gives us (ciris-server 0.7.4 and later),
#: and ours on what we give the node. A page that neither serves is then "not found" at the node, instead of coming back
#: here to be looked for again.
BY_THE_NODE = "x-ciris-forwarded-by"
OUR_MARK = "agent"


def came_by_the_node(headers: Mapping[str, str]) -> bool:
    return any(name.lower() == BY_THE_NODE for name in headers)


def from_whom(headers: Dict[str, str], client: Optional[Address]) -> Dict[str, str]:
    """The headers for the node: our mark, and the caller's address where the caller is not on this machine."""
    host = client.host if client and not came_by_the_node(headers) else "unknown"
    marked = {name: value for name, value in headers.items() if name.lower() != BY_THE_NODE}
    marked[BY_THE_NODE] = OUR_MARK
    try:
        address = ip_address(host)
        if (getattr(address, "ipv4_mapped", None) or address).is_loopback:
            return marked
    except ValueError:
        pass  # not an address: not known to be on this machine
    said = next((name for name in marked if name.lower() == "x-forwarded-for"), "X-Forwarded-For")
    marked[said] = f"{marked[said]}, {host}" if marked.get(said) else host
    return marked
