"""One side of the pair's two calls (#1424): ring then answer, and two joins that cross.

Each half runs on its own runner and talks to its own node only, so each test here scripts ONE node: what it answers
to the join, the ring list, the call state, and what arrives on its frames socket."""

import json
import struct
from typing import Dict, List, Optional, Tuple

import pytest

import tools.qa_runner.cross_platform_chat as xc
from tools.qa_runner.cross_platform_chat import Deadlines, HttpResult, Node, StepFailed
from tools.qa_runner.nat_peer import CALL_LEAD_S, ROLE_REQUESTER, ROLE_RESPONDER, PeerContact, PeerHalf

ROOM = "group-room"


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


def _incoming(codec_id: int, payload: bytes) -> bytes:
    pub = b"peer-node"
    seq = None if codec_id == xc.CALL_CODEC_AUDIO else 1
    flags = xc.CALL_FLAG_FRAME_SEQ if seq is not None else 0
    return (
        struct.pack(">BBBBBH", xc.CALL_FRAME_VERSION, codec_id, 0, 0, 0, len(pub))
        + pub
        + (b"\x11" * 32)
        + struct.pack(">QQQBI", 1, 1, 1_700_000_000_000, flags, seq or 0)
        + payload
    )


class _Socket:
    """The node's frames socket: `ready`, then whatever the peer is scripted to send."""

    def __init__(self, frames: List[object]) -> None:
        self.queue: List[object] = [json.dumps({"type": "ready", "fragmenting": True}), *frames]
        self.sent: List[bytes] = []
        self.closed = False

    def recv(self, timeout_s: float) -> Optional[object]:
        return self.queue.pop(0) if self.queue else None

    def send(self, data: bytes) -> None:
        self.sent.append(data)

    def close(self) -> None:
        self.closed = True


class _Node:
    """One node as its own half sees it."""

    def __init__(self, me: str, clock: _Clock) -> None:
        self.me, self.clock = me, clock
        self.messages: List[Dict[str, object]] = []
        self.joins: List[str] = []  # the call id each POST join answers, in order
        self.ring_after_s: Optional[float] = None  # when a ring for the room shows, on the clock
        self.ring_call = "call-A"
        self.state: List[Tuple[str, int]] = []  # (call id, attendees) each GET of the call answers, last repeats
        self.peer_frames: List[object] = []
        self.sockets: List[_Socket] = []
        self.paths: List[str] = []
        self.left = 0

    def call(self, node: Node, method: str, path: str, body: Optional[object] = None) -> HttpResult:
        self.paths.append(f"{method} {path}")
        if path == f"/v1/chat/{ROOM}/messages" and method == "POST":
            self.messages.append({"body": body["body"], "mine": True})  # type: ignore[index]
            return HttpResult(200, {})
        if path == f"/v1/chat/{ROOM}/messages":
            return HttpResult(200, {"messages": self.messages})
        if path == "/v1/calls/ringing":
            rung = self.ring_after_s is not None and self.clock.t >= self.ring_after_s
            return HttpResult(200, {"ringing": [{"room": ROOM, "call_id": self.ring_call}] if rung else []})
        if path == f"/v1/chat/{ROOM}/call" and method == "POST":
            call_id = self.joins.pop(0)
            return HttpResult(200, {"call_id": call_id, "frames_ticket": f"tkt-{call_id}", "video_allowed": True})
        if path == f"/v1/chat/{ROOM}/call" and method == "GET":
            call_id, n = self.state.pop(0) if len(self.state) > 1 else self.state[0]
            return HttpResult(200, {"joined": {"call_id": call_id, "attendees": ["x"] * n}})
        if path == f"/v1/chat/{ROOM}/call" and method == "DELETE":
            self.left += 1
            return HttpResult(200, {})
        if path == "/v1/federation/metrics":
            return HttpResult(200, {"metrics_totals": {}})
        raise AssertionError(f"unexpected {method} {path}")

    def connect(self, path: str, token: Optional[str] = None) -> _Socket:
        self.paths.append(f"WS {path}")
        self.sockets.append(_Socket(list(self.peer_frames)))
        return self.sockets[-1]


def _half(role: str, me: str = "a", peer: str = "b") -> Tuple[PeerHalf, _Node, _Clock]:
    clock = _Clock()
    fake = _Node(me, clock)
    node = Node(me, None, "u", "p", token="t", fed_id=me, call_transport=fake)  # type: ignore[arg-type]
    deadlines = Deadlines(poll_s=1.0, send_s=30.0, receive_s=300.0)
    half = PeerHalf(node, PeerContact(peer, peer), role, "n1", clock=clock, deadlines=deadlines, log=lambda _l: None)
    half._call = fake.call  # type: ignore[method-assign]
    half.wall = lambda: 1000.0 + clock.t
    audio, ack, video = half._call_payloads(peer)
    fake.peer_frames = [_incoming(xc.CALL_CODEC_AUDIO, audio), _incoming(xc.CALL_CODEC_AV1, video)]
    fake.ack = _incoming(xc.CALL_CODEC_AUDIO, ack)  # type: ignore[attr-defined]
    return half, fake, clock


