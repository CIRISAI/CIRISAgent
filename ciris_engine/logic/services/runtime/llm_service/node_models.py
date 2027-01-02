"""The model call through the node (CC 3.1.9.4, CC 2.7.11).

``OpenAICompatibleClient`` asks in one place, ``create_with_completion``. ``NodeInstructor`` stands there and holds the
client of today. Where the node has an adapter for models, the node makes the request: it keeps the key, reads the halt
before it asks, and signs for what was answered. Only the request is the node's. What an answer must be, and how a model
is asked again, stays with the library that reads it today, so both ways judge an answer alike.
"""

import asyncio
import copy
import hashlib
import json
import logging
import math
import re
from itertools import count
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Sequence, Set, Tuple, Union, cast

import httpx
import instructor
from openai import APIConnectionError, APITimeoutError
from openai.types.chat import ChatCompletion

from ciris_engine.logic.config.llm_addresses import host_of
from ciris_engine.logic.registries.base import ServiceRegistry, get_global_registry
from ciris_engine.logic.utils import node_units
from ciris_engine.logic.utils.node_units import NoAdapters, NodeRefused
from ciris_engine.schemas.runtime.enums import ServiceType
from ciris_engine.schemas.runtime.node_units import (
    ModelAnswer,
    ModelAsk,
    ModelForm,
    ModelMessage,
    ModelObject,
    ModelPicture,
    ModelSent,
    ModelText,
    NodeAsk,
    NodeAsker,
    NodeCall,
    NodeCapture,
    NodeRefusal,
    NodeSetting,
    OwnersModel,
)
from ciris_engine.schemas.services.llm import LLMMessage, LLMRequestMetadata, TextContentBlock
from ciris_engine.schemas.types import JSONDict

from .anthropic_http import AnthropicHTTPClient, AnthropicHTTPInstructor, openai_error
from .provider_limits import REASON_WEIGHT_EXCEEDS_BUDGET, budget_identity

logger = logging.getLogger(__name__)

#: The node's tool for a question to a model, and the adapter that has it.
MODEL_TOOL = "model.ask"
_UNIT = "model"

#: How a service that speaks OpenAI's form is asked for an object, in the library's words and in the node's.
_OBJECT_BY: Dict[instructor.Mode, Literal["json", "words", "function"]] = {
    instructor.Mode.JSON: "json",
    instructor.Mode.MD_JSON: "words",
    instructor.Mode.TOOLS: "function",
}

#: What can be told to the node of a question. A member that is not here stays with the client of today.
_KNOWN = frozenset(
    ("model", "messages", "response_model", "max_retries", "temperature", "max_tokens", "seed", "extra_body")
)
#: What the client of today puts into ``extra_body`` and the node says by itself.
_SAID_BY_THE_NODE = ("reasoning", "reasoning_effort", "thinking", "chat_template_kwargs", "output_config", "metadata")
#: What ``metadata`` tells a service of the task. The node tells the same, each in its own words.
_OF_THE_TASK = frozenset(LLMRequestMetadata.model_fields)
#: What the node says to OpenRouter of those that serve a model for it.
_SAID_TO_OPENROUTER: JSONDict = {"data_collection": "deny"}

#: The node does not hold what it was told: somebody took it away, or the node began anew.
_NOT_HELD = ("units.no_model", "units.key_missing", "units.key_for_another_place")

#: The status a no of a service stands for where the service sent none, and the code word the code above reads.
_AS_TODAY: Dict[str, Tuple[int, Optional[str]]] = {
    "units.rate_limited": (429, "rate_limit_exceeded"),
    "units.in_flight_budget": (402, None),
    "units.spending_limit": (402, "insufficient_quota"),
    "units.key_refused": (401, "invalid_api_key"),
    "units.no_such_model": (404, "model_not_found"),
    "units.policy_blocked": (404, None),
    "units.too_long": (400, "context_length_exceeded"),
    "units.filtered": (400, "content_filter"),
    "units.refused": (400, None),
}


class _Told(NamedTuple):
    """What the node holds under a name. Of the key it says only which one of this process it is."""

    setting: OwnersModel
    account: Tuple[str, str]


#: What each name stands for, for all clients of this process. Two keys for one model are two names.
_HELD: Dict[str, _Told] = {}


class NodeCompletion(ChatCompletion):
    """An answer the node brought, in the form the code above reads."""

    provider: Optional[str] = None
    sent: ModelSent


