"""The mock LLM as an HTTP server: OpenAI-compatible chat completions with scripted answers (CIRISAgent#1351).

``--mock-llm`` starts one inside the agent (``service.py``) and points the agent's normal LLM client at it. A mock run
then goes through what a live run goes through: the merging of messages, the schema the client library writes into the
prompt, the parsing of the answer, the second ask after an answer that does not parse, error handling and the circuit
breaker. ``python -m ciris_adapters.mock_llm`` runs the same server by itself, for an agent started as a black box.

``POST /v1/chat/completions`` answers from the scripts in ``responses.py``; ``GET /v1/models`` lists the one model.
It listens on 127.0.0.1 only.
"""

import json
import logging
import socketserver
import sys
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

from openai.types import CompletionUsage
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_message_tool_call import ChatCompletionMessageToolCall, Function
from pydantic import BaseModel, Field, ValidationError

from ciris_engine.logic.utils.mock_llm_guard import MOCK_MODEL_NAME
from ciris_engine.schemas.types import JSONDict

from .responses import _RESPONSE_MAP, create_response
from .schemas import MockLLMConfig

logger = logging.getLogger(__name__)

LOOPBACK = "127.0.0.1"


class _Named(BaseModel):
    name: str


class _Tool(BaseModel):
    function: _Named


class _ResponseFormat(BaseModel):
    type: str
    json_schema: Optional[_Named] = None


class ChatRequest(BaseModel):
    """What the mock reads of a request. It ignores the parameters it has no use for (temperature, seed, ...)."""

    messages: List[JSONDict] = Field(..., min_length=1)
    response_format: Optional[_ResponseFormat] = None
    tools: Optional[List[_Tool]] = None
    metadata: Optional[JSONDict] = None
    stream: Optional[bool] = None


@dataclass(frozen=True)
class Question:
    """A request as the scripts see it."""

    #: Name of the schema the answer must fit; None when the caller wants plain text.
    schema: Optional[str]
    #: The messages as the agent wrote them, without the schema the client library added.
    messages: List[JSONDict]
    #: The task the call belongs to, which the test directives are kept by (``directives.py``).
    task: Optional[str]


class Refused(Exception):
    """Answer this request with an HTTP error."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


#: The schemas the scripts can answer, by the name a request carries.
_SCRIPTED: Dict[str, Type[BaseModel]] = {model.__name__: model for model in _RESPONSE_MAP}


def scripted_answer(question: Question) -> str:
    """The scripts' answer, as the text a model would write."""
    if question.schema is None:
        return "[MOCK LLM] OK"
    model = _SCRIPTED.get(question.schema)
    if model is None:
        raise Refused(HTTPStatus.BAD_REQUEST, f"the mock LLM has no scripted answer for {question.schema!r}")
    answer: BaseModel = create_response(model, messages=question.messages, task_id=question.task)
    return answer.model_dump_json()


def read_question(request: ChatRequest) -> Question:
    """Find the schema the caller wants, wherever its client puts it: in a tool, in ``response_format`` or in the text."""
    messages, schema = [_with_plain_system_text(message) for message in request.messages], None
    wanted = request.response_format
    if request.tools:
        schema = request.tools[0].function.name
    elif wanted is not None and wanted.json_schema is not None:
        schema = wanted.json_schema.name
    else:
        messages, schema = _cut_schema(messages)
        if schema is None and wanted is not None and wanted.type == "json_object":
            raise Refused(HTTPStatus.BAD_REQUEST, "asked for JSON, but no system message holds a schema with a title")
    task = (request.metadata or {}).get("interaction_id")
    return Question(schema=schema, messages=messages, task=str(task) if task else None)


def _with_plain_system_text(message: JSONDict) -> JSONDict:
    """A system message's text as one string. Beside a picture, a JSON-mode client sends every text as a list of parts."""
    content = message.get("content")
    if message.get("role") != "system" or not isinstance(content, list):
        return message
    return {**message, "content": "\n\n".join(part.get("text", "") for part in content)}


