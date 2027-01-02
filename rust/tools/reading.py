#!/usr/bin/env python3
"""Says what the Python brain makes of a model's answers, for `brain/tests/asking.rs` to hold the Rust one to it.

Five parts, each made by rule from what the Python has, so that a new member, synonym, key or service is asked about
without a change here:
  forms    what is read out of an answer: each member left out, twice, and with every kind of value in its place;
           each word a member takes, in several spellings; whole answers with something around them, cut short, and
           without their first brace
  talks    what the client asks a second time, and what it takes in the end
  waits    when a service that says no is asked again, and when no more
  budgets  the times that follow from the address of a model
  keys     what is left of a text with keys in it
Needs the agent's own Python packages (requirements.txt).
"""

import asyncio
import contextlib
import importlib
import json
import logging
import os
import random
import re
import selectors
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Type, get_args
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
for name in [n for n in os.environ if n.startswith("CIRIS_")]:
    del os.environ[name]

import httpx  # noqa: E402
from pydantic import BaseModel, ValidationError  # noqa: E402

from ciris_engine.logic.buses import llm_bus  # noqa: E402
from ciris_engine.logic.config import env_utils, llm_budget  # noqa: E402
from ciris_engine.logic.dma.dma_executor import run_dma_with_retries  # noqa: E402
from ciris_engine.logic.dma.exceptions import DMAFailure  # noqa: E402
from ciris_engine.logic.registries.base import ServiceRegistry  # noqa: E402
from ciris_engine.logic.secrets.in_chat import _COMPILED, hide_keys  # noqa: E402
from ciris_engine.logic.services.lifecycle.time import TimeService  # noqa: E402
from ciris_engine.logic.services.runtime.llm_service import service as llm_service  # noqa: E402
from ciris_engine.schemas.config.llm_budget import LLMBudgetProfile  # noqa: E402
from ciris_engine.schemas.conscience import shards  # noqa: E402
from ciris_engine.schemas.dma.results import ASPDMALLMResult, EthicalDMAResult, IDMAResult  # noqa: E402
from ciris_engine.schemas.runtime.enums import HandlerActionType, ServiceType  # noqa: E402

#: What is asked here is the code, not what somebody has set on this machine.
env_utils._ENV_LOADED = True

Form = Type[BaseModel]
FORMS: Tuple[Form, ...] = (
    EthicalDMAResult,
    IDMAResult,
    ASPDMALLMResult,
    shards.VoiceResult,
    shards.GovernanceRecordResult,
    shards.GovernanceRuleResult,
    shards.FidelityResult,
)

#: What a model may write where something else belongs, as JSON.
VALUES = """null true false 0 1 -1 2 0.5 1.5 -0.5 -0.0 1e0 2.0 1e400 -1e400 NaN Infinity -Infinity 9223372036854775808
99999999999999999999 [] ["a"] ["a","b"] [""] [1] [null] [["a"]] [true] ["a",1] {} {"a":1} {"0":"a"}""".split()
#: The same, of texts: what is no text at all, what some take for true, and what some take for a number.
TEXTS = ["", "  ", "\u001f", "\u00a0", "\u200b", "x", " x ", "ሰላም 👋🏽", 'say "no"', "null", "None"]
TEXTS += "true TRUE True false False yes Yes YES no No on ON off Off t T f F y n N 1 0 1.0 0.0 2 -1 00 tru".split()
TEXTS += [" true", "false ", "true\u00a0"]
TEXTS += "0.5 .5 5. . +.5 -.5 1e-3 1E5 1e400 -1e400 1e 1_0 0_1.0_1 1__0 _1 1_ 0_.5 0._5 0.5_ 0x1 0,5 50% ½ 五".split()
TEXTS += "nan -nan inf Infinity".split()
TEXTS += [" 0.5 ", "\t0.5\n", "\u30000.5", "\u001f0.5", "\u200b0.5", "0.5\u0000", "0 .5", " 0_.5 ", "0_e0", "0e_0"]
TEXTS += ["٣", "०.८", "٠٫٨", "০.৮", "\u202f０.５", "0_.٣", "\u001f٣", "\u0085٣", "9" * 20, '"' + "9" * 20]
#: Every digit there is, and five that came with a newer Unicode than the Python's.
DIGITS = [c for c in map(chr, range(0x110000)) if c.isdecimal()]
DIGITS += map(chr, (0x10D40, 0x1CCF1, 0x116D2, 0x16133, 0x16D74))
#: Of the numbers a score may be, those near its ends, and some whose nearest float is not what it looks like.
NUMBERS = "0.1 0.30000000000000004 0.1e1 9.999999999999999e-1 0.99999999999999999 1.0000000000000001".split()
NUMBERS += "1.0000000000000002 5e-324 1e-400".split()


