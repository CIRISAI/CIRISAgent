"""The cross-platform chat stage, against a fake two-node network on a fake clock.

The fake models only what the stage depends on, in the server's own shapes
(CIRISServer src/contacts_chat.rs, membership_invites.rs, self_devices.rs):
a code add that answers 202 contacts.awaiting_key_body until the key body
"arrives", an incoming contact request that reaches the other side's
contact_requests after a replication delay and carries its own `accept`
(0.5.237, FSD/MEMBERSHIP_INVITES.md §8), `mutual` on contact rows, a pair room
only the Creator may found, an invite that reaches the
Joiner's /v1/self/invites after a delay, seating after the accept, and messages
that reach the other side after a delay. Each knob that breaks one of those is
a negative test: the stage must fail at that step, and name that layer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from tools.qa_runner import cross_platform_chat as xc


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


@dataclass
class Msg:
    att: str
    author: str
    body: str
    delivered_at: float


@dataclass
class FakeNet:
    clock: FakeClock
    fed: Dict[str, str]  # node name -> fedID
    key_body_delay_s: float = 25.0
    key_body_arrives: bool = True
    invite_delay_s: float = 20.0
    invite_delivered: bool = True
    seat_delay_s: float = 15.0
    message_delay_s: float = 12.0
    message_delivered: bool = True
    request_delay_s: float = 30.0
    requests_delivered: bool = True
    #: A node before 0.5.237: /v1/self/invites has no contact_requests at all.
    has_requests_field: bool = True
    #: A broken accept that points somewhere other than POST /v1/contacts.
    accept_path: str = "/v1/contacts"
    mutual_reported: bool = True
    #: A broken server whose second POST /v1/chat founds a NEW room for the same pair.
    reopen_new_room: bool = False
    #: Message faults, applied to turns whose body contains this marker.
    drop_marker: Optional[str] = None
    duplicate_marker: Optional[str] = None
    #: A broken server that loses non-ASCII text on the way through.
    mangle_unicode: bool = False
    #: A broken server that tells the receiver a message is theirs (mine=True).
    flip_mine_marker: Optional[str] = None
    # Swap the listing positions of two turns, on one reader ("linux"/"android") or "both".
    swap_pair: Optional[Tuple[str, str]] = None
    swap_on: str = "both"
    room_posts: int = 0
    #: A broken server that echoes the receiver's copy as its own (mine=True).
    receiver_sees_mine: bool = False
    # state
    contacts: Dict[str, set] = field(default_factory=dict)
    pending: Dict[Tuple[str, str], float] = field(default_factory=dict)
    added_at: Dict[Tuple[str, str], float] = field(default_factory=dict)
    room: Optional[str] = None
    invite_at: Optional[float] = None
    accepted_at: Optional[float] = None
    messages: List[Msg] = field(default_factory=list)
    calls: List[str] = field(default_factory=list)

    def node_of_fed(self, fed: str) -> str:
        return next(n for n, f in self.fed.items() if f == fed)

    def creator(self) -> str:
        return min(self.fed, key=lambda n: self.fed[n])

    def seated(self) -> bool:
        return self.accepted_at is not None and self.clock.now() >= self.accepted_at + self.seat_delay_s


class FakeTransport:
    def __init__(self, net: FakeNet, name: str) -> None:
        self.net, self.name = net, name

    def request(self, method: str, path: str, body: Optional[dict] = None, token: Optional[str] = None) -> xc.HttpResult:
        n, me, now = self.net, self.name, self.net.clock.now()
        n.calls.append(f"{me} {method} {path}")
        other = next(x for x in n.fed if x != me)
        if path == "/v1/system/health":
            return xc.HttpResult(200, {"status": "healthy"})
        if path == "/v1/auth/login":
            return xc.HttpResult(200, {"access_token": f"tok-{me}"})
        if token != f"tok-{me}":
            return xc.HttpResult(401, {"detail": "no session"})
        if path == "/v1/self/contact-code":
            return xc.HttpResult(200, {"key_id": n.fed[me], "code": f"CODE-{n.fed[me]}", "included_nodes": [{}]})
        if path == "/v1/contacts" and method == "POST":
            target = n.node_of_fed(str(body["key_id"]).removeprefix("CODE-"))
            mine = n.contacts.setdefault(me, set())
            if n.fed[target] in mine:
                return xc.HttpResult(200, {"key_id": n.fed[target]})
            started = n.pending.setdefault((me, target), now)
            if n.key_body_arrives and now >= started + n.key_body_delay_s:
                mine.add(n.fed[target])
                n.added_at[(me, target)] = now
                return xc.HttpResult(200, {"key_id": n.fed[target]})
            return xc.HttpResult(202, {"reason_id": "contacts.awaiting_key_body", "converges_on_its_own": True})
        if path == "/v1/contacts":
            listed = sorted(n.contacts.get(me, set()))
            rows = [{"key_id": k, "mutual": n.mutual_reported and self._replicated(n.node_of_fed(k), me)}
                    for k in listed]
            return xc.HttpResult(200, {"contacts": rows, "total": len(rows)})
        if path == "/v1/chat" and method == "POST":
            peer = str(body["key_id"])
            if peer not in n.contacts.get(me, set()):
                return xc.HttpResult(403, {"reason_id": "chat.not_a_contact"})
            cid = "pair-" + "-".join(sorted(n.fed.values()))
            if me != n.creator():
                return xc.HttpResult(200, {"community_id": cid, "state": "awaiting_invitation"})
            if n.room is None:
                n.room, n.invite_at = cid, now + n.invite_delay_s
            elif n.seated():
                n.room_posts += 1
                if n.reopen_new_room:
                    return xc.HttpResult(200, {"community_id": cid + "-second", "state": "invited"})
            state = "open" if n.seated() else "accepted" if n.accepted_at is not None else "invited"
            return xc.HttpResult(200, {"community_id": cid, "state": state})
        if path == "/v1/self/invites":
            invites = []
            if me != n.creator() and n.room and n.invite_delivered and n.invite_at is not None and now >= n.invite_at:
                if n.accepted_at is None:
                    invites.append({"proposal_id": "prop-1", "group_id": n.room, "is_pair_room": True,
                                    "proposer_key_id": n.fed[other]})
            out = {"invitee_key_id": n.fed[me], "invites": invites}
            if n.has_requests_field:
                out["contact_requests"] = [
                    {"kind": "contact", "requester_key_id": n.fed[other], "requester_label": n.fed[other].split("-")[0],
                     "grant_attestation_id": f"grant-{other}",
                     "accept": {"method": "POST", "path": n.accept_path, "body": {"key_id": n.fed[other]}}}
                ] if (n.requests_delivered and self._replicated(other, me)
                      and n.fed[other] not in n.contacts.get(me, set())) else []
            return xc.HttpResult(200, out)
        if path == "/v1/self/invites/prop-1/accept":
            n.accepted_at = now
            return xc.HttpResult(200, {"state": "accepted", "proposal_id": "prop-1"})
        if n.room and path == f"/v1/chat/{n.room}/messages":
            if not n.seated():
                return xc.HttpResult(200, {"messages": [{"kind": "system", "body": "Waiting"}], "ready": False})
            if method == "POST":
                text = str(body["body"])
                if n.mangle_unicode:
                    text = text.encode("ascii", "replace").decode()
                att = f"att-{len(n.messages)}"
                if n.drop_marker and n.drop_marker in text:
                    return xc.HttpResult(200, {"attestation_id": att, "message": {"body": text}})
                n.messages.append(Msg(att, me, text, now + n.message_delay_s))
                if n.duplicate_marker and n.duplicate_marker in text:
                    n.messages.append(Msg(att + "b", me, text, now + n.message_delay_s))
                return xc.HttpResult(200, {"attestation_id": att, "message": {"body": body["body"]}})
            rows = []
            for m in n.messages:
                if m.author == me:
                    rows.append({"attestation_id": m.att, "kind": "message", "body": m.body, "mine": True})
                elif n.message_delivered and now >= m.delivered_at:
                    flip = bool(n.flip_mine_marker and n.flip_mine_marker in m.body)
                    rows.append({"attestation_id": m.att, "kind": "message", "body": m.body,
                                 "mine": n.receiver_sees_mine or flip})
            if n.swap_pair and n.swap_on in (me, "both"):
                at = [next((i for i, r in enumerate(rows) if mk in str(r["body"])), None) for mk in n.swap_pair]
                if None not in at:
                    rows[at[0]], rows[at[1]] = rows[at[1]], rows[at[0]]
            return xc.HttpResult(200, {"messages": rows, "ready": True, "total": len(rows)})
        return xc.HttpResult(404, {"detail": f"fake has no {method} {path}"})


def _replicated(self, adder: str, to: str) -> bool:
    """`adder`'s grant naming `to` has replicated to `to`'s node."""
    at = self.net.added_at.get((adder, to))
    return at is not None and self.net.clock.now() >= at + self.net.request_delay_s


FakeTransport._replicated = _replicated  # type: ignore[attr-defined]


def _stage(**knobs) -> Tuple[xc.CrossChatStage, FakeNet, List[str]]:
    clock = FakeClock()
    fed = knobs.pop("fed", {"linux": "alice-aaaa", "android": "bob-bbbb"})
    net = FakeNet(clock=clock, fed=fed, **knobs)
    out: List[str] = []
    a = xc.Node("linux", FakeTransport(net, "linux"), "qaadmin", "pw")
    b = xc.Node("android", FakeTransport(net, "android"), "qaadmin", "pw")
    return xc.CrossChatStage(a, b, clock=clock, log=out.append, nonce="n0nce"), net, out


def _step(rep: xc.StageReport, name: str) -> xc.StepResult:
    return next(s for s in rep.steps if s.step == name)


def test_mutual_add_room_and_messages_pass():
    stage, net, _ = _stage()
    rep = stage.run()
    assert rep.ok, rep.to_json()
    assert rep.failed_step is None
    assert [s.step for s in rep.steps] == [
        "ready:linux", "ready:android", "code:linux", "code:android",
        "add:linux->android", "request:android<-linux", "accept:android->linux",
        "cleared:android", "mutual:linux", "room", "messages", "reopen", "conversation", "timed",
    ]
    assert all(s.ok for s in rep.steps)
    # The timed exchange waits out the direct-link window, then reports both directions.
    timed = _step(rep, "timed")
    assert not timed.enforced and "after the direct-link window" in timed.detail
    assert "linux->android" in timed.detail and "android->linux" in timed.detail
    # The 202 ladder was walked, not skipped.
    assert "after awaiting the key body" in _step(rep, "add:linux->android").detail
    assert rep.creator == "linux" and rep.joiner == "android"
    assert rep.community_id == "pair-alice-aaaa-bob-bbbb"
    assert "/v1/self/invites/prop-1/accept" in " ".join(net.calls)


def test_the_creator_is_the_smaller_fed_id_not_node_a():
    stage, _, _ = _stage(fed={"linux": "zed-9999", "android": "amy-1111"})
    rep = stage.run()
    assert rep.ok, rep.to_json()
    assert rep.creator == "android" and rep.joiner == "linux"


def test_negative_a_missing_invite_fails_at_the_room_step_naming_the_layer():
    stage, _, _ = _stage(invite_delivered=False)
    rep = stage.run()
    assert not rep.ok
    assert rep.failed_step == "room" and rep.failed_layer == xc.LAYER_ROOM == "room"
    assert "invite" in _step(rep, "room").detail and "/v1/self/invites" in _step(rep, "room").detail
    assert "messages" not in [s.step for s in rep.steps], "a failed room must stop the stage"


def test_negative_a_message_that_never_arrives_fails_at_the_message_step():
    stage, _, _ = _stage(message_delivered=False)
    rep = stage.run()
    assert not rep.ok
    assert rep.failed_step == "messages" and rep.failed_layer == xc.LAYER_MESSAGE == "message"
    assert "never read" in _step(rep, "messages").detail
    assert _step(rep, "room").ok


def test_negative_an_echo_of_your_own_copy_is_not_a_received_message():
    """A server that shows the receiver its copy as mine=True has not delivered anything readable."""
    stage, _, _ = _stage(receiver_sees_mine=True)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "messages"


def test_negative_an_add_whose_key_body_never_arrives_fails_at_contacts():
    stage, _, _ = _stage(key_body_arrives=False)
    rep = stage.run()
    assert not rep.ok
    assert rep.failed_step == "add:linux->android" and rep.failed_layer == "contacts"
    assert "awaiting_key_body" in _step(rep, "add:linux->android").detail


def test_b_answers_with_the_requests_own_accept_by_fed_id_not_the_code():
    stage, net, _ = _stage()
    rep = stage.run()
    assert rep.ok, rep.to_json()
    assert rep.request is not None and rep.request["requester_key_id"] == "alice-aaaa"
    assert "label 'alice'" in _step(rep, "request:android<-linux").detail
    # B's add went in after B read the request, and B never needed A's code.
    first_b_add = net.calls.index("android POST /v1/contacts")
    assert "android GET /v1/self/invites" in net.calls[:first_b_add]
    assert "mutual: true" in _step(rep, "mutual:linux").detail


def test_negative_a_node_without_contact_requests_fails_at_request():
    """A pre-0.5.237 node: the request has no reader, and the stage says why."""
    stage, _, _ = _stage(has_requests_field=False)
    rep = stage.run()
    assert not rep.ok
    assert rep.failed_step == "request:android<-linux" and rep.failed_layer == "contacts"
    assert "predates ciris-server 0.5.237" in _step(rep, "request:android<-linux").detail
    assert _step(rep, "request:android<-linux").elapsed_s < xc.Deadlines().poll_s, "structural: no need to wait"


def test_negative_a_request_that_never_replicates_fails_at_request():
    stage, _, _ = _stage(requests_delivered=False)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "request:android<-linux"
    assert "only by replication" in _step(rep, "request:android<-linux").detail
    assert "accept:android->linux" not in [s.step for s in rep.steps]


def test_negative_an_accept_that_is_not_the_add_route_fails_at_accept():
    stage, _, _ = _stage(accept_path="/v1/self/invites/x/accept")
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "accept:android->linux"


def test_negative_a_row_that_never_turns_mutual_fails_at_mutual():
    stage, _, _ = _stage(mutual_reported=False)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "mutual:linux"
    assert "mutual=False" in " ".join(_step(rep, "mutual:linux").evidence)


def test_every_step_is_bounded():
    """No step may outlive its deadline by more than one poll, even when nothing converges."""
    stage, _, _ = _stage(invite_delivered=False)
    rep = stage.run()
    d = xc.Deadlines()
    room = _step(rep, "room")
    assert room.elapsed_s <= 2 * d.room_open_s + d.invite_s + 3 * d.poll_s
    for s in rep.steps:
        assert s.elapsed_s <= 600, f"{s.step} ran {s.elapsed_s}s"


def test_annotations_name_the_step_layer_and_the_gap(capsys):
    stage, _, _ = _stage(invite_delivered=False)
    xc._annotate(stage.run())
    out = capsys.readouterr().out
    assert "::error::cross-platform chat FAILED at step 'room' [layer: room]" in out
    assert "REPORTED, NOT ENFORCED" not in out


def test_report_json_round_trips():
    stage, _, _ = _stage()
    data = json.loads(stage.run().to_json())
    assert data["ok"] is True and data["request"]["grant_attestation_id"] == "grant-linux"
    assert data["fed_ids"] == {"linux": "alice-aaaa", "android": "bob-bbbb"}


def test_a_refused_add_fails_fast_with_its_reason():
    class Refusing(FakeTransport):
        def request(self, method, path, body=None, token=None):
            if path == "/v1/contacts" and method == "POST":
                return xc.HttpResult(409, {"reason_id": "contacts.code_commitment_mismatch", "error": "x"})
            return super().request(method, path, body, token)

    clock = FakeClock()
    net = FakeNet(clock=clock, fed={"linux": "alice-aaaa", "android": "bob-bbbb"})
    a = xc.Node("linux", Refusing(net, "linux"), "u", "p")
    b = xc.Node("android", FakeTransport(net, "android"), "u", "p")
    rep = xc.CrossChatStage(a, b, clock=clock, log=lambda _: None).run()
    assert rep.failed_step == "add:linux->android"
    assert "code_commitment_mismatch" in _step(rep, "add:linux->android").detail
    assert _step(rep, "add:linux->android").elapsed_s < xc.Deadlines().poll_s


def test_an_unreachable_node_fails_at_ready_as_local_api():
    class Dead:
        def request(self, method, path, body=None, token=None):
            return xc.HttpResult(0, None, "ConnectError: refused")

    clock = FakeClock()
    net = FakeNet(clock=clock, fed={"linux": "alice-aaaa", "android": "bob-bbbb"})
    a = xc.Node("linux", FakeTransport(net, "linux"), "u", "p")
    b = xc.Node("android", Dead(), "u", "p")
    rep = xc.CrossChatStage(a, b, clock=clock, log=lambda _: None).run()
    assert rep.failed_step == "ready:android" and rep.failed_layer == "local-api"


def test_scan_picks_the_transport_and_chat_lines(tmp_path: Path):
    d = tmp_path / "logs"
    d.mkdir()
    (d / "ciris-server.log").write_text(
        "INFO boot\n"
        "WARN edge: link_seal_refused peer=abc\n"
        "INFO contacts: pending — the contact completes when this key's record arrives\n"
        "INFO [DELIVERY-PROBE] canonical k ROOTED after ~8s\n"
        "DEBUG unrelated\n"
    )
    hits = xc.scan_logs([d])
    assert len(hits) == 3
    assert any("link_seal_refused" in h for h in hits)
    assert not any("unrelated" in h for h in hits)


def test_cli_scan_writes_its_output(tmp_path: Path, capsys):
    (tmp_path / "a.log").write_text("chat: accepted the pair room's invitation\n")
    out = tmp_path / "scan.txt"
    assert xc.main(["scan", "--logs", f"linux={tmp_path}", "--out", str(out)]) == 0
    assert "accepted the pair room" in out.read_text()


def test_summary_names_the_failing_step():
    stage, _, _ = _stage(message_delivered=False)
    md = xc.summary_markdown(stage.run())
    assert "FAIL at `messages` [message]" in md
    assert "| request:android<-linux | ok |" in md


# ── reopen + conversation ───────────────────────────────────────────────────


def test_reopening_returns_the_same_room_from_both_sides():
    stage, net, _ = _stage()
    rep = stage.run()
    assert rep.ok, rep.to_json()
    assert "same room" in _step(rep, "reopen").detail
    assert net.room_posts >= 1


def test_negative_a_second_room_for_the_same_pair_fails_reopen():
    stage, _, _ = _stage(reopen_new_room=True)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "reopen"
    assert "a second room for the same pair" in _step(rep, "reopen").detail


def test_the_conversation_carries_unicode_rtl_long_and_symbols_intact():
    stage, net, _ = _stage()
    rep = stage.run()
    assert rep.ok
    bodies = [m.body for m in net.messages]
    assert any("你好" in b and "🙂" in b for b in bodies)
    assert any("مرحبا" in b for b in bodies)
    assert any(len(b) > 1500 for b in bodies)
    assert any('"quotes"' in b and "\\" in b for b in bodies)


@pytest.mark.parametrize(
    "knob, why",
    [
        ({"drop_marker": "turn 4"}, "missing"),
        ({"duplicate_marker": "turn 5"}, "duplicated"),
        ({"mangle_unicode": True}, "missing"),
        ({"flip_mine_marker": "turn 3"}, "mine flag wrong"),
    ],
)
def test_negative_a_broken_conversation_fails_naming_what_broke(knob, why):
    stage, _, _ = _stage(**knob)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "conversation", rep.to_json()
    assert why in _step(rep, "conversation").detail


# ── diagnosis ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text, expect",
    [
        ("POST /v1/contacts -> 202 contacts.awaiting_key_body", "CIRISEdge#904"),
        ("contacts: CONTACT UNRESOLVED — the person is a contact", "CIRISEdge#907"),
        ("attested_key_id ciris-node-bootstrap-5pl5kvavvi resolves as neither a registered", "node keys first"),
        ("refused (membership_founding_member_unsigned): nobody joins", "founding record"),
        ("creator POST /v1/chat -> 403 chat.delegation_denied: delegated", "owner's own session"),
        ("creator POST /v1/chat -> 403 chat.author_signer_unavailable", "pen"),
        ('invitee_nodes=["ciris-node-bootstrap-uewp47am66: No(NotInAudience)"]', "no principal on the creator"),
        ("the invite was accepted but the room never became ready on both sides within 180s", "joiner not seated"),
        ("membership-plane row withheld — neither a member's node, a live invitee's node", "share no root"),
        ('dimension="chat:key_package:v1" audience="community" site="advertise"', "never published"),
        ('attestation_id="chat-6196d615" dimension="chat:welcome:v1" audience="self" site="advertise"', "ignores the supersedes placement"),
        ("android GET /v1/chat/x/messages -> 500 chat.room_key_failed: join", "joining the room with it failed"),
        (
            "linux could not send into chat:pair:v1:5a84 within 120s: HTTP 500 {\"error\": \"chat_message_attestation_in: "
            "seal chat content: substrate: attestation emission failed: key_grant rows for Epoch { minter_key_id: "
            "\\\"qa-runner-ciris-agent-5fdww2ppsb\\\", epoch: 0 } could not be emitted (write-path cohort_scope "
            "refused: caller's identity is not a member of any community containing the emitter's identity)\"",
            "minted under the AGENT key",
        ),
        ("key_grant set refused: NotGranted signer=qa-runner-ciris-agent-x", "agent-signed occurrence"),
        ("key_grant refused (signer_not_active_member): signer \"qa-runner-ciris-agent-x\"", "never seated"),
        (
            'pull blob=5382 outcome=Refused("axis 1: SenderNotApprovedForTier { content_kind: \\"cohort\\", '
            'sender: VerifiedOnly }")',
            "VerifiedOnly",
        ),
        (
            "blob scope routing: content is scoped to 'cohort' group 'chat:pair:v1:546f' but NO scope address table "
            "is installed — no derived address exists",
            "no scope address table",
        ),
        (
            'chat: the scope-address table refused the room verb="install" error=this node (qa-runner-ciris-agent-x) '
            'is not in the roster for group "cohort:chat:pair:v1:bda5"',
            "checks THIS node as the agent key",
        ),
        ('chat: transcript room=chat:pair:v1:012e unopened=2 unopened_reasons={"not_granted": 2}', "no key wrap matches"),
        (
            "android never read linux's message within 180s (row a67b present but unopened: not_fetched not held: 1b0e)",
            "no holds_bytes claim",
        ),
    ],
)
def test_known_failures_are_named_with_where_to_look(text, expect):
    found = xc.diagnose([text])
    assert found and expect in found[0], found


def test_an_unknown_failure_is_said_to_be_unknown(capsys):
    assert xc.diagnose(["something nobody has seen"]) == []
    stage, _, out = _stage(invite_delivered=False)
    rep = stage.run()
    assert _step(rep, "room").diagnosis == [] and any("UNKNOWN" in line for line in out)


def test_a_failed_step_carries_its_diagnosis_into_the_report_and_summary():
    stage, _, _ = _stage(key_body_arrives=False)
    rep = stage.run()
    st = _step(rep, "add:linux->android")
    assert any("CIRISEdge#904" in d for d in st.diagnosis)
    md = xc.summary_markdown(rep)
    assert "**Why `add:linux->android` failed**" in md and "likely:" in md and "CIRISEdge#904" in md
    assert "CIRISEdge#904" in json.loads(rep.to_json())["steps"][-1]["diagnosis"][0]


def test_the_trail_carries_the_nodes_own_error_text():
    r = xc.HttpResult(500, {"reason_id": "chat.community_create_failed", "error": "open_pair_room: refused (x)"})
    assert r.trail("creator POST /v1/chat") == (
        "creator POST /v1/chat -> 500 chat.community_create_failed: open_pair_room: refused (x)"
    )
    assert xc.HttpResult(200, {"error": "ignored on success"}).trail("x") == "x -> 200"


def test_scan_names_likely_causes_from_node_logs(tmp_path: Path):
    (tmp_path / "ciris-server.log").write_text(
        "WARN contacts: CONTACT UNRESOLVED — the person is a contact but resolves to no node here\n"
        "WARN open_pair_room: found room x: membership refused (membership_founding_member_unsigned)\n"
    )
    out, summary = tmp_path / "scan.txt", tmp_path / "summary.md"
    assert xc.main(["scan", "--logs", f"linux={tmp_path}", "--out", str(out), "--summary", str(summary)]) == 0
    text = out.read_text()
    assert "likely causes from linux's log" in text and "CIRISEdge#907" in text and "founding record" in text
    assert "CIRISEdge#907" in summary.read_text()


def test_a_room_that_never_keys_records_what_each_side_said():
    """The node's own words for 'not ready' are the evidence; the trail keeps each side's last read."""

    class NeverSeats(FakeTransport):
        def request(self, method, path, body=None, token=None):
            if self.net.room and path == f"/v1/chat/{self.net.room}/messages":
                return xc.HttpResult(200, {"messages": [{"kind": "system", "body": f"{self.name}: waiting for the key"}],
                                           "ready": False, "state": "joining"})
            return super().request(method, path, body, token)

    clock = FakeClock()
    net = FakeNet(clock=clock, fed={"linux": "alice-aaaa", "android": "bob-bbbb"})
    a = xc.Node("linux", NeverSeats(net, "linux"), "u", "p")
    b = xc.Node("android", NeverSeats(net, "android"), "u", "p")
    rep = xc.CrossChatStage(a, b, clock=clock, log=lambda _: None).run()
    assert rep.failed_step == "room"
    ev = " ".join(_step(rep, "room").evidence)
    for side in ("linux", "android"):
        assert f"{side} GET /v1/chat/" in ev and "ready=False" in ev and '"state": "joining"' in ev
        assert f"{side}: waiting for the key" in ev


def test_cross_device_clock_skew_reorders_turns_and_still_passes():
    """Run 40865537394: the emulator's clock ran ~33 ms behind the runner's, so
    android's turn 4 sorted before linux's turn 3 on BOTH nodes. Both sides agree
    and each sender's own turns are in order; across two clocks nothing more is
    knowable, so that is the property the stage enforces."""
    stage, _, _ = _stage(swap_pair=("turn 3", "turn 4"), swap_on="both")
    rep = stage.run()
    assert rep.ok, rep.to_json()


@pytest.mark.parametrize(
    "knob, why",
    [
        ({"swap_pair": ("turn 3", "turn 4"), "swap_on": "linux"}, "differs between"),
        ({"swap_pair": ("turn 3", "turn 5"), "swap_on": "both"}, "out of order"),
    ],
)
def test_negative_a_disagreeing_or_self_reordered_transcript_fails(knob, why):
    stage, _, _ = _stage(**knob)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "conversation", rep.to_json()
    assert why in _step(rep, "conversation").detail


# ── Cross-platform live video call tests ────────────────────────────────────


def _encode_incoming(
    codec_id: int,
    publisher: str,
    payload: bytes,
    frame_seq: Optional[int],
    layer: Tuple[int, int, int] = (0, 0, 0),
) -> bytes:
    import struct

    pub = publisher.encode("utf-8")
    flags = xc.CALL_FLAG_FRAME_SEQ if frame_seq is not None else 0
    return (
        struct.pack(">BBBBBH", xc.CALL_FRAME_VERSION, codec_id, layer[0], layer[1], layer[2], len(pub))
        + pub
        + (b"\x11" * 32)
        + struct.pack(">QQQBI", 1, 1, 1_700_000_000_000, flags, frame_seq or 0)
        + payload
    )


class _FakeCallBus:
    def __init__(
        self,
        fed: Dict[str, str],
        *,
        fragmenting: bool = True,
        drop_video: bool = False,
        refuse_video: bool = False,
    ) -> None:
        self.fed = fed
        self.fragmenting = fragmenting
        self.drop_video = drop_video
        self.refuse_video = refuse_video
        self.queues: Dict[str, List[object]] = {k: [] for k in fed}
        self.seq: Dict[str, int] = {k: 0 for k in fed}
        self.closed: List[str] = []

    def connect(self, name: str) -> "_FakeCallSocket":
        self.queues[name].append(
            json.dumps({"type": "ready", "frame_budget_bytes": 1200, "fragmenting": self.fragmenting})
        )
        return _FakeCallSocket(self, name)

    def forward(self, sender: str, raw: bytes) -> None:
        codec_id = raw[1]
        payload = raw[5:]
        if codec_id == xc.CALL_CODEC_AV1 and self.refuse_video:
            self.queues[sender].append(json.dumps({"type": "publish_refused", "reason": "over_budget"}))
            return
        if codec_id == xc.CALL_CODEC_AV1 and self.drop_video:
            return
        frame_seq = None
        if codec_id != xc.CALL_CODEC_AUDIO:
            self.seq[sender] += 1
            frame_seq = self.seq[sender]
        encoded = _encode_incoming(codec_id, self.fed[sender], payload, frame_seq)
        for peer in self.fed:
            if peer != sender:
                self.queues[peer].append(encoded)


class _FakeCallSocket:
    def __init__(self, bus: _FakeCallBus, name: str) -> None:
        self.bus = bus
        self.name = name

    def recv(self, timeout_s: float) -> Optional[object]:
        q = self.bus.queues[self.name]
        return q.pop(0) if q else None

    def send(self, data: bytes) -> None:
        self.bus.forward(self.name, data)

    def close(self) -> None:
        self.bus.closed.append(self.name)


class _FakeCallTransport:
    def __init__(self, bus: _FakeCallBus, name: str) -> None:
        self.bus = bus
        self.name = name

    def connect(self, path_and_query: str, token: Optional[str] = None) -> _FakeCallSocket:
        assert "ticket=" in path_and_query
        return self.bus.connect(self.name)


class _Calls:
    """The room's calls as a node pair keeps them: who is in which call, and who has been shown a ring.

    A join by a node that has been shown the other's ring answers that call. A join by a node that has not opens
    a new call of its own (two joins that cross). With `settles`, two calls in one room become one, the higher id
    giving way (ciris-server 0.6.6); without it each side stays alone in its own call (0.6.5)."""

    def __init__(self, ring_arrives: bool = True, settles: bool = True) -> None:
        self.ring_arrives, self.settles = ring_arrives, settles
        self.joined: Dict[str, str] = {}
        self.rung: set = set()
        self.opened = 0

    def join(self, name: str) -> Tuple[str, bool]:
        others = [cid for n, cid in self.joined.items() if n != name]
        if name in self.joined:
            return self.joined[name], False
        if name in self.rung and others:
            self.joined[name] = others[0]
            return others[0], False
        self.opened += 1
        self.joined[name] = f"call-{self.opened}-{name}"
        return self.joined[name], True

    def ringing(self, name: str, room: str) -> List[Dict[str, object]]:
        others = [cid for n, cid in self.joined.items() if n != name]
        if not (self.ring_arrives and others) or name in self.joined:
            return []
        self.rung.add(name)
        return [{"room": room, "call_id": others[0], "by": {"node": "other"}, "video": True, "since_ms": 5}]

    def state(self, name: str) -> Dict[str, object]:
        if self.settles and len(set(self.joined.values())) == 2:
            survivor = min(self.joined.values())
            self.joined = {n: survivor for n in self.joined}
        mine = self.joined.get(name)
        attendees = [n for n, cid in self.joined.items() if cid == mine]
        return {"legs": [{"peer": "other"}], "joined": {"call_id": mine, "attendees": attendees}}

    def leave(self, name: str) -> None:
        self.joined.pop(name, None)
        self.rung.discard(name)


class _CallHttpTransport(FakeTransport):
    def request(self, method, path, body=None, token=None):
        calls = self.net.call_state
        if self.net.room and path == f"/v1/chat/{self.net.room}/call" and method == "POST":
            call_id, opened = calls.join(self.name)
            return xc.HttpResult(
                200,
                {
                    "video_allowed": True,
                    "call_id": call_id,
                    "opened": opened,
                    "frames_socket": f"/v1/chat/{self.net.room}/call/frames",
                    "frames_ticket": f"tkt-{self.name}-{call_id}",
                },
            )
        if path == "/v1/calls/ringing" and method == "GET":
            return xc.HttpResult(200, {"ringing": calls.ringing(self.name, self.net.room or "")})
        if self.net.room and path == f"/v1/chat/{self.net.room}/call" and method == "GET":
            return xc.HttpResult(200, calls.state(self.name))
        if self.net.room and path == f"/v1/chat/{self.net.room}/call" and method == "DELETE":
            calls.leave(self.name)
            return xc.HttpResult(200, {"left": "left"})
        return super().request(method, path, body, token)


def _stage_with_call(ring_arrives: bool = True, settles: bool = True, **bus_kwargs):
    clock = FakeClock()
    fed = {"linux": "alice-aaaa", "android": "bob-bbbb"}
    # Production frames carry the node key_id as publisher, distinct from owner fed_id.
    node_keys = {"linux": "cirisagent-desktop-node-1111", "android": "cirisagent-android-node-2222"}
    net = FakeNet(clock=clock, fed=fed)
    net.call_state = _Calls(ring_arrives=ring_arrives, settles=settles)
    bus = _FakeCallBus(node_keys, **bus_kwargs)
    a = xc.Node("linux", _CallHttpTransport(net, "linux"), "u", "p", call_transport=_FakeCallTransport(bus, "linux"))
    b = xc.Node(
        "android", _CallHttpTransport(net, "android"), "u", "p", call_transport=_FakeCallTransport(bus, "android")
    )
    return xc.CrossChatStage(a, b, clock=clock, log=lambda _: None), bus


def test_cross_platform_video_call_exchanges_audio_and_16kb_video_both_ways():
    stage, bus = _stage_with_call()
    rep = stage.run()
    assert rep.ok, rep.to_json()
    st = _step(rep, "video_call")
    assert st.ok and st.layer == xc.LAYER_CALL
    assert "16384-byte AV1 video frames byte-exact" in st.detail
    assert set(bus.closed) == {"linux", "android"}


def test_cross_platform_video_call_fails_without_fragmenting():
    stage, _ = _stage_with_call(fragmenting=False)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "video_call" and rep.failed_layer == xc.LAYER_CALL
    assert "fragmenting=False" in _step(rep, "video_call").detail


def test_cross_platform_video_call_fails_on_publish_refused():
    stage, _ = _stage_with_call(refuse_video=True)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "video_call" and rep.failed_layer == xc.LAYER_CALL
    assert "publish_refused" in _step(rep, "video_call").detail


def test_cross_platform_video_call_fails_when_video_frames_never_arrive():
    stage, _ = _stage_with_call(drop_video=True)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "video_call" and rep.failed_layer == xc.LAYER_CALL
    assert "missing 16384-byte video" in _step(rep, "video_call").detail


def test_a_report_only_video_call_is_recorded_as_failed_and_does_not_fail_the_stage():
    """--video-call-report-only (3.0.1 on ciris-server 0.6.5): the call runs, its failure is on the record, the
    stage passes on its enforced steps and the steps after the call still run. Without the flag it fails."""
    stage, _ = _stage_with_call(drop_video=True)
    stage.video_call_report_only = True
    rep = stage.run()
    call = _step(rep, "video_call")
    assert not call.ok and not call.enforced and "missing 16384-byte video" in call.detail
    assert rep.ok, rep.to_json()
    assert _step(rep, "timed") is not None

    enforced, _ = _stage_with_call(drop_video=True)
    assert not enforced.run().ok


class _CountingTransport(_CallHttpTransport):
    """A node whose edge counters are read before and after the call: `mesh_dial_started` moves, no media token does."""

    reads = 0

    def request(self, method, path, body=None, token=None):
        if path == "/v1/federation/metrics":
            type(self).reads += 1
            started = 1 if type(self).reads <= 2 else 3  # two nodes read before the first call, then after it
            totals = {"mesh_dial_started": started, "mesh_media_dial_failed": 0, "mesh_row_received": 900}
            return xc.HttpResult(200, {"data": {"metrics_totals": totals}})
        return super().request(method, path, body, token)


def test_both_nodes_call_counters_are_kept_across_the_call():
    """Edge, 2026-12-08: a call that asks for no media link says nothing, so the gate keeps what moved on each node."""
    clock = FakeClock()
    net = FakeNet(clock=clock, fed={"linux": "alice-aaaa", "android": "bob-bbbb"})
    net.call_state = _Calls()
    bus = _FakeCallBus({"linux": "node-1111", "android": "node-2222"})
    _CountingTransport.reads = 0
    a = xc.Node("linux", _CountingTransport(net, "linux"), "u", "p", call_transport=_FakeCallTransport(bus, "linux"))
    b = xc.Node("android", _CountingTransport(net, "android"), "u", "p", call_transport=_FakeCallTransport(bus, "android"))
    rep = xc.CrossChatStage(a, b, clock=clock, log=lambda _: None).run()
    counters = _step(rep, "video_call:counters")
    assert counters.ok and not counters.enforced
    assert "linux: moved {'mesh_dial_started': 2}" in counters.detail
    assert "android: moved {'mesh_dial_started': 2}" in counters.detail
    assert "mesh_media_dial_failed" in counters.detail and "mesh_row_received" not in counters.detail
    assert rep.ok, rep.to_json()


def test_the_callee_answers_only_after_it_is_shown_the_ring_and_gets_the_callers_call():
    """#1424: one person rings, the other answers. The answer carries the caller's call id: one call in the room."""
    stage, _ = _stage_with_call()
    rep = stage.run()
    assert rep.ok, rep.to_json()
    call = _step(rep, "video_call")
    assert "android saw the ring after" in call.detail and "answered call call-1-linux" in call.detail


