"""The first message after a restart, in a chat with a past: both halves must wait for what the other one writes."""

from typing import List, Tuple

import pytest

from tools.qa_runner.cross_platform_chat import Deadlines, Node, StepFailed
from tools.qa_runner.nat_peer import ROLE_REQUESTER, ROLE_RESPONDER, PeerContact, PeerHalf, _not_known_to_the_workflow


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


def test_a_workflow_that_does_not_know_what_is_asked_is_named() -> None:
    """It would leave it out without a word: four runs of one version were reported as "new with old"."""
    old = "jq -r '.server_wheel_url' request.json; jq -r '.nonce' request.json"
    asked = {"nonce": "1", "server_wheel_url": "S", "server_wheel_sha256": "s", "other_wheel_url": "O", "long_chat": 500}
    assert _not_known_to_the_workflow(dict(asked), old) == ["other_wheel_url", "long_chat"]


def test_the_workflow_here_knows_everything_a_pair_can_ask_for() -> None:
    from pathlib import Path

    here = (Path(__file__).resolve().parents[3] / ".github/workflows/cross-nat-pair.yml").read_text(encoding="utf-8")
    asked = ("nonce", "server_tag", "add_by", "node_env", "long_calls", "long_chat", "server_wheel_url", "other_wheel_url")
    assert _not_known_to_the_workflow(dict.fromkeys(asked, 1), here) == []