class NoForm(ValueError):
    """The node has no form for this question."""


def _is_at(address: str, domain: str) -> bool:
    host = host_of(address)
    return host == domain or host.endswith("." + domain)


def _message(given: Any) -> ModelMessage:
    """Raises ``ValueError`` for what the node cannot say: a name, a picture by its address or in another detail."""
    beside = {name for name, value in given.items() if value is not None} - {"role", "content"}
    if beside:
        raise NoForm(f"a message with {', '.join(sorted(beside))}")
    message = LLMMessage.model_validate(given)
    if isinstance(message.content, str):
        return ModelMessage(role=message.role, content=message.content)
    parts: List[Union[ModelText, ModelPicture]] = []
    for block in message.content:
        if isinstance(block, TextContentBlock):
            parts.append(ModelText(text=block.text))
        elif block.image_url.detail in (None, "auto"):
            parts.append(ModelPicture(data=block.image_url.url))
        else:
            raise NoForm("a picture in another detail")
    return ModelMessage(role=message.role, content=parts)


def _block_in_words(block: Dict[str, Any]) -> str:
    if block.get("type") == "tool_use":
        return json.dumps(block.get("input"), ensure_ascii=False)
    if block.get("type") == "tool_result":
        return str(block.get("content", ""))
    return str(block.get("text", ""))


def _in_words(turn: Dict[str, Any]) -> ModelMessage:
    """A turn the library adds to ask again. A call and its result stand as what was said in them."""
    content = turn.get("content") or ""
    calls = turn.get("tool_calls") or []
    if calls:
        content = "\n".join(str(call["function"]["arguments"]) for call in calls)
    elif not isinstance(content, str):
        content = "\n".join(_block_in_words(block) for block in content)
    return ModelMessage(role="assistant" if turn["role"] == "assistant" else "user", content=content)


def _function_in(prepared: Dict[str, Any]) -> Optional[str]:
    """The function the library wants the answer to call, where it wants one."""
    tools = prepared.get("tools")
    return str((tools[0].get("function") or tools[0])["name"]) if tools else None


def _was_cut_off(answer: ModelAnswer) -> bool:
    return answer.finish in ("length", "max_tokens")


def _completion(answers: Sequence[ModelAnswer], function: Optional[str]) -> NodeCompletion:
    """The last of ``answers`` as OpenAI's form has it, with the tokens of all."""
    last = answers[-1]
    asked, answered = sum(a.usage.asked for a in answers), sum(a.usage.answered for a in answers)
    message: Dict[str, Any] = {"role": "assistant", "content": last.text}
    if function is not None:
        call = {"id": "call", "type": "function", "function": {"name": function, "arguments": last.text}}
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
    finish = "length" if _was_cut_off(last) else "stop" if function is None else "tool_calls"
    return NodeCompletion.model_validate(
        {
            "id": "",
            "object": "chat.completion",
            # Nobody reads it. The time would stand in the library's error, where a 429 in its digits reads as a pause.
            "created": 0,
            "model": last.served_as,
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": {"prompt_tokens": asked, "completion_tokens": answered, "total_tokens": asked + answered},
            "provider": last.served_by,
            "sent": last.sent,
        }
    )


def _claudes_message(answer: ModelAnswer, function: Optional[str]) -> Dict[str, Any]:
    """``answer`` as the Messages API has it."""
    block: Dict[str, Any] = {"type": "text", "text": answer.text}
    if function is not None and answer.object is not None:
        block = {"type": "tool_use", "id": "call", "name": function, "input": json.loads(answer.object)}
    return {
        "id": "",
        "type": "message",
        "role": "assistant",
        "model": answer.served_as,
        "content": [block],
        "stop_reason": "max_tokens" if _was_cut_off(answer) else "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": answer.usage.asked, "output_tokens": answer.usage.answered},
    }


def _log_rows(name: str, captures: Sequence[NodeCapture]) -> None:
    rows = [capture.signed for capture in captures if capture.signed]
    if rows:
        logger.info("[LLM_NODE] The node signed for what %s answered: %s", name, ", ".join(rows))


