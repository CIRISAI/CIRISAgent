"""Cut recordings of the Python agent into the files the brain's tests read.

    python cut.py RECORDING... [--into DIR] [--full]

RECORDING is a folder `record.py` has made; its name ends in the name of the run. Written are `<run>/start.json` and, for each message,
`<run>/<nn>_<name>.json`, in the form of `testing::Start` and `testing::Message` (rust/brain/src/testing.rs), below rust/brain/tests/recorded unless
`--into` says otherwise. A text of more than 1,000 characters is kept as its length and SHA-256; `--full` keeps it whole, for looking at a difference
(run the tests with CIRIS_RECORDED=DIR then).

Beside them stands what the Python wrote itself: `<run>/rows.json`, by message, its task, thoughts, chat and audit entries as the store has them (an
entry without its seal; a message that takes more than 24,000 characters is left out, and said so), and `<run>/face.json`, its answers over HTTP.

What cannot be placed ends it: a value this tool takes to be always the same and is not, text in a prompt that belongs to no part, a reply without a
question.
"""

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterator, Optional, cast

HERE = Path(__file__).resolve().parent.parent / "brain" / "tests" / "recorded"
Obj = dict[str, Any]
LONG = 1000
#: A message with more than this in the store shows nothing another one does not.
MUCH = 24_000
#: What `<run>/face.json` has besides the answers to the messages.
FACE = (
    "/v1/agent/status",
    "/v1/agent/history?limit=50",
    "/v1/agent/channels",
    "/v1/agent/identity",
    "/v1/system/health",
)
#: The seal of an audit entry and its place in the chain: of no use without the key.
SEAL = {
    "sequence_number",
    "prev_hash",
    "entry_hash",
    "signature",
    "signing_key_id",
    "persist_row_hash",
    "signature_verified",
    "actor_id",
}
#: Kept whole at any length: a test has to make parts of these, or they are known to differ, and nobody can change a hash afterwards.
WHOLE = {
    "sys:task",
    "action_record",
    "sys:system_snapshot",
    "system_snapshot",
    "slot:system_snapshot_context_str",
    "conscience_feedback",
}
IDENTITY = (
    "agent_id identity_hash description role_description domain_specific_knowledge areas_of_expertise startup_instructions pdma_overrides "
    "action_selection_pdma_overrides permitted_actions restricted_capabilities trust_level authorization_scope auto_load_adapters parent_agent_id "
    "creator_agent_id lineage_trace identity_created_at identity_modified_at modification_count approval_required approved_by approval_timestamp"
).split()


def check(holds: bool, what: str) -> None:
    if not holds:
        raise SystemExit(f"cannot cut this: {what}")


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def inner(text: Any) -> Any:
    """What a column holds: JSON, sometimes in a JSON string."""
    while isinstance(text, str):
        text = json.loads(text)
    return text


def pick(row: Obj, names: list[Any]) -> Obj:
    return {name: row[name] for name in names}


