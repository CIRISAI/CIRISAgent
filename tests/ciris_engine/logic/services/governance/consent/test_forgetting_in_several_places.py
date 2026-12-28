"""One agent in several places forgets somebody in all of them, and never by mistake (CIRISAgent#840). On a real store.

What the agent forgets of somebody in one place it forgets in all of them. So a place that was off for a month must not
conclude from its old records that somebody was silent, and what a place renews by itself must not take back a
withdrawal it has not heard of yet. The other place is played by writing what its records bring here.
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional

import pytest
import pytest_asyncio

from ciris_engine.logic.persistence import get_graph_node, get_task_by_id
from ciris_engine.logic.persistence.models.agreements import agreement_of, note_on_agreement, this_place
from ciris_engine.logic.persistence.models.kept_nodes import is_kept
from ciris_engine.schemas.consent.core import ConsentCategory, ConsentRequest, ConsentStream
from ciris_engine.schemas.persistence.agent_records import AgentGraphChanges, GraphNodeAt
from ciris_engine.schemas.services.graph_core import GraphScope, NodeType
from tests.ciris_engine.logic.services.governance.consent.test_forgetting import (  # noqa: F401 - fixtures
    ANA,
    BEN,
    Clock,
    Home,
    owner_is,
)

ELSEWHERE = "another-place"


@pytest_asyncio.fixture
async def home(test_db: str, tmp_path: Path, owner_is: Dict[str, Optional[bool]]) -> AsyncIterator[Home]:  # noqa: F811
    made = Home(Clock(), tmp_path)
    made.consent.forgetting.places = lambda: 2
    await made.consent.start()
    yield made
    await made.consent.stop()


def _brings(home: Home, person: str, **says: Any) -> AgentGraphChanges:  # noqa: F811
    """What another place wrote into somebody's agreement arrives here."""
    note_on_agreement(person, {k: v.isoformat() if isinstance(v, datetime) else v for k, v in says.items()}, home.clock)
    return AgentGraphChanges(
        next=1, all=False, nodes=[GraphNodeAt(scope="LOCAL", node_id=f"consent/{person}")], agent="agent-1", places=2
    )


def _wrote_elsewhere(home: Home, person: str) -> AgentGraphChanges:  # noqa: F811
    now = home.clock.now()
    return _brings(home, person, expires_at=now + timedelta(days=14), last_modified=now, renewed_in=ELSEWHERE)


@pytest.mark.asyncio
async def test_a_place_that_was_off_for_a_month_forgets_nobody_by_its_old_records(home: Home) -> None:  # noqa: F811
    await home.talk(ANA)
    home.clock.forward(1)
    await home.consent.on_agent_graph_changes(_wrote_elsewhere(home, ANA))
    home.clock.forward(30)  # she goes on writing there, and this place hears nothing of it
    assert await home.consent.cleanup_expired() == 0
    assert len(home.notes_of(ANA)) == 3 and home.chat(ANA)


@pytest.mark.asyncio
async def test_the_place_where_they_wrote_last_lets_their_time_run_out(home: Home) -> None:  # noqa: F811
    await home.consent.on_agent_graph_changes(_wrote_elsewhere(home, ANA))
    home.clock.forward(3)
    task = await home.talk(ANA)
    agreement = agreement_of(ANA)
    assert agreement is not None and agreement.renewed_in == this_place(home.clock) != ELSEWHERE
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1
    assert home.notes_of(ANA) == [] and get_task_by_id(task) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("places", [1, 0])
async def test_an_agent_that_runs_here_alone_forgets_whoever_ran_out(home: Home, places: int) -> None:  # noqa: F811
    """Also whom it wrote with in a place that was ended since; not while the node has not said where it runs."""
    await home.talk(ANA)
    await home.consent.on_agent_graph_changes(_wrote_elsewhere(home, ANA))
    home.consent.forgetting.places = lambda: places
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == places


@pytest.mark.asyncio
async def test_what_another_place_decided_is_done_here_too(home: Home) -> None:  # noqa: F811
    task, archived = await home.talk(ANA), home.archived("a", ANA)
    bens = await home.talk(BEN)
    home.clock.forward(15)
    # The other place has seen her time run out, and says from when on nothing earlier is hers.
    await home.consent.on_agent_graph_changes(_brings(home, ANA, renewed_in=ELSEWHERE, forget_before=home.clock.now()))
    await home.consent.forgetting.finished()
    assert get_task_by_id(task) is None and home.notes_of(ANA) == [] and not archived.exists()
    agreement = agreement_of(ANA)
    assert agreement is not None and agreement.forgotten()
    assert get_task_by_id(bens) is not None and len(home.notes_of(BEN)) == 3
    done = get_graph_node(f"consent_forgetting/{ANA}", GraphScope.LOCAL)
    assert done is not None and not is_kept(NodeType.CONSENT, done.id), "it says nothing about the other places"


