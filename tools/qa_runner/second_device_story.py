"""A person's second device opens a chat before it has it. Real desktop apps on real nodes, on one machine.

A single chat with a person is the one chat, on all their devices. On 3.1.1 it was not: a second device that had been off
for a while learnt of a contact from the first one, the contact was tapped before the chat's rows were there, and the node
took an old invitation for the chat, or founded a new one, hid the real chat, and showed no name.

The story, with invented people: Ada has two devices, and Cleo adds her while the second is off. The second is switched
on, and at the moment it learns of Cleo, Ada's first device stops answering, as a laptop does when its lid is closed. She
taps Cleo and waits. Then the first device answers again. What must be true is what she would say: I tapped Cleo, I got
our chat, with what we wrote, under Cleo's name, there is one of them, and Cleo was not asked anything.

Since server 0.7.9 the second device has the chat itself at once, from the relay; what was written in it can be read when
its key has come from Cleo's device, within a minute, and Cleo's name comes with it.

With STORY=long the first device stays silent for longer than her device waits for it, and she says yes when the app asks
whether to start a chat. There is one already, so in the end there is still one, with everything in it.

It runs on CIRISClient's rig for real nodes (testing/realnode, on PYTHONPATH), started by its case.sh, which closes
everything at the end:

    testing/realnode/case.sh <this file> <leg> <server label> <node port> <test port>

Exit 0 when every check passed, 4 when the chat arrived together with the contact, so that there was nothing to wait for
and the story has to be told again. With TOLD_ENOUGH set it goes on then and checks the rest: what she gets at once has to
be right too. REALNODE_ROOT/evidence/<leg>/ has the timeline, the pictures and report.json.
"""

import json
import os
import re
import signal
import sys
import time
from typing import Any, Dict, List, Optional

from legs import Dev, accept_all, code_of, members, reopen, settle, until  # type: ignore[import-not-found]
from testing.driver import DriverError  # type: ignore[import-not-found]

NAME, BEFORE = "Cleo Test", [f"written while the second device was off, {n}" for n in (1, 2, 3)]
LONG = os.environ.get("STORY") == "long"
#: How long the first device does not answer, and how long everything may take once it does.
SILENT_S = 200 if LONG else 40
#: A device that was away for minutes is asked again within one; its rows and their texts follow in seconds.
CAUGHT_UP_S = 90 if LONG else 60
#: The name over an open chat follows the node's: the app asks again every 10 s, after two minutes every 30.
NAMED_S = 35
#: The sheet that asks whether to start a chat: only a press on this invites anybody.
START = "btn_community_chats_start_confirm"
#: What the app says under the contact meanwhile.
WAITS = "still getting your chats"