class Cut:
    def __init__(self, recording: Path, full: bool) -> None:
        self.recording, self.full = recording, full
        self.plan = read(recording / "plan.json")
        self.names = [m["name"] for m in self.plan["messages"]]
        self.person: Optional[Obj] = None

    def seen(self, text: str, id_: str) -> Obj:
        if self.full or len(text) <= LONG or id_ in WHOLE:
            return {"text": text}
        return {"print": {"chars": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}}

    # ------------------------------------------------------------------------------------------------ the start

    def start(self) -> Obj:
        nodes = read(self.recording / "start" / "rows.json")["cirisgraph_nodes"]
        identity = next(inner(n["attributes"]) for n in nodes if n["node_id"] == "agent/identity")
        events = [e for name in self.names for e in read(self.recording / name / "events.json")]
        attested = {
            json.dumps(e["system_snapshot"]["verify_attestation"])
            for e in events
            if e["event_type"] == "snapshot_and_context"
        }
        check(len(attested) == 1, f"{len(attested)} attestations in one run")
        a = json.loads(attested.pop())
        lists = {
            text
            for e in events
            if e["event_type"] == "llm_call"
            for id_, _, text in self.parts(e)
            if id_ == "instr:granted_tools"
        }
        check(len(lists) == 1, f"{len(lists)} lists of tools in one run")
        tools = re.search(r"[a-z_]+(, [a-z_]+)*$", lists.pop())
        check(tools is not None, "no list of tools")
        setup = self.plan.get("setup", {})
        return {
            "identity": pick(identity, IDENTITY),
            "attestation": {
                "level": a["attestation_level"],
                "binary": a["binary_ok"],
                "environment": a["env_ok"],
                "registry": a["registry_ok"],
                "files": a["file_integrity_ok"],
                "audit": a["audit_ok"],
                "disclosure": a["disclosure_text"],
                "severity": a["disclosure_severity"],
                "at": moment(a["attested_at"]),
            },
            "language": self.plan.get("env", {}).get("CIRIS_PREFERRED_LANGUAGE", "en"),
            "zone": setup.get("timezone"),
            "country": setup.get("location_country"),
            "tools": tools.group().split(", ") if tools else [],
        }

    # ------------------------------------------------------------------------------------------------ a message

    def message(self, name: str) -> Obj:
        folder = self.recording / name
        answer, rows, events = read(folder / "answer.json"), read(folder / "rows.json"), read(folder / "events.json")
        check(answer["status"] == 200, f"{name}: HTTP {answer['status']}")
        data = answer["body"]["data"]
        tasks = [t for t in rows["cirislens_tasks"] if t["task_id"] == data["task_id"]]
        check(len(tasks) == 1 == len(rows["cirislens_tasks"]), f"{name}: {len(rows['cirislens_tasks'])} tasks")
        task = self.task(tasks[0])
        thoughts = sorted(rows["cirislens_thoughts"], key=lambda t: t["created_at"])
        check({t["source_task_id"] for t in thoughts} == {task["task_id"]}, f"{name}: thoughts of another task")
        chat = [said for c in rows["cirislens_service_correlations"] if (said := self.said(c)) is not None]
        questions = list(self.questions(name, events, read(folder / "asks.json")))
        return {
            "sent": answer["sent"]["message"],
            "person": next(c["by"]["person"]["person"] for c in chat if c["by"] != "agent"),
            "outcome": data["outcome"],
            "response": data["response"],
            "task": task,
            "thoughts": [self.thought(row, thoughts[:n], task, events, questions) for n, row in enumerate(thoughts)],
            "chat": sorted(chat, key=lambda c: c["at"]),
            "audit": [self.act(a) for a in sorted(rows["cirislens_audit_log"], key=lambda a: a["sequence_number"])],
        }

    def task(self, row: Obj) -> Obj:
        check(not row["updated_info_available"] and row["updated_info_content"] is None, "a task with new words")
        check(row["images_json"] is None and row["signed_by"] is None, "a task with pictures or a signature")
        context = inner(row["context_json"])
        deferral = context.get("deferral")
        if deferral is not None:
            check(
                deferral["requires_wa_approval"] is True and deferral["request_row"]["room_id"] is None,
                "another kind of deferral",
            )
            request = pick(deferral["request_row"], ["status", "attestation_id", "reason_id"])
            deferral = pick(
                deferral, ["deferral_id", "thought_id", "reason", "context", "defer_until", "created_at"]
            ) | {"request_row": request}
            deferral["context"] = list(deferral["context"].items())
        names = [
            "task_id",
            "channel_id",
            "description",
            "status",
            "priority",
            "created_at",
            "updated_at",
            "parent_task_id",
        ]
        return pick(row, names) | {
            "context": pick(context, ["user_id", "correlation_id", "origin", "preferred_language", "verified_sender"])
            | {"deferral": deferral, "vetoes": context.get("__agent_veto_record__") or []},
            "new_words": None,
        }

    def thought(self, row: Obj, before: list[Any], task: Obj, events: list[Any], questions: list[Any]) -> Obj:
        context, ids = inner(row["context_json"]), {t["thought_id"] for t in before}
        check(
            context["round_number"] == row["round_number"] and context["depth"] in (0, row["thought_depth"]),
            "a thought in two rounds",
        )
        names = [
            "thought_id",
            "source_task_id",
            "channel_id",
            "thought_type",
            "created_at",
            "round_number",
            "thought_depth",
            "content",
        ]
        asks = [ask for thought_id, ask in questions if thought_id == row["thought_id"]]
        return {
            # As it was before this thought: at work, and stopped only for what came before.
            "task": task
            | {"status": "active", "updated_at": task["created_at"]}
            | {
                "context": task["context"]
                | {"deferral": None, "vetoes": [v for v in task["context"]["vetoes"] if v["thought_id"] in ids]}
            },
            "thought": pick(row, names)
            | {"correlation_id": context["correlation_id"], "status": "processing", "updated_at": row["created_at"]}
            | {"ponder_notes": inner(row["ponder_notes_json"]) or [], "parent_thought_id": row["parent_thought_id"]}
            | {
                "preferred_language": context["preferred_language"],
                "verified_sender": context["verified_sender"],
                "end": None,
            },
            **self.snapshot(row["thought_id"], events),
            "asks": asks,
            "status": row["status"],
            "ended": row["updated_at"],
            "end": end(inner(row["final_action_json"])),
        }

    def snapshot(self, thought_id: str, events: list[Any]) -> Obj:
        """The moment, the counts and the person: from the text a model was shown, since a thought that fails early leaves no event of its snapshot."""
        mine = [e for e in events if e.get("thought_id") == thought_id]
        shown = {
            text
            for e in mine
            if e["event_type"] == "llm_call"
            for id_, _, text in self.parts(e)
            if id_ == "sys:system_snapshot"
        }
        check(len(shown) == 1, f"{thought_id}: {len(shown)} snapshots")
        text = shown.pop()
        at = re.search(r"^  UTC: (\S+)$", text, re.M)
        numbers = [int(n) for n in re.findall(r"^[^:\n]+: (\d+)$", text, re.M)[:4]]
        check(at is not None and len(numbers) == 4, f"{thought_id}: a snapshot of another form")
        counts = dict(zip(("pending_tasks", "pending_thoughts", "total_tasks", "total_thoughts"), numbers))
        for e in mine:
            if e["event_type"] == "snapshot_and_context":
                told, sender = e["system_snapshot"], e["system_snapshot"]["current_task_details"]
                check(
                    sender is not None and told["system_counts"] == counts,
                    f"{thought_id}: counts {told['system_counts']}, shown {counts}",
                )
                self.person = next((profile(p) for p in told["user_profiles"] if not p["user_id"].isdigit()), None)
        check(self.person is not None, f"{thought_id}: nobody is known")
        return {"at": at.group(1) if at else "", "counts": counts, "person": self.person}

    # ------------------------------------------------------------------------------------------------ as the Python wrote it

    def rows(self) -> Obj:
        kept: Obj = {}
        for name in self.names:
            rows = read(self.recording / name / "rows.json")
            chat = [c for c in rows["cirislens_service_correlations"] if self.said(c) is not None]
            mine = {
                "tasks": rows["cirislens_tasks"],
                "thoughts": sorted(rows["cirislens_thoughts"], key=lambda t: t["created_at"]),
                "chat": sorted(chat, key=lambda c: c["timestamp"]),
                "audit": [
                    {k: v for k, v in a.items() if k not in SEAL}
                    for a in sorted(rows["cirislens_audit_log"], key=lambda a: a["sequence_number"])
                ],
            }
            size = len(json.dumps(mine, ensure_ascii=False))
            if size > MUCH and not self.full:
                print(f"  the rows of {name} are left out: {size:,} characters")
            else:
                kept[name] = mine
        return kept

    def face(self) -> Obj:
        said = read(self.recording / "face.json")
        answers = {name: read(self.recording / name / "answer.json") for name in self.names}
        return {"interact": {n: pick(a, ["sent", "status", "body"]) for n, a in answers.items()}} | pick(
            said, list(FACE)
        )

    # ------------------------------------------------------------------------------------------------ the questions

    def parts(self, call: Obj) -> Iterator[tuple[str, int, str]]:
        """The parts of a question as it was composed: name, message, text. What the service adds on the way is not among them."""
        said = json.loads(call["prompt"])
        for s in call["context_manifest"]["segments"]:
            if not s["segment_id"].startswith("provider"):
                yield s["segment_id"], s["message_index"], said[s["message_index"]]["content"][
                    s["span_start"] : s["span_end"]
                ]

    def question(self, call: Obj) -> list[Any]:
        said = json.loads(call["prompt"])
        spans: list[Any] = [[] for _ in said]
        for s in call["context_manifest"]["segments"]:
            if not s["segment_id"].startswith("provider"):
                spans[s["message_index"]].append((s["span_start"], s["span_end"], s["segment_id"]))
        question = []
        for message, parts in zip(said, spans):
            text, at, segments = message["content"], 0, []
            for begin, stop, id_ in sorted(parts):
                check(begin >= at, f"{id_} lies in the part before it")
                segments.append({"id": id_, "glue": text[at:begin], "text": self.seen(text[begin:stop], id_)})
                at = stop
            check(at == len(text), f"{call['response_model']}: {text[at:][:80]!r} belongs to no part")
            question.append({"role": message["role"], "segments": segments})
        return question

    def questions(self, name: str, events: list[Any], wire: list[Any]) -> Iterator[tuple[str, Obj]]:
        """Each question with its answers, in the order they were asked. For one form nothing is asked at the same time, so what came to the model
        for a form, in order, is what was asked for it, in order."""
        waiting: Obj = {}
        for w in wire:
            waiting.setdefault(form_of(w), []).append(w)
        found: list[Any] = []
        last: Obj = {}
        for call in (e for e in events if e["event_type"] == "llm_call"):
            form, queue = call["response_model"], waiting.get(call["response_model"], [])
            check(bool(queue), f"{name}: {form} without a request")
            first, replies = queue[0]["n"], [queue.pop(0)]
            check(len(replies[0]["request"]["messages"]) == 2, f"{name}: {form} begins with a correction")
            while queue and len(queue[0]["request"]["messages"]) > 2:
                replies.append(queue.pop(0))
            own = json.loads(call["prompt"])[-1]["content"]
            check(
                own.strip() in replies[0]["request"]["messages"][-1]["content"],
                f"{name}: {form} was asked something else",
            )
            seen = [reply(r, after) for r, after in zip(replies, replies[1:] + [None])]
            before = last.get(form)
            if before and before["again"] and before["key"] == (call["thought_id"], call["prompt"]):
                before["ask"]["replies"] += seen
            else:
                ask = {"form": form, "said": self.question(call), "replies": seen}
                found.append((first, call["thought_id"], ask))
                before = last[form] = {"key": (call["thought_id"], call["prompt"]), "ask": ask}
            before["again"] = call["status"] != "ok"
        left = [f"{w['n']} {form}" for form, queue in waiting.items() for w in queue]
        check(not left, f"{name}: requests no call has made: {left}")
        for _, thought_id, ask in sorted(found, key=lambda f: f[0]):
            yield thought_id, ask

    # ------------------------------------------------------------------------------------------------ the chat and the audit entries

    def said(self, c: Obj) -> Optional[Obj]:
        if c["service_type"] != "api" or c["action_type"] not in ("observe", "speak"):
            return None
        request = inner(c["request_data"])
        p, by = request["parameters"], cast(Any, "agent")
        if c["action_type"] == "observe":
            person = {"user_id": p["author_id"], "name": p["author_name"], "role": p["author_role"]}
            by = {"person": {"person": person, "message_id": p["message_id"]}}
        channel = p.get("channel_id", request["channel_id"])
        return {"id": c["correlation_id"], "channel_id": channel, "at": c["timestamp"], "by": by, "text": p["content"]}

    def act(self, row: Obj) -> Obj:
        p = inner(row["payload"])
        d = p["details"]
        check(
            row["action_type"] == f"handler_action_{d['action_type']}" and p["event_type"] == d["action_type"],
            "an entry for something else",
        )
        act = {
            "verb": d["action_type"],
            "task_id": d["task_id"],
            "thought_id": d["thought_id"],
            "outcome": p["outcome"],
        }
        return {"act": act | {"parameters": list(json.loads(d["parameters"]).items())}}