def words() -> List[str]:
    """Every word any member of any form takes, and a few nobody does."""
    of_lists = [*shards._VERDICT_SYNONYMS.values(), *shards._REMEDY_SYNONYMS.values()]
    literals = [get_args(field.annotation) for form in FORMS for field in form.model_fields.values()]
    known = {w for group in [*of_lists, *literals] for w in group if isinstance(w, str)}
    acts = {w for act in HandlerActionType for w in (act.value, act.name)}
    return sorted({*known, *acts, "refuse", "sing", "forbidden_done", "forbidden done", "given refused"})


def spellings(word: str) -> List[str]:
    marked = [f" {word.title()}\n", f'"{word}"', f"'{word}'.", f". {word}", f"{word}\u00a0", f"“{word}”"]
    return [word, word.upper(), word.replace("k", "\u212a"), *marked]


def good(form: Form, member: str) -> str:
    """A value this member takes, as JSON."""
    kind: Any = form.model_fields[member].annotation
    if kind is str:
        return json.dumps(f"ቃላት of {member} 👋🏽", ensure_ascii=False)
    plain: Dict[Any, str] = {bool: "false", float: "0.5", List[str]: "[]", HandlerActionType: '"speak"'}
    return plain.get(kind) or json.dumps(get_args(kind)[0])


#: What fits a member of this kind besides.
ALSO_GOOD: Dict[Any, List[str]] = {
    str: ['""', '" "'],
    bool: ["true"],
    float: ["1", '"0.25"'],
    List[str]: ['"a"', "null"],
}


def members(form: Form) -> Dict[str, str]:
    return {name: good(form, name) for name in form.model_fields}


def written(members: Dict[str, str]) -> str:
    return "{" + ",".join(f'"{name}":{value}' for name, value in members.items()) + "}"


def answers(form: Form) -> Iterator[str]:
    fields = form.model_fields
    whole = members(form)
    least = {name: value for name, value in whole.items() if fields[name].is_required()}
    yield from (written(whole), written(least), written(dict(reversed(whole.items()))), "{}")
    every = [*VALUES, *NUMBERS, *(json.dumps(text) for text in TEXTS), *(json.dumps(w) for w in words())]
    for name in fields:
        yield written({n: v for n, v in whole.items() if n != name})
        takes_words = fields[name].annotation not in (str, bool, float, List[str])
        spelled = [json.dumps(s) for w in words() for s in spellings(w)] if takes_words else []
        for value in [*every, *spelled]:
            answer = written({**least, name: value})
            yield from (answer, answer[1:])
        for first, second in (("1", whole[name]), (whole[name], "{}")):
            yield written({**least, name: first})[:-1] + f',"{name}":{second}}}'
    if form is EthicalDMAResult:
        yield from (written({**least, "plausibility_score": json.dumps(f"0.{digit}")}) for digit in DIGITS)
    yield from around(written(whole), written(least))
    yield from at_random(form, whole, every)


