"""ONE CHAT WITH A PERSON IS THE ONE CHAT, as a person sees it. Scenarios for CIRISHarness's node mesh: no app, invented
people, every node on this machine (.github/workflows/one-chat.yml runs them).

`one_chat_second_device`: two people open the chat at the same moment, so there are two rooms and one of the two is left
with the other's invitation. Both then add a second device and tap the contact as soon as it is listed there, before the
rest has arrived. Whatever the node does inside, the person must see one chat: the one their first device shows, with
what was said before, one row in the list, and the contact's name.
"""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ciris_harness.server.mesh import MeshError, Node, wait_for  # type: ignore[import-not-found]
from ciris_harness.server.scenarios import Ctx, stage_codes_both_ways  # type: ignore[import-not-found]

TOPOLOGIES = {
    "two-people": {"nodes": [{"id": "alice"}, {"id": "bob"}]},
    "two-people-two-devices": {
        "nodes": [{"id": "alice"}, {"id": "bob"}, {"id": "alice2", "claim": False}, {"id": "bob2", "claim": False}]
    },
    # As in the field: nobody gives out an address, every link goes over a relay and through a wire that can be slowed.
    "two-people-two-devices-hidden": {
        "nodes": [
            {"id": "canonical", "canonical": True, "claim": True},
            {"id": "alice", "hidden": True, "wired": True},
            {"id": "bob", "hidden": True, "wired": True},
            {"id": "alice2", "claim": False, "hidden": True, "wired": True},
            {"id": "bob2", "claim": False, "hidden": True, "wired": True},
        ]
    },
    "two-people-hidden": {
        "nodes": [
            {"id": "canonical", "canonical": True, "claim": True},
            {"id": "alice", "hidden": True, "wired": True},
            {"id": "bob", "hidden": True, "wired": True},
        ]
    },
}


def _rooms_with(n: Node, person: str) -> List[Dict[str, Any]]:
    st, body = n.api("GET", "/v1/communities")
    rows = (body or {}).get("communities") or [] if st == 200 and isinstance(body, dict) else []
    return [r for r in rows if r.get("chat_with") == person]


def _contact(n: Node, person: str) -> Optional[Dict[str, Any]]:
    st, body = n.api("GET", "/v1/contacts")
    rows = (body or {}).get("contacts") or [] if st == 200 and isinstance(body, dict) else []
    return next((r for r in rows if person in (r.get("fed_id"), r.get("key_id"), r.get("identity"))), None)


def _tap(n: Node, person: str) -> Dict[str, Any]:
    """What the app does when a contact is tapped, and what it is told."""
    st, b = n.api("POST", "/v1/chat", {"key_id": person, "connect_request": True}, timeout=40)
    b = b if isinstance(b, dict) else {}
    return {
        "status": st,
        "room": b.get("community_id"),
        "state": b.get("state"),
        "member": b.get("already_member"),
        "fresh": b.get("freshly_created"),
        "reason": b.get("reason_id"),
    }


def _short(r: Optional[str]) -> str:
    return (r or "-").replace("group-", "")[:6]


def stage_named(ctx: Ctx) -> None:
    for n in [x for x in ctx.mesh.people if x.token]:
        ctx.values.setdefault("name", {})[n.person] = f"{n.name.capitalize()} {os.urandom(2).hex()}"
        n.must("PUT", "/v1/self/name", {"display_name": ctx.values["name"][n.person]})


