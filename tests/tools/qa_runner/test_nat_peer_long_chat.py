"""The first message after a restart, in a chat with a past: both halves must wait for what the other one writes."""

from typing import List, Tuple

import pytest

from tools.qa_runner.cross_platform_chat import Deadlines, Node, StepFailed
from tools.qa_runner.nat_peer import ROLE_REQUESTER, ROLE_RESPONDER, PeerContact, PeerHalf


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def _half(role: str, answer_after: float = 0.0) -> Tuple[PeerHalf, List[str], List[str]]:
    clock = _Clock()
    me, peer = ("a", "b") if role == ROLE_REQUESTER else ("b", "a")
    node = Node(me, None, "u", "p", token="t", fed_id=me)  # type: ignore[arg-type]
    half = PeerHalf(node, PeerContact(peer, peer), role, "n1", clock=clock, deadlines=Deadlines(), log=lambda _l: None)
    sent: List[str] = []
    waited: List[str] = []

    def read(cid: str, text: str, step: str) -> float:
        waited.append(text)
        clock.t += answer_after
        return answer_after

    half.send = lambda cid, text, step: sent.append(text)  # type: ignore[method-assign]
    half.read = read  # type: ignore[method-assign]
    return half, sent, waited


def test_one_side_writes_the_chat_and_the_other_waits_for_its_last_message() -> None:
    writer, sent, _ = _half(ROLE_REQUESTER)
    reader, _, waited = _half(ROLE_RESPONDER)
    writer.long_chat_fill("c", 5)
    reader.long_chat_fill("c", 5)
    assert len(sent) == len(set(sent)) == 5 and waited == [sent[-1]]


def test_the_restarted_side_writes_first_and_each_waits_for_the_other() -> None:
    stayed, answers, heard = _half(ROLE_REQUESTER)
    restarted, firsts, waited = _half(ROLE_RESPONDER, answer_after=3.0)
    stayed.first_after_restart("c", 10.0)
    detail = restarted.first_after_restart("c", 10.0)
    assert heard == firsts and waited == answers
    assert "3.0s from writing the first message" in detail


def test_a_first_message_that_waits_for_the_whole_chat_fails() -> None:
    restarted, _, _ = _half(ROLE_RESPONDER, answer_after=18.0)
    with pytest.raises(StepFailed) as failed:
        restarted.first_after_restart("c", 10.0)
    assert "18.0s" in failed.value.result.detail