def _as_today(refusal: NodeRefusal, address: str) -> Exception:
    """The exception today's client raises for this no of a service.

    The node repeats no sentence of a service, since one can hold what was asked. So these words are the node's, beside
    the status and the code words that the service sent.
    """
    request = httpx.Request("POST", address)
    if refusal.reason == "units.late":
        return APITimeoutError(request=request)
    if refusal.reason == "units.unreachable":
        return APIConnectionError(message=refusal.text, request=request)
    status, code = _AS_TODAY.get(refusal.reason, (400 if refusal.whose == "service" else 500, None))
    told = re.match(r"HTTP ([45]\d\d)\b", refusal.detail or "")
    if told:
        status = int(told[1])
    text = refusal.text
    headers: Dict[str, str] = {}
    if refusal.reason == "units.refused" and status == 404:
        # The service named no model. The node's sentence does, and beside a 404 that reads as an unknown one.
        text = "The service has nothing at this address. Check the address."
    if refusal.retry_after_ms is not None:
        seconds = refusal.retry_after_ms / 1000
        headers["retry-after"] = f"{seconds:.1f}"
        if refusal.reason == "units.rate_limited":
            text = f"{text} Please try again in {seconds:.1f}s."
    error: JSONDict = {"message": text, "code": code, "detail": refusal.detail}
    words = (refusal.detail or "").split()
    limit = next((word for word in words if word.startswith("openrouter_")), None)
    if limit is not None:
        reason = REASON_WEIGHT_EXCEEDS_BUDGET if REASON_WEIGHT_EXCEEDS_BUDGET in words else None
        error["metadata"] = {"limit_source": limit, "reason": reason}
    response = httpx.Response(status, headers=headers, json={"error": error}, request=request)
    return openai_error(f"Error code: {status} - {error}", response, error)