def laid_out(value: Any, depth: int = 0) -> str:
    """JSON with what is short on one line."""
    flat = json.dumps(value, ensure_ascii=False)
    if not value or not isinstance(value, (dict, list)) or depth + len(flat) <= 150:
        return flat
    pad = " " * (depth + 1)
    if isinstance(value, dict):
        inside, (left, right) = [f"{pad}{json.dumps(k)}: {laid_out(v, depth + 1)}" for k, v in value.items()], "{}"
    else:
        inside, (left, right) = [pad + laid_out(v, depth + 1) for v in value], "[]"
    return left + "\n" + ",\n".join(inside) + "\n" + pad[1:] + right


def moment(text: str) -> str:
    """`2027-01-02 09:18:13.497636+00:00` is the text of a Python datetime."""
    return text.replace(" ", "T", 1)


def profile(p: Obj) -> Obj:
    names = ["user_id", "display_name", "user_preferred_name", "preferred_language", "timezone", "communication_style"]
    channels = inner(p["memorized_attributes"]["channels"])
    return pick(p, names) | {"notes": p["notes"] or None, "channels": channels, "first_seen": moment(p["created_at"])}


def form_of(asked: Obj) -> str:
    """The title of the JSON Schema that stands in the question."""
    titles = re.findall(r'"title": "(\w+Result)"', "".join(m["content"] for m in asked["request"]["messages"]))
    check(bool(titles), f"request {asked['n']} asks for no form")
    return str(titles[-1])