def stage_both_open(ctx: Ctx) -> None:
    a, b = ctx.pair()
    said: Dict[str, Any] = {}
    gate = threading.Barrier(2)

    def press(me: Node, other: Node) -> None:
        gate.wait()
        said[me.name] = _tap(me, other.person)

    ts = [threading.Thread(target=press, args=x) for x in ((a, b), (b, a))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    rooms = {k: v["room"] for k, v in said.items()}
    ctx.step(
        "both_open",
        proves="two people open the chat at the same moment",
        answers={k: {**v, "room": _short(v["room"])} for k, v in said.items()},
        two_rooms=len(set(rooms.values())) == 2,
    )
    ctx.values["founded"] = rooms

    def settled() -> Optional[str]:
        ra, rb = _tap(a, b.person), _tap(b, a.person)
        ok = ra["room"] and ra["room"] == rb["room"] and ra["member"] and rb["member"]
        return ra["room"] if ok else None

    room = wait_for("the two first devices to agree on one chat", settled, 120, every=3)
    ctx.values["room"] = room
    held = {n.name: [_short(i.get("community_id") or i.get("room")) for i in _invites(n)] for n in (a, b)}
    ctx.step(
        "both_open:settled", proves="the two first devices show one chat", room=_short(room), invitations_left=held
    )


def _invites(n: Node) -> List[Dict[str, Any]]:
    st, body = n.api("GET", "/v1/self/invites")
    if st != 200 or not isinstance(body, dict):
        return []
    return body.get("invites") or body.get("invitations") or []


def stage_words(ctx: Ctx) -> None:
    a, b = ctx.pair()
    room = ctx.values["room"]
    texts = []
    for src, dst in ((a, b), (b, a), (a, b)):
        text = f"{src.name} says {os.urandom(3).hex()}"
        st, _ = src.say(room, text)
        if st not in (200, 201, 202):
            raise MeshError(f"say {st}")
        wait_for(
            f"{dst.name} to read it",
            lambda d=dst, t=text: any(m.get("body") == t for m in d.messages(room)),
            90,
            every=1,
        )
        texts.append(text)
    ctx.values["texts"] = texts
    ctx.step("words", proves="three messages, read by the other", n=len(texts))


def _join(ctx: Ctx, owner: Node, new: Node) -> None:
    """The add-device code, up to the new device's owner session. No waiting beyond that: a person taps at once."""
    st, opened = owner.api("POST", "/v1/self/add-device", {})
    code = (opened or {}).get("code") if isinstance(opened, dict) else None
    if st != 200 or not code:
        raise MeshError(f"add-device window {st}: {opened}")
    st, asked = new.api(
        "POST", "/v1/setup/add-device", {"code": code, "label": new.name, "device_class": "phone"}, token=None
    )
    if st != 202:
        raise MeshError(f"join {st}: {asked}")

    def held() -> Optional[Dict[str, Any]]:
        s, l = owner.api("GET", "/v1/self/add-device")
        return next((r for r in (l or {}).get("requests", []) if r.get("state") == "held"), None) if s == 200 else None

    h = wait_for(f"{owner.name} to hold the request", held, 180, every=0.5)
    st, conf = owner.api("POST", f"/v1/self/add-device/{h['link']}/confirm", {})
    if st != 200:
        raise MeshError(f"confirm {st}: {conf}")

    def seated() -> bool:
        s, j = new.api("GET", "/v1/setup/add-device", token=None)
        if s == 200 and isinstance(j, dict) and j.get("state") in ("failed", "denied", "expired"):
            raise MeshError(f"the join ended: {j}")
        return s == 200 and isinstance(j, dict) and j.get("state") == "seated"

    wait_for(f"{new.name} to be seated", seated, 240, every=0.25)
    st, sess = new.api(
        "POST", "/v1/setup/add-device/session", {"pickup": (asked or {}).get("session_pickup")}, token=None
    )
    new.token = (sess or {}).get("access_token") if isinstance(sess, dict) else None
    new.person = owner.person
    if not new.token:
        raise MeshError(f"no session on {new.name}: {st} {sess}")


# When the first tap comes after the contact is listed, and which taps follow (seconds after the first).
FIRST_TAP = float(os.environ.get("ONECHAT_FIRST_TAP", "0"))
TAPS = tuple(float(x) for x in os.environ.get("ONECHAT_TAPS", "0,1,2,4,8,15,30,60").split(","))
# A slow second device (a phone with a full store, a bad line): the rate of its link, 0 = as fast as the machine.
SLOW_KBIT = float(os.environ.get("ONECHAT_SLOW_KBIT", "0"))
#: How long a word takes on that line, one way.
SLOW_DELAY_MS = float(os.environ.get("ONECHAT_SLOW_DELAY", "150"))
#: How long the new device has for the contact to be listed.
LIST_WAIT_S = float(os.environ.get("ONECHAT_LIST_WAIT", "300"))
# The person's first device stops answering for so many seconds at the moment the second one learns of the contact, as a
# laptop does whose lid is closed. 0 = it stays. This makes 0.7.7 found a room of its own every time.
HOLD_S = float(os.environ.get("ONECHAT_HOLD_S", "0"))
NAME_WAIT = float(os.environ.get("ONECHAT_NAME_WAIT", "60"))
#: Everybody writes at once. What a new device doesn't show in that moment is no fault yet: `everywhere` judges it, later.
QUICK = NAME_WAIT < 5


def stage_joined_before(ctx: Ctx) -> None:
    """Both people have a second device from before they knew each other, and it is switched off (a phone in a drawer)."""
    a, b = ctx.pair()
    for owner, new in ((a, ctx.mesh.nodes["alice2"]), (b, ctx.mesh.nodes["bob2"])):
        _join(ctx, owner, new)
        time.sleep(8)  # what a joining device is still given
        new.stop()
        ctx.step(
            f"joined_before:{new.name}", proves="the second device is one of the person's, knows nobody, and is off"
        )
    ctx.values["was_off"] = True


def stage_codes_first_devices(ctx: Ctx) -> None:
    """The two devices that are on exchange their codes, over the relay both dial."""
    off = {n: ctx.mesh.nodes[n].token for n in ("alice2", "bob2")}
    for n in off:
        ctx.mesh.nodes[n].token = None
    try:
        stage_codes_both_ways(ctx)
    finally:
        for n, token in off.items():
            ctx.mesh.nodes[n].token = token


def _listed_after(ctx: Ctx, new: Node, other: Node) -> float:
    """How long the new device takes to list the contact.

    On a very slow line it may not do so at all (server 0.7.8, 2 of 14 rounds at 200 kbit/s): the contact came before
    the key it is checked with, and the node gives up asking for it until it has a new link. It is a known problem in
    our release notes, which say to start the app again. So that is what is done here, and it has to help.
    """
    t0 = time.monotonic()

    def contact() -> Optional[Dict[str, Any]]:
        return _contact(new, other.person)

    try:
        wait_for(f"{new.name} to list {other.name}", contact, LIST_WAIT_S, every=0.1)
    except MeshError:
        if not SLOW_KBIT:
            raise
        new.stop()
        new.start()
        t1 = time.monotonic()
        wait_for(f"{new.name} to list {other.name} after it was started again", contact, 120, every=0.1)
        ctx.step(
            f"known:{new.name}",
            proves="known problem on a very slow line: the contact came only after the device was started again",
            late=True,
            secs=round(time.monotonic() - t1, 1),
        )
    return round(time.monotonic() - t0, 1)


def stage_second_devices(ctx: Ctx) -> None:
    """Both people's second device is added, or switched on again, and the other is tapped there as soon as they are listed."""
    a, b = ctx.pair()
    room = ctx.values["room"]
    for owner, new, other in ((a, ctx.mesh.nodes["alice2"], b), (b, ctx.mesh.nodes["bob2"], a)):
        settled = [r.get("community_id") for r in _rooms_with(owner, other.person)]
        room = ctx.values["room"] = settled[0] if len(settled) == 1 else room
        lost = ctx.values["founded"][owner.name] != room
        for w in ctx.mesh.wires.get(new.name, []) if SLOW_KBIT else []:
            w.impair(rate_kbit=SLOW_KBIT, delay_ms=SLOW_DELAY_MS, jitter_ms=40)
        side = "their own room was given up" if lost else "their room was kept, the other's invitation is left over"
        if ctx.values.get("was_off"):
            new.start()
        else:
            _join(ctx, owner, new)
        listed = _listed_after(ctx, new, other)
        if HOLD_S:
            os.killpg(owner.proc.pid, signal.SIGSTOP)
            threading.Timer(HOLD_S, os.killpg, (owner.proc.pid, signal.SIGCONT)).start()
        time.sleep(FIRST_TAP)
        t1 = time.monotonic()
        pages = _Pages(new)
        taps: List[Tuple[float, Dict[str, Any]]] = []
        for at in TAPS:
            time.sleep(max(0.0, at - (time.monotonic() - t1)))
            taps.append((round(time.monotonic() - t1, 1), _tap(new, other.person)))
        slow = pages.end()
        ctx.step(
            f"pages:{new.name}",
            proves="meanwhile the lists on the new device are read from its store",
            slowest_ms=slow,
            machine_load=os.getloadavg()[0],
        )
        if any(ms > PAGE_MS for ms in slow.values()):
            ctx.step.fail(
                f"pages_NOT:{new.name}",
                "a list waited for the network",
                [new],
                r"slow mail pass|request slow|lock_wait",
                slowest_ms=slow,
            )
        story = [f"{t}s {_short(r['room'])} {r['state'] or ('open' if r['member'] else '-')}" for t, r in taps]

        # The one chat is the one the person's first device shows now, whichever room that is by now; after its silence it
        # gets a minute to hear of it.
        def agreed() -> Optional[str]:
            shown = [r.get("community_id") for r in _rooms_with(owner, other.person)]
            return shown[0] if len(shown) == 1 and shown[0] == taps[-1][1]["room"] else None

        try:
            # Before an update it doesn't matter: that version is known to get it wrong, and is there to do so.
            now = wait_for(
                "the first device to show the chat the tap opens",
                agreed,
                4 if os.environ.get("CIRIS_HARNESS_ROLL_TO") else 60,
                every=2,
            )
        except MeshError:
            shown = [r.get("community_id") for r in _rooms_with(owner, other.person)]
            now = shown[0] if len(shown) == 1 else room
        wrong = [s for s, (_, r) in list(zip(story, taps))[-1:] if r["room"] != now]
        if now != room:
            moved = "a tap made another room, and the chat moved there: nobody sees it once both have 0.7.8, a contact on an older version gets a second chat"
            if HOLD_S >= 120:  # a device that heard nothing for two minutes may start a chat
                ctx.step(f"new_room:{new.name}", proves=moved, was=_short(room), now=_short(now))
            else:
                ctx.step.fail(
                    f"new_room_NOT:{new.name}",
                    moved,
                    [new, owner],
                    r"one chat|connect request|founded|getting",
                    was=_short(room),
                    now=_short(now),
                )
            room = ctx.values["room"] = now
        ctx.step(
            f"tap:{new.name}",
            proves="each tap on the contact opens the chat the first device shows",
            side=side,
            the_chat=_short(room),
            contact_listed_after=listed,
            first_tap_after=FIRST_TAP,
            first_device_silent=HOLD_S,
            taps=story,
        )
        if wrong:
            ctx.step.fail(
                f"tap_NOT:{new.name}",
                f"after a minute a tap on the contact still opens another room than the first device shows ({side})",
                [new, owner],
                r"accepted|invitation|connect request|two rooms|pair",
                wrong=wrong,
            )

        rows = _rooms_with(new, other.person)
        ctx.step(
            f"list:{new.name}",
            proves="the list shows one chat with the person",
            rows=[_short(r.get("community_id")) for r in rows],
        )
        if [r.get("community_id") for r in rows] != [room]:
            ctx.step.fail(
                f"list_NOT:{new.name}",
                "the list must have one row for the person, the one chat",
                [new],
                r"two rooms|pair",
                rows=[_short(r.get("community_id")) for r in rows],
            )

        seen: Dict[str, int] = {}

        def reads() -> bool:
            chat = taps[-1][1]["room"] or room
            seen["n"] = sum(1 for m in new.messages(chat) if m.get("body") in ctx.values["texts"])
            return seen["n"] == len(ctx.values["texts"])

        try:
            wait_for("the new device to read what was said before", reads, NAME_WAIT, every=2)
            ctx.step(f"history:{new.name}", proves="the chat a tap opens has what was said before", n=seen["n"])
        except MeshError:
            if QUICK:
                ctx.step(f"history_later:{new.name}", proves="not all of it in the first second", n=seen.get("n"))
            else:
                ctx.step.fail(
                    f"history_NOT:{new.name}",
                    "the chat a tap opens does not have what was said before",
                    [new, owner],
                    r"not opened|key_not_held|seating",
                    n=seen.get("n"),
                    of=len(ctx.values["texts"]),
                )

        want = ctx.values["name"][other.person]
        got: Dict[str, Any] = {}

        def named() -> bool:
            c = _contact(new, other.person) or {}
            got["name"] = c.get("display_name") or c.get("given_name")
            return bool(got["name"] == want)

        try:
            wait_for("the contact's name", named, NAME_WAIT, every=2)
            ctx.step(f"name:{new.name}", proves="the new device shows the contact's name", shown=got["name"])
        except MeshError:
            if QUICK:
                ctx.step(f"name_later:{new.name}", proves="not there in the first second", got=got.get("name"))
            else:
                ctx.step.fail(
                    f"name_NOT:{new.name}",
                    "the new device never showed the contact's name",
                    [new],
                    r"names",
                    got=got.get("name"),
                    want=want,
                )


def stage_write_everywhere(ctx: Ctx) -> None:
    """What is written on the second device in the chat a tap opens is read by everybody in THEIR one chat."""
    a, b = ctx.pair()
    for new, first, other in ((ctx.mesh.nodes["alice2"], a, b), (ctx.mesh.nodes["bob2"], b, a)):
        opened = _tap(new, other.person)
        chat = opened["room"]
        text = f"{new.name} says {os.urandom(3).hex()}"
        st, body = new.say(chat, text, seating_wait=40) if chat else (0, None)
        ctx.step(
            f"write:{new.name}", proves="the second device writes in the chat it opened", room=_short(chat), status=st
        )
        if st in (200, 201, 202):
            if opened["state"] == "invited" and not opened["member"]:
                # Where the other person hasn't come in yet (the app doesn't let you write there): theirs can't read it.
                ctx.values.setdefault("alone", {})[text] = new.person
            else:
                ctx.values.setdefault("strays", []).append(text)
        if st not in (200, 201, 202):
            ctx.step.fail(
                f"write_NOT:{new.name}",
                "the second device could not write in the chat it opened",
                [new],
                r"seating|refus",
                answer=str(body)[:200],
            )
            continue
        for reader, person in ((first, other.person), (other, new.person)):
            try:
                wait_for(
                    f"{reader.name} to read it",
                    lambda r=reader, p=person: any(m.get("body") == text for m in r.messages(_tap(r, p)["room"] or "")),
                    60,
                    every=2,
                )
                ctx.step(f"write_read:{new.name}->{reader.name}", proves="and it is read in the one chat there")
            except MeshError:
                ctx.step.fail(
                    f"write_read_NOT:{new.name}->{reader.name}",
                    "written on the second device, never shown in the other's chat",
                    [new, reader],
                    r"not opened|admitted|seating",
                    room=_short(chat),
                )


#: Edge 47.7 can bring a message two to three minutes late to a second device (its text is asked for again only then), and
#: the first seconds after an update belong to the healing. What comes in this time is said, and is not a failure.
LATE_S = 240


def _keep_counters(ctx: Ctx) -> None:
    """Every node's counters as they are when something is missing (ONECHAT_KEEP names the folder)."""
    folder = os.environ.get("ONECHAT_KEEP")
    for n in ctx.mesh.nodes.values() if folder else []:
        if n.token:
            status, body = n.api("GET", "/v1/federation/metrics", timeout=60)
            with open(os.path.join(str(folder), f"counters.{n.name}.json"), "w", encoding="utf-8") as out:
                json.dump({"status": status, "body": body}, out, indent=1)


def stage_roll(ctx: Ctx) -> None:
    """The same homes on the new build (CIRIS_HARNESS_ROLL_TO)."""
    new_bin = os.environ.get("CIRIS_HARNESS_ROLL_TO")
    if not new_bin:
        ctx.step.skip("roll", "CIRIS_HARNESS_ROLL_TO names no new build")
        return
    from pathlib import Path

    for n in ctx.mesh.nodes.values():
        tok = n.token
        n.stop()
        n.binary = Path(new_bin)
        secs = n.start()
        st, _ = n.api("GET", "/v1/auth/me")
        if st != 200 and not n.name.endswith("2"):
            n.login()
        ctx.step(
            f"roll:{n.name}",
            proves="the new build starts on the home",
            secs=secs,
            session_kept=st == 200,
            had_session=bool(tok),
        )
    ctx.values["healing"] = True


def stage_one_everywhere(ctx: Ctx) -> None:
    """What each person sees on each of their devices, with no tap before: one chat with the other, the same everywhere, with
    everything that was said, whichever room it was said in. Then each writes, and everybody reads it."""
    a, b = ctx.pair()
    seats = [
        (ctx.mesh.nodes[n], other)
        for n, other in (("alice", b), ("bob", a), ("alice2", b), ("bob2", a))
        if n in ctx.mesh.nodes and ctx.mesh.nodes[n].token
    ]
    alone: Dict[str, str] = ctx.values.get("alone", {})
    said = {
        n.name: [
            *ctx.values["texts"],
            *ctx.values.get("strays", []),
            *(t for t, who in alone.items() if who == n.person),
        ]
        for n, _ in seats
    }
    seen: Dict[str, Any] = {}

    def one() -> bool:
        for n, other in seats:
            rows = _rooms_with(n, other.person)
            got = [m.get("body") for m in n.messages(rows[0].get("community_id"))] if len(rows) == 1 else []
            seen[n.name] = {
                "rows": [_short(r.get("community_id")) for r in rows],
                "names": [r.get("display_name") for r in rows],
                "read": f"{sum(t in got for t in said[n.name])}/{len(said[n.name])}",
                "twice": sorted({_short(t) for t in got if t and got.count(t) > 1}),
            }
        return (
            all(len(v["rows"]) == 1 and len(set(v["read"].split("/"))) == 1 and not v["twice"] for v in seen.values())
            and len({v["rows"][0] for v in seen.values()}) == 1
        )

    t0 = time.monotonic()
    try:
        wait_for("one chat everywhere", one, 180, every=3)
        ctx.step(
            "everywhere",
            proves="every device lists one chat with the person, the same one, with everything that was said, and nothing was tapped",
            secs=round(time.monotonic() - t0),
            seen=seen,
        )
    except MeshError:
        _keep_counters(ctx)
        ctx.step.fail(
            "everywhere_NOT",
            "not every device shows the same one chat with everything in it",
            [n for n, _ in seats],
            r"one chat|pair|chosen|winner|getting",
            seen=seen,
        )
    wants = {n.name: ctx.values["name"][other.person] for n, other in seats}
    names: Dict[str, List[Any]] = {}

    def named() -> bool:
        names.update({n.name: [r.get("display_name") for r in _rooms_with(n, other.person)] for n, other in seats})
        return all(names[k] == [v] for k, v in wants.items())

    t0 = time.monotonic()
    try:
        wait_for("every chat to have the other's name", named, 60, every=2)
        ctx.step(
            "everywhere:names", proves="every chat is titled with the other's name", secs=round(time.monotonic() - t0)
        )
    except MeshError:
        ctx.step.fail(
            "everywhere_NOT:names",
            "a chat is not titled with the other's name",
            [n for n, _ in seats],
            r"names",
            seen=names,
            want=wants,
        )
    fresh = []
    for n, other in seats:
        room = _tap(n, other.person)["room"]
        text = f"{n.name} writes at the end {os.urandom(2).hex()}"
        st, body = n.say(room, text, seating_wait=40) if room else (0, None)
        fresh.append(text)
        if st not in (200, 201, 202):
            ctx.step.fail(
                f"end_write_NOT:{n.name}",
                "could not write in the chat a tap opened",
                [n],
                r"seating|refus",
                status=st,
                answer=str(body)[:200],
                room=_short(room),
            )
    left: Dict[str, List[str]] = {}

    def all_read() -> bool:
        for n, other in seats:
            rows = _rooms_with(n, other.person)
            got = [m.get("body") for m in n.messages(rows[0].get("community_id"))] if rows else []
            left[n.name] = [t for t in fresh if t not in got]
        return not any(left.values())

    t0 = time.monotonic()
    try:
        wait_for("everybody to read everything", all_read, 60, every=2)
        ctx.step(
            "end_read",
            proves="what each device writes is read on all of them within a minute",
            n=len(fresh),
            secs=round(time.monotonic() - t0),
        )
    except MeshError:
        missing = {k: v for k, v in left.items() if v}
        _keep_counters(ctx)
        try:
            wait_for("the missing message to come at all", all_read, LATE_S, every=5)
            ctx.step(
                "end_read",
                proves="and what is late comes by itself",
                n=len(fresh),
                secs=round(time.monotonic() - t0),
                late=missing,
            )
        except MeshError:
            ctx.step.fail(
                "end_read_NOT",
                "a message written at the end is missing somewhere",
                [n for n, _ in seats],
                r"not opened|admitted|grant",
                missing=missing,
                came=f"not in {time.monotonic() - t0:.0f} s",
            )
    rest: Dict[str, Any] = {"since": time.monotonic(), "rooms": None}

    def at_rest() -> Optional[str]:
        rooms = [[r.get("community_id") for r in _rooms_with(n, other.person)] for n, other in seats]
        if rooms != rest["rooms"]:
            rest.update(since=time.monotonic(), rooms=rooms)
        still = time.monotonic() - rest["since"] >= (45 if ctx.values.get("healing") else 0)
        return rooms[0][0] if still and all(r == rooms[0] and len(r) == 1 for r in rooms) else None

    t0 = time.monotonic()
    try:
        ctx.values["room"] = wait_for("the chat to stay in one room on every device", at_rest, 300, every=3)
        ctx.step(
            "at_rest",
            proves="the chat stays in one room, the same on every device",
            room=_short(ctx.values["room"]),
            secs=round(time.monotonic() - t0),
        )
    except MeshError:
        ctx.step.fail(
            "at_rest_NOT",
            "the chat does not come to rest in one room on every device",
            [n for n, _ in seats],
            r"one chat|pair",
            rows={n.name: [_short(x) for x in r] for (n, _), r in zip(seats, rest["rooms"] or [])},
        )


PAGE_MS = float(os.environ.get("ONECHAT_PAGE_MS", "2000"))


class _Pages(threading.Thread):
    """Reads the pages with the chats once a second, as an open app does, and keeps the slowest answer of each."""

    def __init__(self, node: Node) -> None:
        super().__init__(daemon=True)
        self.node, self.slowest, self.over = (
            node,
            {"/v1/communities": 0, "/v1/contacts": 0, "/v1/self/invites": 0},
            threading.Event(),
        )
        self.start()

    def run(self) -> None:
        while not self.over.is_set():
            for path in self.slowest:
                t0 = time.monotonic()
                self.node.api("GET", path, timeout=180)
                self.slowest[path] = max(self.slowest[path], round((time.monotonic() - t0) * 1000))
            self.over.wait(1)

    def end(self) -> Dict[str, int]:
        self.over.set()
        self.join(180)
        return dict(self.slowest)


MUTE_S = float(os.environ.get("ONECHAT_MUTE_S", "75"))


def stage_mute_relay(ctx: Ctx) -> None:
    """The relay keeps its connections and answers nothing (a phone in a train). What the chat pages read comes from the
    device's own store, so it must be as quick as before."""
    a, b = ctx.pair()
    room = ctx.values["room"]
    reads = {
        "the list": "/v1/communities",
        "contacts": "/v1/contacts",
        "messages": f"/v1/chat/{room}/messages",
        "invitations": "/v1/self/invites",
    }

    def slowest(seconds: float) -> Dict[str, int]:
        worst = {k: 0 for k in [*reads, "a look"]}
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            for name, path in reads.items():
                t0 = time.monotonic()
                a.api("GET", path, timeout=120)
                worst[name] = max(worst[name], round((time.monotonic() - t0) * 1000))
            t0 = time.monotonic()
            a.api("POST", "/v1/chat", {"key_id": b.person, "create": False, "dry_run": True}, timeout=120)
            worst["a look"] = max(worst["a look"], round((time.monotonic() - t0) * 1000))
            time.sleep(0.5)
        return worst

    before = slowest(10)
    relays = [n for n in ctx.mesh.nodes.values() if n.canonical]
    for n in relays:
        os.killpg(n.proc.pid, signal.SIGSTOP)
    try:
        # A tap reads the mail: that is the pass the reads must not stand behind.
        threading.Thread(
            target=lambda: a.api("POST", "/v1/chat", {"key_id": b.person}, timeout=120), daemon=True
        ).start()
        during = slowest(MUTE_S)
    finally:
        for n in relays:
            os.killpg(n.proc.pid, signal.SIGCONT)
    ctx.step(
        "mute_relay",
        proves="the pages with the chats read from the store, whatever the network does",
        before_ms=before,
        during_ms=during,
    )
    late = {k: v for k, v in during.items() if v > 1000}
    if late:
        ctx.step.fail(
            "mute_relay_NOT",
            "a page with chats waited for the network",
            [a],
            r"slow mail pass|request slow|lock_wait",
            late_ms=late,
        )


BURSTS = int(os.environ.get("ONECHAT_BURSTS", "20"))


def stage_burst(ctx: Ctx) -> None:
    """All four devices write in the same moment, again and again. Every message must reach every device, and soon: one that
    a single device never shows is what people notice."""
    a, b = ctx.pair()
    seats = [(ctx.mesh.nodes[n], other) for n, other in (("alice", b), ("bob", a), ("alice2", b), ("bob2", a))]
    room = ctx.values["room"]
    said: List[str] = []
    gate = threading.Barrier(len(seats))

    def write(node: Node, n: int) -> None:
        text = f"{node.name} in burst {n}"
        gate.wait()
        if node.say(room, text, seating_wait=40)[0] in (200, 201, 202):
            said.append(text)

    for n in range(BURSTS):
        ts = [threading.Thread(target=write, args=(node, n)) for node, _ in seats]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        time.sleep(1)
    left: Dict[str, List[str]] = {}

    def all_there() -> bool:
        for node, _ in seats:
            got = {m.get("body") for m in node.messages(room)}
            left[node.name] = [t for t in said if t not in got]
        return not any(left.values())

    t0 = time.monotonic()
    try:
        wait_for("everybody to have every message", all_there, 60, every=2)
        ctx.step(
            "burst",
            proves="what all write at the same moment reaches all within a minute",
            n=len(said),
            secs=round(time.monotonic() - t0),
        )
    except MeshError:
        missing = {k: v for k, v in left.items() if v}
        _keep_counters(ctx)
        try:
            wait_for("the missing ones to come at all", all_there, LATE_S, every=5)
            ctx.step(
                "burst",
                proves="and what is late comes by itself",
                n=len(said),
                secs=round(time.monotonic() - t0),
                late=missing,
            )
        except MeshError:
            ctx.step.fail(
                "burst_NOT",
                "a message is missing on a device",
                [n for n, _ in seats],
                r"not opened|want|have|mesh_",
                missing=missing,
                came=f"not in {time.monotonic() - t0:.0f} s",
                n=len(said),
            )


RESTARTS = int(os.environ.get("ONECHAT_RESTARTS", "16"))
#: Stopped and killed in turn, or only the one.
HOW = {"both": ("stopped", "killed")}.get(os.environ.get("ONECHAT_HOW", "both"), (os.environ.get("ONECHAT_HOW"),))
#: The node's own count of what became of its links. The reason a dialler closes one stands nowhere else.
LINK_COUNTERS = ("mesh_dial_", "mesh_node_dial_", "link_closed_")
#: Longer than this, and somebody who has just opened the app looks at a chat without the message they were called for.
SOON_S = 5.0


def _link_counters(n: Node) -> Dict[str, float]:
    found: Dict[str, float] = {}

    def walk(part: Any) -> None:
        for key, value in part.items() if isinstance(part, dict) else ():
            if isinstance(value, dict):
                walk(value)
            elif isinstance(value, (int, float)) and value and key.startswith(LINK_COUNTERS):
                found[key] = value

    status, body = n.api("GET", "/v1/federation/metrics", timeout=60)
    walk(body if status == 200 else {})
    return found


def stage_restart(ctx: Ctx) -> None:
    """A device starts again and is written to in that moment, and answers. Every message has to be there within seconds.

    Half of the times it was stopped, half of the times killed, as a phone does it with an app it needs the memory of.
    """
    folder, starts = os.environ.get("ONECHAT_KEEP"), []
    a, b = ctx.pair()
    room = ctx.values["room"]
    took: Dict[str, List[float]] = {"to the one just started": [], "from the one just started": []}
    late: List[str] = []

    def told(src: Node, dst: Node, text: str, which: str, note: str) -> None:
        t0 = time.monotonic()
        st, _ = src.say(room, text)
        if st not in (200, 201, 202):
            raise MeshError(f"say {st}")
        wait_for(
            f"{dst.name} to read it", lambda: any(m.get("body") == text for m in dst.messages(room)), 90, every=0.1
        )
        secs = round(time.monotonic() - t0, 1)
        took[which].append(secs)
        if secs > SOON_S:
            late.append(
                f"{note}, {which}: {secs} s, sent {time.strftime('%H:%M:%S', time.gmtime(time.time() - secs))}Z"
            )

    for n in range(RESTARTS):
        who, other = (b, a) if n % 4 < 2 else (a, b)
        how = HOW[n % len(HOW)]
        who.stop() if how == "stopped" else who.kill()
        who.start()
        note = f"{n + 1}: {who.name} {how}"
        told(other, who, f"to {who.name}, start {n}", "to the one just started", note)
        told(who, other, f"from {who.name}, start {n}", "from the one just started", note)
        if folder:  # both nodes' counts after each start: the one just started counts from nothing
            starts.append(
                {
                    "start": note,
                    "secs": [t[-1] for t in took.values()],
                    a.name: _link_counters(a),
                    b.name: _link_counters(b),
                }
            )
            with open(os.path.join(folder, "counters.starts.json"), "w", encoding="utf-8") as out:
                json.dump(starts, out, indent=1)
    if late:
        ctx.step.fail(
            "restart_NOT",
            f"a message took longer than {SOON_S:.0f} s after a start",
            [a, b],
            r"direct link|link_closed|dial|LOST|ESTABLISHED",
            late=late,
            secs=took,
        )
    else:
        ctx.step("restart", proves="a message sent right after a start is there within seconds, both ways", secs=took)


STAGES = {
    "restart": stage_restart,
    "named": stage_named,
    "mute_relay": stage_mute_relay,
    "burst": stage_burst,
    "both_open": stage_both_open,
    "words": stage_words,
    "second_devices": stage_second_devices,
    "joined_before": stage_joined_before,
    "codes_first_devices": stage_codes_first_devices,
    "write_everywhere": stage_write_everywhere,
    "roll_homes": stage_roll,
    "one_everywhere": stage_one_everywhere,
}
SCENARIOS = {
    "one_chat_second_device": (
        "two-people-two-devices",
        [
            "boot",
            "claim",
            "codes",
            "named",
            "both_open",
            "words",
            "second_devices",
            "write_everywhere",
            "roll_homes",
            "one_everywhere",
            "call",
        ],
    ),
}
PLANS = {
    "one_chat_second_device": "two people open the chat at once; each adds a device and taps the other at once: one chat, everywhere"
}
# On 0.7.7 one pair in about a hundred never came together after this, and no update brought them together either.
SCENARIOS["one_chat_same_moment"] = ("two-people", ["boot", "claim", "codes", "named", "both_open", "words"])
PLANS["one_chat_same_moment"] = "two people open the chat in the same moment, and nothing else: short, to be told many times"
SCENARIOS["one_chat_first_tap"] = (
    "two-people-two-devices",
    ["boot", "claim", "codes", "named", "both_open", "words", "second_devices"],
)
PLANS["one_chat_first_tap"] = "the same up to the taps, with ONECHAT_FIRST_TAP seconds before the first"
SCENARIOS["one_chat_slow_device"] = (
    "two-people-two-devices-hidden",
    [
        "boot",
        "claim",
        "codes_both_ways",
        "named",
        "both_open",
        "words",
        "second_devices",
        "write_everywhere",
        "roll_homes",
        "one_everywhere",
        "call",
    ],
)
PLANS["one_chat_slow_device"] = "the same over a relay, the second devices on a slow line (ONECHAT_SLOW_KBIT)"
# As it was in the field on 0.7.7: the second device had joined long ago, was off, and learnt of the contact when it came back.
SCENARIOS["one_chat_was_off"] = (
    "two-people-two-devices-hidden",
    [
        "boot",
        "claim",
        "named",
        "joined_before",
        "codes_first_devices",
        "both_open",
        "words",
        "second_devices",
        "write_everywhere",
        "roll_homes",
        "one_everywhere",
        "call",
    ],
)
PLANS["one_chat_was_off"] = (
    "each has a second device from before they met, switched off; it comes back and the other is tapped there at once"
)
SCENARIOS["one_chat_mute_relay"] = (
    "two-people-two-devices-hidden",
    ["boot", "claim", "codes_both_ways", "named", "both_open", "words", "mute_relay"],
)
PLANS["one_chat_mute_relay"] = (
    "the relay keeps its connections and answers nothing for ONECHAT_MUTE_S: the lists stay quick"
)
SCENARIOS["one_chat_restart"] = (
    "two-people-hidden",
    ["boot", "claim", "codes_both_ways", "named", "both_open", "words", "restart"],
)
PLANS["one_chat_restart"] = "one of two is started again, ONECHAT_RESTARTS times, and written to at once"
SCENARIOS["one_chat_burst"] = (
    "two-people-two-devices",
    ["boot", "claim", "codes", "named", "both_open", "words", "second_devices", "burst"],
)
PLANS["one_chat_burst"] = (
    "four devices in one chat write in the same moment, ONECHAT_BURSTS times: every message reaches every device"
)