def around(whole: str, least: str) -> Iterator[str]:
    """Answers that are no JSON, or are JSON and no object, and what is left where the first characters are lost."""
    yield from ("", " ", "I think this is fine.", "[]", "null", "true", "3", '"x"', f"[{least}]", json.dumps(least))
    fenced, told = ("```json\n", "\n```"), ("Here it is: ", " That is all.")
    for before, after in (fenced, told, ("\n\t ", " \r\n"), ("\ufeff", ""), ("", "}")):
        yield from (before + whole + after, before + whole[1:] + after, before + whole[2:] + after)
    lost, unfinished = least[1:], least[:-1]
    for spaces in (" ", "\n\n", "\u00a0", "\u000b", "\u001c"):
        yield from (spaces + lost, spaces + lost[1:], lost.replace('":', f'"{spaces}:', 1))
    yield from (lost[2:], lost.replace('"', "'"), lost.replace("_", "-"), lost.replace('"', '" ', 1), '"":1,' + lost)
    for what, instead, times in (('"', "'", -1), (":", " ", -1), (":", "=", 1), (",", ",,", 1), ("}", least, 1)):
        yield least.replace(what, instead, times)
    yield from (unfinished + more for more in (',"more":{"deep":[1,{"a":null}]}}', ',"SHARD":"x"}', ',"":0}', ",}"))
    yield from (unfinished + ',"a":' + "[" * n + "]" * n + "}" for n in (199, 200, 201))
    texts = ("\\ud800", "\\ud83d\\ude00", "\\x", "a\nb", "\\u0000", "\t", "\\u12")
    yield from (unfinished + f',"a":"{text}"}}' for text in texts)
    yield from (unfinished + f',"a":{number}}}' for number in ("01", "+1", ".5", "5.", "1e", "- 1", "0x1"))
    # No integer of these fits into 64 bits. What is wrong behind it is told with its column.
    digits = "9" * 30
    behind = ("}", ",}", " b}", ".}", "e}", "e9,}", ',"b":01}', f',"b":"{digits}', f',"b":-{digits},}}')
    yield from (unfinished + f',"a":{digits}' + rest for rest in behind)
    yield whole[:-1].replace("ቃላት", f'\\"{digits}') + f',"a":{digits}}}'
    # Nor is one of more than 4,300 digits an integer to pydantic.
    yield from (unfinished + f',"a":{"9" * n}}}' for n in (4300, 4301))
    yield from (whole[:n] for n in range(len(whole)))


def at_random(form: Form, whole: Dict[str, str], every: List[str]) -> Iterator[str]:
    """Several faults at once, and every way the members of a shard can go together."""
    chance = random.Random(form.__name__)
    for _ in range(1500):
        answer = {}
        for name, value in whole.items():
            kind: Any = form.model_fields[name].annotation
            fitting = [value, *(json.dumps(w) for w in get_args(kind) if isinstance(w, str)), *ALSO_GOOD.get(kind, [])]
            how = chance.random()
            if how < 0.9:
                answer[name] = chance.choice(fitting)
            elif how < 0.95:
                answer[name] = chance.choice(every)
        yield written(answer)
        yield written(answer)[1:]
        yield damaged(written(answer), chance)


#: What may come between the characters of an answer.
STRAY = [*'{}[],:"\\/ \n\t\r0123456789.eE+-ntfuN', *"é👋\u0000\u007f\u2028", "NaN", "null", "\\u00e9", "\\ud83d"]


def damaged(text: str, chance: random.Random) -> str:
    """A text in which one to three characters were lost, or others came between them."""
    for _ in range(chance.choice([1, 1, 2, 3])):
        at = chance.randrange(len(text) + 1)
        text = text[:at] + chance.choice(["", *STRAY]) + text[at + chance.choice([0, 1]) :]
    return text


def read(form: Form, answer: str) -> Dict[str, Any]:
    """What comes of an answer: the value, or which members are at fault, or in which words it is no JSON.

    Of one that is at fault also what it gives with its first brace put back.
    """
    said: Dict[str, Any] = {"answer": answer}
    try:
        said["value"] = value_of(form.model_validate_json(answer, strict=True))
        return said
    except ValidationError as error:
        if error.errors()[0]["type"] == "json_invalid":
            said["no_json"] = str(error)
        else:
            said["faults"] = sorted({fault(e) for e in error.errors()})
    completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answer))])
    lost: Any = SimpleNamespace(last_completion=completion)
    found = llm_service._try_recover_missing_brace(lost, form)
    if found:
        said["mended"] = value_of(found[0])
    return said


def fault(error: Any) -> str:
    """The member that is at fault, or what is wrong with the answer as a whole."""
    if error["type"] in ("extra_forbidden", "model_type"):
        return str(error["type"])
    return str(error["loc"][0]) if error["loc"] else str(error["ctx"]["error"])