class _Question:
    """One question of the code above, and what the node answered to it so far."""

    def __init__(self, by: "NodeInstructor", asker: NodeAsker, asked: Dict[str, Any]) -> None:
        model = asked["response_model"]
        schema = json.dumps(model.model_json_schema(), indent=2, ensure_ascii=False)
        self._by = by
        self.asker = asker
        self.model: str = asked["model"]
        self.messages = [_message(message) for message in asked["messages"]]
        self.form = ModelForm(object=ModelObject(name=model.__name__, schema_text=schema))
        self.most_tokens: int = asked["max_tokens"]
        self.temperature: float = asked["temperature"]
        self.seed: Optional[int] = asked.get("seed")
        self.extra: JSONDict = asked.get("extra_body") or {}
        #: The library's own word, for a model that takes no temperature without it.
        self.effort: Optional[str] = None
        self._answers: List[ModelAnswer] = []
        self._function: Optional[str] = None
        self._prepared: Optional[int] = None

    async def _ask(self, prepared: Dict[str, Any]) -> ModelAnswer:
        """The library has written the form into the messages. The node does that too, so it gets them as they were.

        What the library added to ask again stands behind those it prepared the first time.
        """
        messages = prepared["messages"]
        if self._prepared is None:
            self._prepared = len(messages)
        answer = await self._by.ask(self, [_in_words(turn) for turn in messages[self._prepared :]])
        self._answers.append(answer)
        self._function = _function_in(prepared)
        return answer

    async def chat(self, *_: Any, **prepared: Any) -> NodeCompletion:
        """In the place of ``AsyncOpenAI``'s ``chat.completions.create``."""
        self.effort = prepared.get("reasoning_effort")
        return _completion([await self._ask(prepared)], self._function)

    async def message(self, *_: Any, **prepared: Any) -> Any:
        """In the place of ``AsyncAnthropic``'s ``messages.create``."""
        from anthropic.types import Message  # not on a phone

        return Message.model_validate(_claudes_message(await self._ask(prepared), self._function))

    async def create_message(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """In the place of ``AnthropicHTTPClient``'s."""
        return _claudes_message(await self._ask(payload), self._function)

    def completion(self) -> NodeCompletion:
        return _completion(self._answers, self._function)


class _Chat:
    def __init__(self, completions: "NodeInstructor") -> None:
        self.completions = completions


class NodeInstructor:
    """Stands in for the instructor client ``today``, and is asked as that one is."""

    def __init__(self, today: Any, speaks: Optional[Literal["openai", "anthropic"]], timeout_s: float) -> None:
        """``speaks``: None where ``today`` asks in a form the node does not have."""
        self.today = today
        self.speaks = speaks
        #: Today's client gives up when nothing has come for so long. It waits without an end for a service that sends
        #: a blank line now and then, as some do while a model is at work. The node needs an end: twice as long.
        self.silence_s = math.ceil(timeout_s)
        self.patience_ms = 2 * self.silence_s * 1000
        self.chat = _Chat(self)
        self._told: Dict[str, _Told] = {}
        self._telling = asyncio.Lock()
        self._said_why: Set[str] = set()

    @property
    def client(self) -> Any:
        """A new key or a new address is written here."""
        return self.today.client

    @property
    def mode(self) -> Any:
        return self.today.mode

    async def create_with_completion(self, *, asker: NodeAsker, **asked: Any) -> Tuple[Any, Any]:
        """The answer, and what came with it. ``asker``: for which thought and task. Today's client is not told."""
        if await node_units.runs(MODEL_TOOL):
            refused: Optional[NodeRefused] = None
            try:
                return await self._by_the_node(self._in_the_nodes_form(asker, asked), asked)
            except NoAdapters:
                why = "it is gone"
            except NoForm as error:
                why = f"it has no form for {error}"
            except NodeRefused as no:
                if not no.it_cannot:
                    raise
                refused, why = no, no.for_a_person
            await node_units.go_on_from_here(MODEL_TOOL, refused)
            level = logging.DEBUG if why in self._said_why else logging.WARNING
            self._said_why.add(why)
            logger.log(level, "[LLM_NODE] %s is asked from here and not by the node: %s", asked.get("model"), why)
        return cast(Tuple[Any, Any], await self.today.chat.completions.create_with_completion(**asked))

    def _in_the_nodes_form(self, asker: NodeAsker, asked: Dict[str, Any]) -> _Question:
        if self.speaks is None:
            raise NoForm("the way this provider is asked")
        unknown = asked.keys() - _KNOWN
        if unknown:
            raise NoForm(", ".join(sorted(unknown)))
        if self.speaks == "openai" and self.mode not in _OBJECT_BY:
            raise NoForm(f"the mode {self.mode}")
        metadata = (asked.get("extra_body") or {}).get("metadata")
        if metadata is not None and (self.speaks != "openai" or not _OF_THE_TASK.issuperset(metadata)):
            raise NoForm("the metadata this service wants")
        try:
            return _Question(self, asker, asked)
        except NoForm:
            raise
        except ValueError:  # what it says can hold what was asked
            raise NoForm("a message of this kind") from None

    async def _by_the_node(self, question: _Question, asked: Dict[str, Any]) -> Tuple[Any, NodeCompletion]:
        """Read by today's library, which takes ``question`` for the service."""
        asked = {**asked, "messages": copy.deepcopy(asked["messages"])}  # an older instructor writes into them
        try:
            if isinstance(self.today, AnthropicHTTPInstructor):
                over_https = AnthropicHTTPInstructor(cast(AnthropicHTTPClient, question))
                parsed, _ = await over_https.chat.completions.create_with_completion(**asked)
            elif self.speaks == "anthropic":
                create = instructor.patch(create=question.message, mode=self.mode, provider=self.today.provider)
                parsed = await create(**asked)
            else:
                parsed = await instructor.patch(create=question.chat, mode=self.mode)(**asked)
        except Exception as error:
            # The library wraps what goes wrong while it asks. These two are for the code above.
            told = error if isinstance(error, (NoAdapters, NodeRefused)) else error.__cause__
            if isinstance(told, (NoAdapters, NodeRefused)):
                raise told from None
            raise
        return parsed, question.completion()

    async def ask(self, question: _Question, again: Sequence[ModelMessage]) -> ModelAnswer:
        """One exchange with the model; ``again``: what was added to ask it once more."""
        name = await self._tell(question)
        try:
            return await self._ask(name, question, again)
        except NodeRefused as refused:
            if refused.refusal.reason not in _NOT_HELD:
                raise
        self._told.pop(name, None)
        return await self._ask(await self._tell(question), question, again)

    async def _ask(self, name: str, question: _Question, again: Sequence[ModelMessage]) -> ModelAnswer:
        arguments = ModelAsk(
            model=name,
            messages=[*question.messages, *again],
            form=question.form,
            most_tokens=question.most_tokens,
            temperature=question.temperature,
            seed=question.seed,
        ).model_dump(by_alias=True, exclude_none=True)
        call = NodeCall(tool=MODEL_TOOL, arguments=arguments)
        try:
            answer = await node_units.ask(NodeAsk(call=call, asker=question.asker, patience_ms=self.patience_ms))
        except NodeRefused as refused:
            _log_rows(name, refused.refusal.captures)
            if refused.by_the_node:
                raise
            raise _as_today(refused.refusal, str(self.client.base_url)) from None
        _log_rows(name, answer.captures)
        return ModelAnswer.model_validate(answer.said)

    async def _tell(self, question: _Question) -> str:
        """The name of the model at the node, told now where anything of it has changed.

        The address and the key are read each time: both are changed while this client lives.
        """
        async with self._telling:
            address, key = self.at_the_node(self.client.base_url), self.client.api_key or None
            setting = OwnersModel(
                address=address,
                model=question.model,
                speaks=cast(Literal["openai", "anthropic"], self.speaks),
                object_by=_OBJECT_BY[self.mode] if self.speaks == "openai" else "json",
                more=self._more(address, question),
                wants_key=key is not None,
                silence_s=self.silence_s,
                names_work="metadata" in question.extra,
            )
            now = _Told(setting, budget_identity(address, key))
            name = self._name(now)
            if self._told.get(name) != now:
                await node_units.keep(_UNIT, name, setting.model_dump(), key)
                self._told[name] = now
                registry = get_global_registry()
                # One that stands outside does not know which of them are still in use.
                if any(client is self for _, client in _who_asks(registry)):
                    await take_back_unused(registry)
            return name

    def at_the_node(self, address: Any) -> str:
        """``address`` as the node is told of it."""
        said = str(httpx.URL(str(address))).rstrip("/")
        return f"{said}/v1" if self.speaks == "anthropic" else said

    @staticmethod
    def _more(address: str, question: _Question) -> JSONDict:
        """What the node does not know of the request: above all, whom its owner lets OpenRouter hand it to."""
        more = {name: value for name, value in question.extra.items() if name not in _SAID_BY_THE_NODE}
        if question.effort is not None:
            more["reasoning_effort"] = question.effort
        if _is_at(address, "openrouter.ai"):
            wanted = more.pop("provider", None)
            if wanted != _SAID_TO_OPENROUTER:
                # Laid over what the node says, where null takes a member away.
                more["provider"] = {"data_collection": None, **wanted} if isinstance(wanted, dict) else None
        return more

    def _name(self, now: _Told) -> str:
        """A name made of host and model, for this setting with this key alone."""
        setting = now.setting
        words = re.sub(r"[^a-z0-9]+", "-", f"{host_of(setting.address)}-{setting.model}".lower())[:27].strip("-")
        digest = hashlib.sha256(f"{setting.address} {setting.model}".encode()).hexdigest()[:8]
        family = f"{words}-{digest}".lstrip("-")
        for n in count(1):
            name = family if n == 1 else f"{family}-{n}"
            if name not in _HELD or _HELD[name] in (now, self._told.get(name)):
                break
        _HELD[name] = now
        return name

    def holds(self, name: str) -> bool:
        """Whether this client has told the node a model by this name."""
        return name in self._told


def _who_asks(registry: ServiceRegistry) -> List[Tuple[Any, NodeInstructor]]:
    """The providers of this agent, whatever state they are in, and the client each of them asks with."""
    providers = [provider.instance for provider in registry._services.get(ServiceType.LLM, [])]
    clients = [getattr(provider, "instruct_client", None) for provider in providers]
    return [(provider, client) for provider, client in zip(providers, clients) if isinstance(client, NodeInstructor)]


async def take_back_unused(registry: ServiceRegistry) -> None:
    """Have the node forget each model, with its key, that no provider of this agent asks any more.

    For when a provider is removed, and when the node has been told of a model, which is so in each run: what was
    changed between two runs is found then. One that is taken back too early is told again by whoever asks it.
    """
    who_asks = _who_asks(registry)
    asked = {
        (client.at_the_node(address), provider.model_name)
        for provider, client in who_asks
        if client.speaks is not None
        for address in (client.client.base_url, *provider._endpoint_urls)
    }

    def in_use(held: NodeSetting) -> bool:
        # Of two keys for one model, only the one somebody still asks with.
        somebodys = held.name not in _HELD or any(client.holds(held.name) for _, client in who_asks)
        return somebodys and (held.value.get("address"), held.value.get("model")) in asked

    try:
        await node_units.take_back(_UNIT, in_use)
    except (NoAdapters, NodeRefused) as error:
        logger.warning("[LLM_NODE] The node may still hold models that nobody here asks any more: %s", error)


__all__ = ["MODEL_TOOL", "NodeCompletion", "NodeInstructor", "take_back_unused"]