def main() -> int:
    leg, ver, base, tp = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    relay_at = [f"127.0.0.1:{base}"]
    checks: List[Dict[str, str]] = []

    relay = Dev(leg, "s", base, ver=ver)
    relay.node_up()
    relay.claim_cli()
    first = Dev(leg, "a", base + 4, tp, ver=ver, dial=relay_at)
    second = Dev(leg, "d", base + 8, tp + 1, ver=ver, dial=relay_at)
    cleo = Dev(leg, "c", base + 12, ver=ver, dial=relay_at)

    def check(name: str, passed: bool, why: str) -> None:
        checks.append({"name": name, "status": "pass" if passed else "fail", "why": why})
        second.say(f"{'PASS' if passed else 'FAIL'} {name}: {why}")

    # Ada's two devices, joined by the app's own screens. Then the second is switched off.
    settle(first)
    reopen(first)
    assert first.setup() == 0, "the first device's setup"
    first.login()
    settle(second)
    reopen(second)
    join(first, second)
    second.app_down()
    if second.listen_pid():
        second.node_down()

    # Cleo adds Ada, and they write to each other.
    cleo.node_up()
    cleo.claim_cli()
    cleo.api("PUT", "/v1/self/name", {"display_name": NAME})
    time.sleep(5)
    _, added = cleo.api("POST", "/v1/contacts", {"key_id": code_of(first)["code"]})
    cleo.api("POST", "/v1/chat", {"key_id": added.get("key_id")}, timeout=90)
    accept_all(first)
    room = until("the chat", lambda: next((r for n, r in members(first) if n == 2), None), 90)
    for text in BEFORE:
        cleo.api("POST", f"/v1/chat/{room}/messages", {"body": text})
    until(
        "the first device to have them",
        lambda: BEFORE[-1] in json.dumps(first.api("GET", f"/v1/chat/{room}/messages")[1]),
        60,
    )
    asked_before = invitations(cleo)

    # The second device is switched on. As soon as it has learnt of Cleo, the first one stops answering.
    settle(second)
    logs = Logs(second)
    second.app_up()
    until("the second device to learn of the contact", logs.contact_learnt, 180, 0.05)
    # The app first: it starts a node that does not answer it again.
    held = [pid for pid in (first._pid("app"), first.listen_pid()) if pid]
    for pid in held:
        os.kill(pid, signal.SIGSTOP)
    second.say("the first device stops answering")
    try:
        until("the app's shell", lambda: second.has("destination_people"), 120)
        second.tap("destination_people")
        row = until("Cleo in the list", lambda: second.has(r"btn_contacts_chat_urn.*"), 90, 0.3)[0]
        second.still("1-people")
        second.tap(row.test_tag)
        second.say("tapped the contact")
        said = watch(second, SILENT_S, press=START if LONG else "")
        if any(BEFORE[0] in s for s in said):
            second.say("the chat was there already: nothing to wait for")
            if not os.environ.get("TOLD_ENOUGH"):
                return 4
        second.still("2-while-it-waits")
    finally:
        for pid in reversed(held):
            os.kill(pid, signal.SIGCONT)
        second.say("the first device answers again")

    # Everything it needs can arrive now. She looks at the chat she tapped, then at the list.
    texts = lambda: [e.text or "" for e in second.d.tree()]  # noqa: E731
    written = lambda: all(any(b in t for t in texts()) for b in BEFORE)  # noqa: E731
    back = time.monotonic()
    here = until(
        "the contact's name, or the chat",
        lambda: written() or any(NAME in t for t in texts()),
        CAUGHT_UP_S,
        1,
        soft=True,
    )
    took = time.monotonic() - back
    check(
        "the second device has the chat soon after", bool(here), f"{took:.0f} s after the first device answered again"
    )
    time.sleep(5)
    second.still("3-when-it-is-there")
    # A question whether to start a chat that exists by now, or a word that it is still on its way, are both wrong by then.
    asks, waits = bool(second.has(START)), any(WAITS in t for t in texts())
    check(
        "the app no longer waits or asks when the chat is there",
        not asks and not waits,
        f"asks to start one: {asks}, says it is still getting them: {waits}",
    )
    if not written():
        second.tap(START if asks else row.test_tag)
        until("what was written", written, 60, 1, soft=True)
    second.still("3-the-chat")
    check("the contact opens the chat with what was written", written(), f"meanwhile the screen said {said}")
    titled = until("the name over the chat", lambda: any(NAME in t for t in texts()), NAMED_S, 1, soft=True)
    check("the chat has Cleo's name", bool(titled), f"titles on screen: {[t for t in texts() if 0 < len(t) < 40][:8]}")
    second.tap("destination_chats")
    time.sleep(12)
    rows = second.has(r"btn_community_chats_open_(pair|room)\..*")
    second.still("4-the-list")
    check("there is one chat in the list", len(rows) == 1, f"{len(rows)} rows: {[(r.text or '')[:30] for r in rows]}")
    second.tap("destination_people")
    named = until("the name in the list of people", lambda: any(NAME in t for t in texts()), 60, 1, soft=True)
    second.still("5-people")
    check("the list of people has Cleo's name", bool(named), "")
    asked = [i for i in invitations(cleo) if i not in asked_before]
    rooms = [r for _, r in members(cleo)]
    if LONG:  # she said yes to an invitation
        check("Cleo has one chat", len(rooms) == 1, f"{len(asked)} new invitations, {len(rooms)} chats")
        kept = json.dumps([cleo.api("GET", f"/v1/chat/{r}/messages")[1] for r in rooms])
        check("Cleo's chat has what was written", all(b in kept for b in BEFORE), "")
    else:
        check(
            "Cleo was asked nothing, and has one chat",
            not asked and len(rooms) == 1,
            f"{len(asked)} new invitations, {len(rooms)} chats",
        )
        # Not seen by anybody once both have 0.7.8. A contact on an older version gets a second chat from it.
        check(
            "no other room was made for it",
            rooms == [room],
            "the chat is the room it was" if rooms == [room] else "the chat is in a new room now",
        )

    # And what is written on the second device is in the one chat for both.
    text = "written on the second device"
    if rows:
        second.tap("destination_chats")
        time.sleep(2)
        second.tap(second.has(r"btn_community_chats_open_(pair|room)\..*")[0].test_tag)
        if until("the field", lambda: second.has("input_chat_body"), 40, 0.5, soft=True):
            second.d.input("input_chat_body", text)
            second.tap("btn_chat_send")
    for who, name in ((cleo, "Cleo"), (first, "Ada's first device")):
        # In the chat that their own list has, which is where they look.
        got = until(
            "it to arrive",
            lambda w=who: any(text in json.dumps(w.api("GET", f"/v1/chat/{r}/messages")[1]) for _, r in members(w)),
            60,
            1,
            soft=True,
        )
        check(f"{name} reads it in the one chat", bool(got), "")

    (second.ev / "report.json").write_text(json.dumps({"tests": checks}, indent=1))
    failed = [c["name"] for c in checks if c["status"] == "fail"]
    print(
        f"{len(checks) - len(failed)} of {len(checks)} passed" + (f"; failed: {failed}" if failed else ""), flush=True
    )
    return 1 if failed else 0