def _instant_from_peer(half: PeerHalf, fake: _Node, kind: str, at: float) -> None:
    fake.messages.append({"body": f"{half.text(kind, half.peer.name, half.me.name)} at={at:.3f}", "mine": False})


def test_the_requester_names_an_instant_calls_at_it_and_gets_the_peers_media() -> None:
    half, fake, clock = _half(ROLE_REQUESTER)
    fake.joins = ["call-A"]
    fake.peer_frames.append(fake.ack)  # type: ignore[attr-defined]
    detail = half.call_one_side(ROOM, crossed=False)
    assert fake.messages[0]["body"] == f"nat-peer ring-call a->b n1 at={1000.0 + CALL_LEAD_S:.3f}"
    assert "called at the instant (call call-A)" in detail
    assert "received b's audio and 16384-byte video byte-exact" in detail and "peer confirmed mine: yes" in detail
    assert clock.t >= CALL_LEAD_S, "the call is not placed before the instant"
    assert "WS /v1/chat/group-room/call/frames?ticket=tkt-call-A" in fake.paths
    assert fake.sockets[0].closed and fake.left == 1


def test_the_responder_joins_only_once_its_node_shows_the_ring_and_answers_that_call() -> None:
    half, fake, clock = _half(ROLE_RESPONDER)
    _instant_from_peer(half, fake, "ring-call", 1020.0)
    fake.ring_after_s, fake.joins = 27.0, ["call-A"]
    detail = half.call_one_side(ROOM, crossed=False)
    ring_reads = [i for i, p in enumerate(fake.paths) if p == "GET /v1/calls/ringing"]
    join = fake.paths.index("POST /v1/chat/group-room/call")
    assert len(ring_reads) > 5 and ring_reads[-1] < join, "it polled for the ring, and joined only after it showed"
    assert "shown the ring 7s after the call, answered call call-A" in detail


def test_a_ring_that_never_shows_fails_without_joining() -> None:
    half, fake, _ = _half(ROLE_RESPONDER)
    _instant_from_peer(half, fake, "ring-call", 1020.0)
    with pytest.raises(StepFailed) as exc:
        half.call_one_side(ROOM, crossed=False)
    assert "was never shown b's ring by 45s after the call" in exc.value.result.detail
    assert "POST /v1/chat/group-room/call" not in fake.paths and fake.left == 0


def test_an_answer_that_is_another_call_fails_as_two_calls_in_one_room() -> None:
    half, fake, _ = _half(ROLE_RESPONDER)
    _instant_from_peer(half, fake, "ring-call", 1020.0)
    fake.ring_after_s, fake.joins = 21.0, ["call-B"]
    with pytest.raises(StepFailed) as exc:
        half.call_one_side(ROOM, crossed=False)
    assert "answered the ring for call call-A and got call call-B: two calls in one room" in exc.value.result.detail
    assert fake.left == 1, "it leaves the call it joined"


def test_crossed_joins_the_side_that_gave_way_takes_a_ticket_for_the_surviving_call() -> None:
    half, fake, _ = _half(ROLE_RESPONDER)
    _instant_from_peer(half, fake, "crossed-call", 1020.0)
    fake.joins = ["call-B", "call-A"]
    fake.state = [("call-B", 1), ("call-B", 1), ("call-A", 2)]
    detail = half.call_one_side(ROOM, crossed=True)
    assert "opened call-B, in call call-A with b after 2s (my call gave way)" in detail
    assert "WS /v1/chat/group-room/call/frames?ticket=tkt-call-A" in fake.paths
    assert not [p for p in fake.paths if p.startswith("WS") and "tkt-call-B" in p], "the dead call's ticket is not used"
    assert "GET /v1/calls/ringing" not in fake.paths, "a crossed join does not wait for a ring"


def test_crossed_joins_the_side_that_kept_its_call_joins_once() -> None:
    half, fake, _ = _half(ROLE_REQUESTER)
    fake.joins = ["call-A"]
    fake.state = [("call-A", 1), ("call-A", 2)]
    detail = half.call_one_side(ROOM, crossed=True)
    assert "opened call-A, in call call-A with b after 1s;" in detail and "gave way" not in detail
    assert fake.paths.count("POST /v1/chat/group-room/call") == 1


