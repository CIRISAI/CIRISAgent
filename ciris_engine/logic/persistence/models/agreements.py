"""Reading and writing the records of people's agreements.

Below the consent service, because the chat history, the memory of a user and the MEMORIZE handler ask it as well:
is this person's agreement over, and from when on may their chat be shown?

Two records for a person. ``consent/<person>`` is the agreement, and says from when on nothing earlier is theirs any more
(``forget_before``): that holds everywhere. ``consent_forgetting/<person>`` says how far this process has come with
forgetting them. Each has an archive, keys and a filter of its own, also where several of them share a store, so what one
of them has done says nothing about the others.
"""

import logging
from datetime import datetime
from typing import Dict, List, Optional

from pydantic import ValidationError

from ciris_engine.logic.persistence.models.graph import (
    add_graph_node,
    get_graph_node,
    get_nodes_by_type,
    get_persist_engine,
)
from ciris_engine.logic.utils.occurrence_utils import DEFAULT_OCCURRENCE_ID, get_current_occurrence_id
from ciris_engine.protocols.services.lifecycle.time import TimeServiceProtocol
from ciris_engine.schemas.consent.agreement import Agreement
from ciris_engine.schemas.consent.core import ConsentStream
from ciris_engine.schemas.services.graph_core import GraphNode, GraphScope, NodeType
from ciris_engine.schemas.types import JSONDict

logger = logging.getLogger(__name__)

_AGREEMENT = "consent/"

#: Far above any real install; the paged read stops at the last row.
_ALL = 1_000_000


def _attributes(node: Optional[GraphNode]) -> JSONDict:
    if node is None:
        return {}
    return node.attributes if isinstance(node.attributes, dict) else node.attributes.model_dump(mode="json")


def _forgetting() -> str:
    """What the records of this process begin with. Processes that share a store have a name each."""
    occurrence = get_current_occurrence_id()
    return "consent_forgetting/" if occurrence == DEFAULT_OCCURRENCE_ID else f"consent_forgetting@{occurrence}/"


def _read(person: str, agreement: GraphNode, forgetting: Optional[GraphNode] = None) -> Optional[Agreement]:
    try:
        return Agreement.model_validate({**_attributes(agreement), **_attributes(forgetting), "person": person})
    except ValidationError as e:
        # Nobody is forgotten on a record that cannot be read.
        logger.warning("The record of an agreement cannot be read and is left alone (%d errors)", e.error_count())
        return None


def agreement_of(person: str) -> Optional[Agreement]:
    """This person's agreement, or None when there is none that can be read."""
    node = get_graph_node(f"{_AGREEMENT}{person}", GraphScope.LOCAL)
    if node is None:
        return None
    return _read(person, node, get_graph_node(f"{_forgetting()}{person}", GraphScope.LOCAL))


def all_agreements() -> List[Agreement]:
    agreements: Dict[str, GraphNode] = {}
    forgetting: Dict[str, GraphNode] = {}
    own = _forgetting()
    for node in get_nodes_by_type(NodeType.CONSENT.value, GraphScope.LOCAL, limit=_ALL):
        if node.id.startswith(_AGREEMENT):
            agreements[node.id[len(_AGREEMENT) :]] = node
        elif node.id.startswith(own):
            forgetting[node.id[len(own) :]] = node
    found = (_read(person, node, forgetting.get(person)) for person, node in agreements.items())
    return [agreement for agreement in found if agreement is not None]


def begin_agreement(person: str, until: Optional[datetime], reason: str, time_service: TimeServiceProtocol) -> bool:
    """A temporary agreement for somebody who has none, and to whom nobody has said anything about it yet.

    One they have already stays as it is, also one that has ended or that cannot be read; then this is False.
    """
    if get_graph_node(f"{_AGREEMENT}{person}", GraphScope.LOCAL) is not None:
        return False
    now = time_service.now()
    says: JSONDict = {
        "stream": ConsentStream.TEMPORARY.value,
        "categories": [],
        "granted_at": now.isoformat(),
        "expires_at": until.isoformat() if until is not None else None,
        "last_modified": now.isoformat(),
        "reason": reason,
        "told": False,
        "impact_score": 0.0,
        "attribution_count": 0,
    }
    note_on_agreement(person, says, time_service)
    return True


def note_on_agreement(person: str, says: JSONDict, time_service: TimeServiceProtocol) -> None:
    """Write these values into the agreement; everything else in it stays as it is."""
    _note(f"{_AGREEMENT}{person}", says, time_service)


def note_on_forgetting(person: str, says: JSONDict, time_service: TimeServiceProtocol) -> None:
    """Write down how far this process has come with forgetting somebody."""
    _note(f"{_forgetting()}{person}", says, time_service)


def _note(node_id: str, says: JSONDict, time_service: TimeServiceProtocol) -> None:
    add_graph_node(
        GraphNode(
            id=node_id,
            type=NodeType.CONSENT,
            scope=GraphScope.LOCAL,
            attributes=says,
            updated_by="consent_manager",
            updated_at=time_service.now(),
        ),
        time_service,
    )


def is_over(person: str, now: datetime) -> bool:
    """Whether this person's agreement has ended without a new one. Somebody without a record is only new."""
    if get_persist_engine() is None:
        return False  # no store is wired, so nothing can be noted about anybody either
    agreement = agreement_of(person)
    return agreement is not None and agreement.over(now)


def chat_shown_from(person: str) -> Optional[datetime]:
    """What they and the agent wrote before this moment is forgotten and shown to nobody; None: all of it is shown."""
    node = get_graph_node(f"{_AGREEMENT}{person}", GraphScope.LOCAL)
    agreement = _read(person, node) if node is not None else None
    return agreement.forget_before if agreement is not None else None


__all__ = [
    "agreement_of",
    "all_agreements",
    "begin_agreement",
    "chat_shown_from",
    "is_over",
    "note_on_agreement",
    "note_on_forgetting",
]