def reply(asked: Obj, after: Optional[Obj]) -> Obj:
    text = asked["reply"]["choices"][0]["message"]["content"] if asked["status"] == 200 else None
    return {
        "status": asked["status"],
        "text": text,
        "correct": after["request"]["messages"][-1]["content"] if after else None,
    }


#: What the Python keeps with an act and this brain has no member for, as it always is. Anything else ends the cut.
ALWAYS: dict[str, Obj] = {
    "speak": {"channel_id": None, "channel_context": None},
    "ponder": {"channel_id": None},
    "reject": {"channel_id": None, "filter_pattern": None, "filter_type": "regex", "filter_priority": "high"},
    "task_complete": {"channel_id": None, "context": None, "persist_images": False, "positive_moment": None},
}
#: The members of a deferral say again what its context says.
AGAIN = {"reason_code": "deferral_reason_code", "needs_category": "primary_need_category", "domain_hint": "domain_hint"}


def end(final: Optional[Obj]) -> Optional[Obj]:
    if final is None:
        return None
    if "error" in final:
        check(list(final) == ["error"], f"an end of two kinds: {list(final)}")
        return {"broke": final}
    verb, params = final["action_type"], dict(final["action_params"])
    if verb == "defer":
        context = params.pop("context")
        check(all(params.pop(a) == context.get(b) for a, b in AGAIN.items()), "a deferral that says two things")
        check(params.pop("rights_basis") == context.get("rights_basis", []), "a deferral with two grounds")
        check(
            params.pop("secondary_needs_categories") == context.get("secondary_need_categories", []),
            "a deferral with two needs",
        )
        reason = params.pop("reason")
        check(not any(params.values()), f"a deferral with more: {params}")
        params = {"reason": reason, "context": list(context.items())}
    else:
        for name, always in ALWAYS[verb].items():
            check(params.pop(name) == always, f"{verb}: {name} is not {always}")
    return {
        "did": {
            "action": {"verb": verb, "with": params},
            "reasoning": final["reasoning"],
            "outcome": final.get("outcome"),
        }
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("recordings", nargs="+", type=Path)
    parser.add_argument("--into", type=Path, default=HERE)
    parser.add_argument("--full", action="store_true")
    given = parser.parse_args()
    check(not given.full or given.into != HERE, "--full needs --into: whole prompts do not belong in the repository")
    for recording in given.recordings:
        cut, run = Cut(recording, given.full), recording.name.rsplit("_", 1)[-1]
        files = {"start": cut.start()} | {f"{n:02d}_{name}": cut.message(name) for n, name in enumerate(cut.names, 1)}
        files |= {"rows": cut.rows(), "face": cut.face()}
        (given.into / run).mkdir(parents=True, exist_ok=True)
        for old in (given.into / run).glob("*.json"):
            old.unlink()
        for name, what in files.items():
            (given.into / run / f"{name}.json").write_text(laid_out(what) + "\n", encoding="utf-8")
        print(f"{run}: {len(files)} files")


if __name__ == "__main__":
    main()