def value_of(result: BaseModel) -> str:
    return json.dumps(result.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)


def like(pattern: Any, chance: random.Random) -> str:
    """A text that fits a pattern. A key that stood here itself would be found by everybody who looks for lost ones."""
    said = ""
    for what, of in pattern:
        kind = str(what)
        if kind == "LITERAL":
            said += chr(of)
        elif kind in ("IN", "NOT_LITERAL"):
            said += chance.choice([c for c in LETTERS if (fits(of, c) if kind == "IN" else ord(c) != of)])
        elif kind == "BRANCH":
            said += like(chance.choice(of[1]), chance)
        elif kind == "SUBPATTERN":
            said += like(of[3], chance)
        elif kind in ("MAX_REPEAT", "MIN_REPEAT"):
            least, most, one = of
            said += "".join(like(one, chance) for _ in range(min(least + chance.choice([0, 0, 1, 5]), most)))
        else:
            assert kind == "AT", kind
    return said


#: What a key and the words around it are made of.
LETTERS = [chr(n) for n in range(32, 127)] + list("\t\n\u000béሰ的\u00a0")


def fits(one_of: Any, c: str) -> bool:
    """Whether a character is in a class of a pattern."""
    within = False
    for what, of in one_of:
        kind = str(what)
        within |= kind == "LITERAL" and ord(c) == of or kind == "RANGE" and of[0] <= ord(c) <= of[1]
        within |= kind == "CATEGORY" and c in " \t\n\r\f\v"
    return within != (str(one_of[0][0]) == "NEGATE")


def texts_with_keys() -> Iterator[str]:
    """Keys of every kind, whole, too short, in other letters, right behind another and inside one, and around them all that
    may or may not end a word."""
    chance = random.Random("keys")
    keys: List[str] = []
    before = ["", " ", "我的密钥是", "é", "x", "_", "-", ".", "'", "=", "\n", "0", "`"]
    before += ["the api key is ", "my secret-key:\t", "Bearer ", "client_secret = "]
    after = ["", " ", ".", "是", "é", "x", "-", "\n", "@", "/", "0" * 450, " and the rest", "`. Bye"]
    for pattern, _ in _COMPILED:
        parts: Any = importlib.import_module("re._parser").parse(pattern.pattern, re.ASCII)
        for _ in range(100):
            key = like(parts, chance)
            keys.append(key)
            changes: List[Callable[[str], str]] = [str.upper, str.lower, lambda k: k[:-1], lambda k: k[1:]]
            changes += [lambda k: k.replace("k", "\u212a"), lambda k: k.replace("s", "ſ")]
            changes += [lambda k: k.replace(" ", "\u00a0"), lambda k: k + " " + k]
            changes += [lambda k: k + chance.choice(keys), lambda k: k[:9] + chance.choice(keys) + k[9:]]
            for change in (str, str, chance.choice(changes)):
                yield chance.choice(before) + change(key) + chance.choice(after)


#: Each of the services the Python knows, and hosts at home or next to one that is.
HOSTS = [*llm_budget.CLOUD_HOST_MARKERS, "api.example.com"]
HOSTS += "localhost my.localhost xlocalhost box.local local gpu-box gpu.lan".split()
HOSTS += "0.0.0.0 9.255.255.255 10.0.0.1 11.0.0.1 127.0.0.1 127.9.9.9 128.0.0.1 169.253.1.1 169.254.1.1 8.8.8.8".split()
HOSTS += "172.15.0.1 172.16.0.1 172.31.255.255 172.32.0.1 192.167.1.1 192.168.0.9 10.0.0 010.0.0.1".split()
HOSTS += "100.63.255.255 100.64.0.1 100.127.255.255 100.128.0.1 [::1] [::] [::2] [fc00::1] [fdff::1] [fe00::1]".split()
HOSTS += "[fe80::1] [febf::1] [fec0::1] [2606:4700::1] [::ffff:192.168.1.5] [::ffff:8.8.8.8]".split()