def test_a_ring_that_never_reaches_the_callee_fails_the_call_by_name():
    stage, _ = _stage_with_call(ring_arrives=False)
    rep = stage.run()
    assert not rep.ok and rep.failed_step == "video_call"
    assert "was never shown linux's ring within 45s" in _step(rep, "video_call").detail


def test_two_crossed_joins_settle_into_one_call_and_the_side_that_gave_way_gets_its_ticket():
    """ciris-server 0.6.6: both join at once, each opens a call, the higher id gives way and media flows."""
    stage, _ = _stage_with_call()
    rep = stage.run()
    crossed = _step(rep, "video_call_crossed")
    assert crossed.ok, crossed.detail
    assert "crossed joins opened call-2-linux and call-3-android, one call call-2-linux" in crossed.detail
    assert "(android gave way)" in crossed.detail and "16384-byte AV1 video frames byte-exact" in crossed.detail
    assert _step(rep, "video_call_crossed:counters") is not None


def test_two_crossed_joins_that_never_settle_fail_naming_both_calls():
    """ciris-server 0.6.5, the 3.0.1 gate: each side sat alone in its own call. The ring-then-answer call passes."""
    stage, _ = _stage_with_call(settles=False)
    rep = stage.run()
    assert _step(rep, "video_call").ok
    assert not rep.ok and rep.failed_step == "video_call_crossed"
    detail = _step(rep, "video_call_crossed").detail
    assert "never became one call within 30s" in detail
    assert "linux opened call-2-linux" in detail and "android opened call-3-android" in detail