def join(owner: Dev, new: Dev) -> None:
    """Add a device by the app's own screens, as testing/realnode/second_device.py does."""
    owner.tap("destination_me")
    owner.tap("nav_me_devices")
    time.sleep(4)
    owner.tap("btn_approve_device_open")
    code = until(
        "the device code",
        lambda: next((e.text for e in owner.d.tree() if (e.text or "").startswith("CIRIS-V")), None),
        60,
        0.5,
    )
    new.tap("btn_setup_you_add_device")
    time.sleep(2)
    new.d.input("input_add_device_name", "Second desktop")
    new.d.input("input_add_device_contact", code, verify=False)
    new.tap("btn_add_device_send")
    asks = until(
        "the request", lambda: owner.has(r"btn_approve_device_(?!open|deny|close|copy|send|show)[^_].*"), 120, 0.4
    )
    time.sleep(1)
    owner.tap(asks[0].test_tag)
    until("the confirm", lambda: owner.has("btn_confirm_device_request_confirm"), 15, 0.4)
    owner.tap("btn_confirm_device_request_confirm")
    steps = (
        "step_setup_you__next.you",
        "step_setup_secure__next.secure",
        "step_setup_private__next.private",
        "step_setup_review__next.review",
    )
    for tag in steps:
        until(tag, lambda t=tag: new.has(re.escape(t)), 90, 0.4)
        time.sleep(1.5)
        new.tap(tag)
    until("the new device's shell", lambda: new.has("destination_chats|btn_direct_connect_not_now"), 120, 0.5)
    # The router question comes over the shell some seconds later. Never Allow: it asks the real router for a port.
    if until("the router question", lambda: new.has("btn_direct_connect_not_now"), 20, 0.5, soft=True):
        time.sleep(1.5)
        if not until("it to be answered", lambda: new.d.click("btn_direct_connect_not_now") or True, 20, 1, soft=True):
            new.say("the router question went by itself")
        time.sleep(2)
    new.still("0-joined")


def invitations(node: Dev) -> List[str]:
    _, body = node.api("GET", "/v1/self/invites")
    held = (body or {}).get("invites") or (body or {}).get("invitations") or []
    return sorted(str(i.get("community_id") or i.get("room") or i) for i in held)


#: What a node writes when it learns of a contact its person added on another device. It learns in one of two ways, and
#: whichever is first leaves the other nothing to do: it reads the contact's own row, or (since server 0.7.11) the other
#: device tells it where the contact's device is.
CONTACT_LEARNT = (
    b"recorded a contact added on another device of this person",
    b"devices: a contact's other device can be reached from here now",
)


class Logs:
    """The device's own node log, from here on."""

    def __init__(self, device: Dev) -> None:
        self.files = lambda: [
            p for d in (device.home / "logs", device.home, device.dir) if d.is_dir() for p in d.glob("*.log*")
        ]
        self.at = {p: p.stat().st_size for p in self.files()}

    def contact_learnt(self) -> bool:
        for path in self.files():
            with path.open("rb") as log:
                log.seek(self.at.get(path, 0) if path.stat().st_size >= self.at.get(path, 0) else 0)
                said = log.read()
                if any(line in said for line in CONTACT_LEARNT):
                    return True
        return False


def watch(device: Dev, seconds: int, press: str = "") -> List[str]:
    """The sentences the screen shows, each once, with the second it came. `press`: a button to press once, when it comes."""
    said: List[str] = []
    began = time.monotonic()
    last: Optional[Any] = None
    while time.monotonic() - began < seconds:
        try:
            now = [e.text for e in device.d.tree() if e.text and len(e.text) > 24]
        except DriverError:
            now = last or []
        for text in now:
            if not any(text in s for s in said):
                said.append(f"{time.monotonic() - began:.0f}s {text}")
        last = now
        if press and device.has(re.escape(press)):
            device.still("2-the-question")
            device.tap(press)
            said.append(f"{time.monotonic() - began:.0f}s [she says yes]")
            press = ""
        time.sleep(1)
    return said


if __name__ == "__main__":
    sys.exit(main())