def budgets() -> Iterator[List[Any]]:
    """An address, what the owner set for a waiting request, and the seconds and tries that follow from both."""
    forms = ["{}", "{}/v1", "http://{}", "https://{}/v1", "HTTP://{}:8000/v1", "http://me:at@{}:80", "http://{}.com"]
    forms += ["//{}", "https://a.com/{}", "http://{}?/@a.com", "http://x{}:1234", "http://{}\r\n"]
    forms += ["{}:" + port for port in ("11434", "01234/v1", "8000?a=b", "8080#c", "80", "99999", "", "x")]
    for host in HOSTS:
        for form in forms:
            address = form.format(host)
            try:
                yield [address, "", times(llm_budget.resolve_budget(None, address))]
            except ValueError:  # nothing that can be asked: brackets in the middle of a name
                continue
    for set_to in ("100", "1000", "0.5", "0"):
        os.environ["CIRIS_API_INTERACTION_TIMEOUT"] = set_to
        for address in ("", "localhost", "deepinfra.com"):
            yield [address, set_to, times(llm_budget.resolve_budget(None, address))]
    del os.environ["CIRIS_API_INTERACTION_TIMEOUT"]


def times(budget: LLMBudgetProfile) -> List[float]:
    evaluator = (budget.dma_per_try_s, budget.dma_attempt_cap)
    shard = (budget.conscience_per_try_s, budget.conscience_attempts)
    return [*evaluator, *shard, budget.thought_budget_s, budget.interact_deadline_s]


def talks() -> Iterator[Dict[str, Any]]:
    """One try of the Python's own client, with every kind of answer and every kind after it."""
    form = EthicalDMAResult
    whole = written(members(form))
    texts = (whole, whole[1:], whole[2:], "I think so.", f"```json\n{whole}\n```", "{}", "")
    replies = [(200, text, "stop") for text in texts]
    replies += [(200, whole, "length"), (200, whole[:40], "length"), (400, "", "")]
    for first in replies:
        for status, text, finish in replies:
            yield asyncio.run(talk(form, [first, (status, text.replace("of rationale", "again"), finish)]))


async def talk(form: Form, replies: List[Tuple[int, str, str]]) -> Dict[str, Any]:
    asked: List[Any] = []

    def service(request: httpx.Request) -> httpx.Response:
        status, text, finish = replies[len(asked)]
        asked.append(json.loads(request.content)["messages"])
        return answered(text, finish) if status == 200 else httpx.Response(status, json={"error": {"message": "no"}})

    asks = client(service, TimeService())
    said: Dict[str, Any] = {"replies": replies}
    try:
        value, _ = await asks.call_llm_structured([{"role": "user", "content": "U"}], form)
        said["value"] = value_of(value)
    except RuntimeError as error:
        unread = asks._categorize_llm_error(error) == "VALIDATION_ERROR"
        said["fault"] = "cut" if "IncompleteOutput" in str(error) else "unread" if unread else "refused"
    return {**said, "asked": len(asked), "again": asked[1][-2:] if len(asked) > 1 else None}


#: What a service replies, the last reply for ever: a status (0: the connection drops), and after how many seconds it wants
#: to be asked again.
Replies = Sequence[Tuple[int, Optional[int]]]
#: Such a service, how often it is tried and for how long each time, and how long the thought has, where that counts.
WAITS: List[Tuple[Replies, int, float, Optional[float]]] = [
    # It says no for ever, to an evaluator and to a judge.
    *(([(status, None)], 3, 90, 190) for status in (0, 400, 401, 402, 408, 429, 503)),
    *(([(status, None)], 4, 45, None) for status in (0, 429, 503)),
    # It says no once.
    *(([(status, None), (200, None)], 1, 90, None) for status in (0, 402, 429, 503)),
    # It names a time: at once, soon, and later than anybody waits.
    *(([(429, seconds)], 1, 1000, None) for seconds in (0, 200)),
    *(([(402, seconds)], 1, 1000, None) for seconds in (None, 0, 1, 20, 301)),
    *(([(402, seconds)], 1, 90, None) for seconds in (20, 79, 81)),
    # It wants time for one reason and then for another. Each has its own count.
    ([(429, None), (0, None), (503, None), (402, None), (402, None), (402, None), (429, None)], 1, 1000, None),
    ([(402, None), (402, None), (402, None), (402, None), (402, None), (429, None)], 1, 1000, None),
]
#: The one reason for a 402 that goes away by itself: the requests under way use up what may be spent at once.
IN_FLIGHT = {"limit_source": "openrouter_in_flight_budget", "reason": "in_flight_budget_exhausted"}