class _ByIdSync:
    """POST /v1/contacts by ID 404s until `known_after` seconds (a fresh node's first sync, #1103)."""

    def __init__(self, clock: FakeClock, known_after: Optional[float]) -> None:
        self.clock, self.known_after, self.posts = clock, known_after, []

    def request(self, method, path, body=None, token=None):
        if path == "/v1/contacts" and method == "POST":
            self.posts.append(self.clock.now())
            if self.known_after is None or self.clock.now() < self.known_after:
                return xc.HttpResult(404, {"reason_id": "contacts.unknown_person"})
            return xc.HttpResult(200, {"key_id": "bob-bbbb"})
        if path == "/v1/contacts":
            return xc.HttpResult(200, {"contacts": [], "total": 0})
        return xc.HttpResult(404, {"detail": "no route"})


def _by_id_add(known_after: Optional[float]):
    clock = FakeClock()
    t = _ByIdSync(clock, known_after)
    a = xc.Node("linux", t, "u", "p", fed_id="alice-aaaa")
    b = xc.Node("android", t, "u", "p", fed_id="bob-bbbb")
    stage = xc.CrossChatStage(a, b, clock=clock, log=lambda _: None)
    return stage, a, b, t, clock


def test_a_by_id_add_that_404s_during_first_sync_retries_and_records_the_wait():
    stage, a, b, t, _ = _by_id_add(known_after=70.0)
    detail = stage.add(a, b, key_id="bob-bbbb", step="add-by-id:linux->android")
    assert detail.startswith("added (immediately; by-ID 404 for")
    assert "#1103" in detail
    gaps = [y - x for x, y in zip(t.posts, t.posts[1:])]
    assert gaps and min(gaps) >= xc.CrossChatStage.BY_ID_RETRY_S


def test_negative_a_by_id_add_that_404s_for_the_whole_deadline_fails_naming_1103():
    stage, a, b, t, clock = _by_id_add(known_after=None)
    with pytest.raises(xc.StepFailed) as e:
        stage.add(a, b, key_id="bob-bbbb", step="add-by-id:linux->android")
    assert "still 404s" in e.value.result.detail and "#1103" in e.value.result.detail
    assert clock.now() <= xc.Deadlines().add_s + xc.Deadlines().poll_s


def test_negative_a_code_add_that_404s_still_fails_fast():
    stage, a, b, t, _ = _by_id_add(known_after=None)
    b.code = "CODE-bob"
    with pytest.raises(xc.StepFailed):
        stage.add(a, b)
    assert len(t.posts) == 1