def test_crossed_joins_that_never_meet_fail_saying_where_this_side_is() -> None:
    """ciris-server 0.6.5, the 3.0.1 gate: each side alone in the call it opened."""
    half, fake, _ = _half(ROLE_REQUESTER)
    fake.joins, fake.state = ["call-A"], [("call-A", 1)]
    with pytest.raises(StepFailed) as exc:
        half.call_one_side(ROOM, crossed=True)
    assert "opened call call-A and after 30s is in call call-A with 1 attendee(s), not in one call of two" in (
        exc.value.result.detail
    )
    assert fake.left == 1 and not fake.sockets


def test_an_instant_read_too_late_is_reported_as_no_test_of_crossed_joins() -> None:
    half, fake, _ = _half(ROLE_RESPONDER)
    _instant_from_peer(half, fake, "crossed-call", 990.0)
    with pytest.raises(StepFailed) as exc:
        half.call_one_side(ROOM, crossed=True)
    assert "read the instant 10s after it: the joins did not cross" in exc.value.result.detail
    assert "POST /v1/chat/group-room/call" not in fake.paths


def test_media_that_never_arrives_fails_with_what_was_received() -> None:
    half, fake, _ = _half(ROLE_REQUESTER)
    fake.joins, fake.peer_frames = ["call-A"], []
    with pytest.raises(StepFailed) as exc:
        half.call_one_side(ROOM, crossed=False)
    assert "got no audio or video from b" in exc.value.result.detail and "0 frame(s) received" in exc.value.result.detail
    assert fake.sockets[0].sent, "it kept sending its own"


def test_a_side_with_the_peers_media_says_so_in_its_own_audio() -> None:
    """So the peer, still waiting, is not hung up on: an ack in my audio once I have theirs, then a bounded stay."""
    half, fake, _ = _half(ROLE_REQUESTER)
    fake.joins = ["call-A"]
    detail = half.call_one_side(ROOM, crossed=False)
    assert "peer confirmed mine: not seen" in detail
    _, my_ack, _ = half._call_payloads("a")
    assert any(frame.endswith(my_ack) for frame in fake.sockets[0].sent)


def _long_frame(half: PeerHalf, seq: int, sent_ms: int, size: int) -> bytes:
    from tools.qa_runner.nat_peer import LONG_FRAME_HEADER

    tag = f"ciris-long-{half.peer.name}-{half.nonce}|".encode()
    body = tag + LONG_FRAME_HEADER.pack(seq, sent_ms)
    return _incoming(xc.CALL_CODEC_AV1, body + b"\x5a" * (size - len(body)))


def test_a_long_call_streams_at_its_rate_and_reports_loss_rate_and_latency() -> None:
    """Eric's relayed-video cost test: a sustained stream each way, with what arrived measured on this side."""
    from tools.qa_runner.nat_peer import LongCall

    half, fake, clock = _half(ROLE_REQUESTER)
    fake.joins = ["call-A"]
    spec = LongCall.parse("20:10:1000")
    # The peer's frames 0..199 sent at the instant + n/10 s, every fifth one lost, each arriving 80 ms later.
    start_ms = int((1000.0 + CALL_LEAD_S) * 1000)
    fake.peer_frames = [_long_frame(half, n, start_ms + n * 100 - 80, 1000) for n in range(200) if n % 5]
    detail = half.call_one_side(ROOM, crossed=False, long=spec, index=1)
    stats = half.long_stats[0]
    assert stats["received_unique"] == 160 and stats["peer_highest_seq"] == 199 and stats["loss"] == 0.2
    assert 190 <= stats["sent_frames"] <= 201, stats
    assert "20s at 10 fps x 1000 B (80 kbit/s each way)" in detail and "20.0% lost" in detail
    times = half.long_times[0]
    assert times["call"] == "call:long1" and times["ended_utc"].endswith("Z")


def test_long_call_specs_are_bounded() -> None:
    from tools.qa_runner.nat_peer import LongCall

    with pytest.raises(ValueError):
        LongCall.parse("3600:30:16384")
    assert LongCall.parse("300:15:4096").kbps == pytest.approx(491.52)


def test_add_by_both_makes_the_responder_add_by_code_instead_of_waiting_for_a_request(monkeypatch) -> None:
    """Two unannounced people connect by EACH adding the other's code (CIRISPersist#1140); no request crosses."""
    half, _fake, _clock = _half("responder")
    half.both_add = True
    ran: list = []
    monkeypatch.setattr(PeerHalf, "_step", lambda self, name, layer, fn: ran.append(name) or type("R", (), {"ok": False})())
    half.run_half()
    assert ran == [f"ready:{half.me.name}"]  # the first failing step stops the plan; check the plan itself below
    ran.clear()
    monkeypatch.setattr(PeerHalf, "_step", lambda self, name, layer, fn: ran.append(name) or type("R", (), {"ok": name != "room"})())
    half.run_half()
    assert any(n.startswith(("add:", "add-by-id:")) for n in ran) and any(n.startswith("mutual:") for n in ran)
    assert not any(n.startswith(("request:", "accept:", "cleared:")) for n in ran)