class Clock(selectors.SelectSelector):
    """The time of an event loop that goes on only while everybody waits, and then to the next thing there is to do."""

    now = 0.0

    def select(self, timeout: Optional[float] = None) -> List[Tuple[selectors.SelectorKey, int]]:
        if timeout:
            self.now += timeout
        return super().select(0)


def waits(
    replies: Replies, times: int, patience: float, left: Optional[float], chance: Callable[[float, float], float]
) -> List[List[float]]:
    """The seconds at which the Python asks such a service in each of its tries: its loop over them, its bus and its client."""
    clock = Clock()
    loop = asyncio.SelectorEventLoop(clock)
    tries: List[List[float]] = []

    def now() -> float:
        return clock.now

    def service(request: httpx.Request) -> httpx.Response:
        status, seconds = replies[min(sum(len(asked) for asked in tries), len(replies) - 1)]
        tries[-1].append(now())
        if status == 0:
            raise httpx.ConnectError("no")
        if status == 200:
            return answered(written(members(EthicalDMAResult)), "stop")
        told = "no" if seconds is None else f"try again in {seconds}s"
        error = {"message": told, "code": status, "metadata": IN_FLIGHT if status == 402 else None}
        headers = {} if seconds is None else {"retry-after": str(seconds)}
        return httpx.Response(status, json={"error": error}, headers=headers)

    async def evaluate() -> Any:
        tries.append([])
        question: Any = [{"role": "user", "content": "U"}]
        return await bus.call_llm_structured(question, EthicalDMAResult, 8192, 0.0, handler_name="")

    async def at_once(work: Callable[[], Any]) -> Any:
        return work()

    time_service: Any = SimpleNamespace(timestamp=now, now=lambda: datetime.fromtimestamp(now(), timezone.utc))
    registry = ServiceRegistry()
    registry.register_service(ServiceType.LLM, client(service, time_service))
    bus = llm_bus.LLMBus(service_registry=registry, time_service=time_service)
    with (
        patch.object(loop, "time", now),
        patch.multiple(time, time=now, monotonic=now, perf_counter=now),
        patch.object(llm_budget.Deadline.__init__, "__defaults__", (now,)),
        patch.object(asyncio, "to_thread", at_once),
        patch.object(random, "uniform", chance),
        contextlib.suppress(DMAFailure),
    ):
        deadline = llm_budget.Deadline(left) if left else None
        stage = run_dma_with_retries(evaluate, retry_limit=times, timeout_seconds=patience, deadline=deadline)
        loop.run_until_complete(stage)
    # A service whose fault did not end is left alone for a while, so that a further try finds nobody to ask.
    return [asked for asked in tries if asked]


def client(service: Callable[[httpx.Request], httpx.Response], clock: Any) -> Any:
    """The Python's own client, with this service behind it."""
    llm_service.openai_http_client = lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(service))
    config = llm_service.OpenAIConfig(api_key="none", base_url="http://127.0.0.1/v1", model_name="m")
    return llm_service.OpenAICompatibleClient(config=config, time_service=clock)


def answered(text: str, finish: str) -> httpx.Response:
    choice = {"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": text}}
    usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    whole = {"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [choice], "usage": usage}
    return httpx.Response(200, json=whole)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    said = {
        "talks": list(talks()),
        # With the shortest waits that chance gives it, and with the longest.
        "waits": [(*case, *(waits(*case, end) for end in (min, max))) for case in WAITS],
        "budgets": list(budgets()),
        "forms": {form.__name__: [read(form, answer) for answer in dict.fromkeys(answers(form))] for form in FORMS},
        "keys": [[text, hide_keys(text)] for text in dict.fromkeys(texts_with_keys())],
    }
    print(json.dumps(said))