@pytest.mark.asyncio
@pytest.mark.parametrize("known_when_they_agreed", [True, False])
async def test_a_withdrawal_stands_whatever_is_renewed_after_it(
    home: Home, known_when_they_agreed: bool  # noqa: F811
) -> None:
    """She withdraws there. This place has not heard so and renews her 14 days, and that arrives there as the later."""
    await home.talk(ANA)
    agreed = home.clock.now()
    home.clock.forward(1)
    withdrawn = home.clock.now()
    home.clock.forward(0.5)
    renewed = home.clock.now() + timedelta(days=14)
    says = {"agreed_at": agreed} if known_when_they_agreed else {"agreed_at": withdrawn}
    arrives = _brings(
        home, ANA, stream="temporary", revoked=True, decay_initiated=withdrawn, expires_at=renewed, **says
    )
    await home.consent.on_agent_graph_changes(arrives)
    await home.consent.forgetting.finished()
    agreement = agreement_of(ANA)
    assert agreement is not None and agreement.withdrawn() and agreement.over(home.clock.now())
    assert agreement.forgotten() and home.notes_of(ANA) == []
    with pytest.raises(Exception, match="expired"):
        await home.consent.get_consent(ANA)

    # She comes back, and that is a new agreement.
    home.clock.forward(1)
    await home.consent.they_wrote(ANA)
    agreement = agreement_of(ANA)
    assert agreement is not None and not agreement.withdrawn() and not agreement.over(home.clock.now())
    assert (await home.consent.get_consent(ANA)).stream == ConsentStream.TEMPORARY


@pytest.mark.asyncio
async def test_her_own_withdrawal_says_when_she_had_agreed(home: Home) -> None:  # noqa: F811
    """An agreement from before 3.1.5 does not say it, and a renewal elsewhere could pass for a new one."""
    await home.talk(ANA)
    note_on_agreement(ANA, {"agreed_at": None}, home.clock)
    home.clock.forward(1)
    await home.consent.revoke_consent(ANA)
    await home.consent.forgetting.finished()
    _wrote_elsewhere(home, ANA)
    agreement = agreement_of(ANA)
    assert agreement is not None and agreement.agreed_at is not None and agreement.withdrawn()


@pytest.mark.asyncio
async def test_renewing_takes_back_nothing_they_chose_elsewhere(home: Home) -> None:  # noqa: F811
    await home.talk(ANA)
    status = await home.consent.get_consent(ANA)
    home.clock.forward(1)
    _brings(home, ANA, stream="partnered", categories=["interaction"], expires_at=None)
    await home.consent._extend_temporary_expiry(ANA, status)  # it still holds what she had before
    node = get_graph_node(f"consent/{ANA}", GraphScope.LOCAL)
    assert node is not None and isinstance(node.attributes, dict)
    assert node.attributes["stream"] == "partnered" and node.attributes["categories"] == ["interaction"]


@pytest.mark.asyncio
async def test_somebody_back_here_who_wrote_elsewhere_loses_nothing(home: Home) -> None:  # noqa: F811
    """By this place's old records they were away. Whether that is so it cannot know."""
    await home.talk(ANA)
    home.clock.forward(1)
    await home.consent.on_agent_graph_changes(_wrote_elsewhere(home, ANA))
    home.clock.forward(20)
    await home.consent.they_wrote(ANA)
    await home.consent.forgetting.finished()
    assert len(home.notes_of(ANA)) == 3
    agreement = agreement_of(ANA)
    assert agreement is not None and not agreement.over(home.clock.now()) and agreement.forget_before is None


@pytest.mark.asyncio
async def test_agreements_from_before_are_the_place_s_where_it_ran_alone(home: Home) -> None:  # noqa: F811
    await home.talk(ANA)
    note_on_agreement(ANA, {"renewed_in": None}, home.clock)  # as 3.1.4 left it
    home.consent.forgetting.places = lambda: 0
    await home.consent.cleanup_expired()
    agreement = agreement_of(ANA)
    assert agreement is not None and agreement.renewed_in is None, "the node has not said yet where the agent runs"
    home.consent.forgetting.places = lambda: 1
    await home.consent.cleanup_expired()
    agreement = agreement_of(ANA)
    assert agreement is not None and agreement.renewed_in == this_place(home.clock)
    home.consent.forgetting.places = lambda: 2  # then a second place is added
    home.clock.forward(15)
    assert await home.consent.cleanup_expired() == 1


@pytest.mark.asyncio
async def test_what_they_choose_themselves_says_when_and_where(home: Home) -> None:  # noqa: F811
    request = ConsentRequest(user_id=BEN, stream=ConsentStream.ANONYMOUS, categories=[ConsentCategory.RESEARCH])
    await home.consent.grant_consent(request)
    agreement = agreement_of(BEN)
    assert agreement is not None and agreement.agreed_at == home.clock.now()
    assert agreement.renewed_in == this_place(home.clock)