def _cut_schema(messages: List[JSONDict]) -> Tuple[List[JSONDict], Optional[str]]:
    """The messages without the JSON schema a JSON-mode client writes into the system text, and that schema's title.

    The schema has to go: the scripts search the prompt for words like a tool's name, and its field descriptions
    contain them.
    """
    for index, message in enumerate(messages):
        text = message.get("content")
        if message.get("role") != "system" or not isinstance(text, str):
            continue
        found = _find_schema(text)
        if found is not None:
            start, end, title = found
            cut = {**message, "content": text[:start] + text[end:]}
            return [*messages[:index], cut, *messages[index + 1 :]], title
    return messages, None


def _find_schema(text: str) -> Optional[Tuple[int, int, str]]:
    """Start, end and title of the last JSON schema in ``text``."""
    found = None
    decoder = json.JSONDecoder()
    at = text.find("{")
    while at != -1:
        try:
            value, end = decoder.raw_decode(text, at)
        except ValueError:
            end = at + 1
        else:
            if isinstance(value, dict) and "properties" in value and isinstance(value.get("title"), str):
                found = (at, end, value["title"])
        at = text.find("{", end)
    return found


def _tokens(messages: List[JSONDict]) -> int:
    """A count for the usage figures: four characters a token, 100 tokens a picture."""
    total = 0
    for message in messages:
        content = message.get("content") or ""
        parts: List[Any] = content if isinstance(content, list) else [{"text": content}]
        total += sum(len(part["text"]) // 4 if "text" in part else 100 for part in parts)
    return max(1, total)


#: What an unknown path is answered. The path itself is not repeated: an answer that carries what the caller
#: sent is how a page gets somebody else's script (SonarCloud pythonsecurity:S5131); the log has the path.
NO_SUCH_PATH = "no such path: this stand-in answers GET /v1/models and POST /v1/chat/completions"


class _Handler(BaseHTTPRequestHandler):
    server: "MockLLMServer"
    protocol_version = "HTTP/1.1"  # connections stay open between calls, as a provider's do
    disable_nagle_algorithm = True  # headers and body are two writes; without this the second waits about 40 ms

    def do_GET(self) -> None:
        if self.path != "/v1/models":
            return self._send_error(HTTPStatus.NOT_FOUND, NO_SUCH_PATH)
        model = {"id": MOCK_MODEL_NAME, "object": "model", "created": 0, "owned_by": "ciris"}
        self._send(HTTPStatus.OK, json.dumps({"object": "list", "data": [model]}))

    def do_POST(self) -> None:
        length = self.headers.get("Content-Length")
        if length is None:
            self.close_connection = True  # what follows on this connection cannot be told apart from the body
            return self._send_error(HTTPStatus.LENGTH_REQUIRED, "send a Content-Length")
        body = self.rfile.read(int(length))
        if self.path != "/v1/chat/completions":
            return self._send_error(HTTPStatus.NOT_FOUND, NO_SUCH_PATH)
        self._send(*self.server.complete(body))

    def _send_error(self, status: HTTPStatus, message: str) -> None:
        self._send(status, _error(message))

    def _send(self, status: HTTPStatus, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("[MOCK_LLM] " + format, *args)


def _error(message: str) -> str:
    """An error in the shape OpenAI-compatible providers send."""
    return json.dumps({"error": {"message": message, "type": "mock_llm_error", "param": None, "code": None}})


class MockLLMServer(ThreadingHTTPServer):
    """The server. It answers in threads of its own, so it never waits for the agent's event loop."""

    request_queue_size = 128  # an agent opens a dozen connections at once; the default of 5 makes some wait a second

    def __init__(
        self,
        config: Optional[MockLLMConfig] = None,
        port: int = 0,
        answer: Callable[[Question], str] = scripted_answer,
    ) -> None:
        """Take the port (0: any free one). ``answer`` stands in for the scripts in a test."""
        self._config = config or MockLLMConfig()
        if self._config.record_file is not None:
            self._config.record_file.touch()  # a path that cannot be written fails here, not on every call
        self._answer = answer
        self._lock = threading.Lock()
        self._requests = 0
        self._thread: Optional[threading.Thread] = None
        super().__init__((LOOPBACK, port), _Handler)

    @property
    def base_url(self) -> str:
        """What an OpenAI-compatible client takes as its base URL."""
        return f"http://{LOOPBACK}:{self.server_port}/v1"

    def start(self) -> None:
        """Serve in the background until ``stop``."""
        self._thread = threading.Thread(target=self.serve_forever, name="mock-llm-server", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop serving and free the port."""
        if self._thread is not None:
            self.shutdown()
            self._thread.join()
        self.server_close()

    def complete(self, body: bytes) -> Tuple[HTTPStatus, str]:
        """The status and the JSON text that answer one chat-completions request."""
        with self._lock:
            self._requests += 1
            number = self._requests
        try:
            status, reply = HTTPStatus.OK, self._completion(number, body).model_dump_json(exclude_none=True)
        except Refused as refusal:
            status, reply = refusal.status, _error(str(refusal))
        except Exception:
            logger.exception("[MOCK_LLM] the scripted answer to request %d failed", number)
            status, reply = HTTPStatus.INTERNAL_SERVER_ERROR, _error("the mock LLM's script failed; its log says why")
        self._record(number, body, status, reply)
        return status, reply

    def _completion(self, number: int, body: bytes) -> ChatCompletion:
        try:
            request = ChatRequest.model_validate_json(body)
        except ValidationError as error:
            faults = "; ".join(
                f"{'.'.join(map(str, fault['loc']))}: {fault['msg']}" for fault in error.errors(include_input=False)
            )
            raise Refused(HTTPStatus.BAD_REQUEST, f"not a chat-completions request: {faults}") from None
        if request.stream:
            raise Refused(HTTPStatus.BAD_REQUEST, "the mock LLM does not stream")
        if self._config.delay_ms:
            time.sleep(self._config.delay_ms / 1000)
        if int(number * self._config.failure_rate) > int((number - 1) * self._config.failure_rate):
            raise Refused(HTTPStatus.SERVICE_UNAVAILABLE, "simulated failure (MOCK_LLM_FAILURE_RATE)")

        question = read_question(request)
        text = self._answer(question)
        if request.tools:
            called = Function(name=question.schema or "", arguments=text)
            call = ChatCompletionMessageToolCall(id=f"call_mock_{number}", type="function", function=called)
            message = ChatCompletionMessage(role="assistant", tool_calls=[call])
        else:
            message = ChatCompletionMessage(role="assistant", content=text)
        prompt_tokens, completion_tokens = _tokens(request.messages), max(1, len(text) // 4)
        return ChatCompletion(
            id=f"chatcmpl-mock-{number}",
            object="chat.completion",
            created=int(time.time()),
            # Never the model the caller asked for: the agent recognises a mock by this name (mock_llm_guard, #1244).
            model=MOCK_MODEL_NAME,
            choices=[Choice(index=0, finish_reason="tool_calls" if request.tools else "stop", message=message)],
            usage=CompletionUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
        )

    def _record(self, number: int, body: bytes, status: HTTPStatus, reply: str) -> None:
        """Append the request as it came off the wire, and its answer, to ``MOCK_LLM_RECORD_FILE``."""
        if self._config.record_file is None:
            return
        try:
            request = json.loads(body)
        except ValueError:
            request = body.decode("utf-8", "replace")
        entry = {"n": number, "request": request, "status": int(status), "reply": json.loads(reply)}
        with self._lock, self._config.record_file.open("a", encoding="utf-8") as record:
            record.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def server_bind(self) -> None:
        # HTTPServer also asks DNS for this machine's full name, which takes seconds on some machines.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = LOOPBACK, self.socket.getsockname()[1]

    def handle_error(self, request: Any, client_address: Any) -> None:
        # The default prints to stderr, and also when a caller gave up on its call and closed the connection.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            logger.exception("[MOCK_LLM] a request failed")
