"""What the node's adapters are asked, and what they answer (CC 3.1.9.4).

An adapter asks a service outside the mesh: a model, a search service. The Constitution makes it a unit the NODE runs, so
the agent asks the node. These are the types of the server's crate ``ciris-units``, as far as this agent reads them.

What is sent is closed: a member the node does not know would be a mistake here. What comes back is open: a newer node
may say more, and that is passed over.
"""

from typing import Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

from ciris_engine.schemas.types import JSONDict, JSONValue


class NodeCall(BaseModel):
    """A call as the review saw it: a secret stands in it as its reference, never as its value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verb: Literal["tool"] = "tool"
    tool: str
    arguments: JSONDict = Field(default_factory=dict)
    channel: str = ""


class NodeAsker(BaseModel):
    """Who asks, and what for. An act needs the fingerprint its review passed (CC 2.7.11)."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    who: Literal["agent", "person", "node"] = "agent"
    thought: Optional[str] = None
    task: Optional[str] = None
    what_for: Optional[Literal["act", "context", "thinking"]] = Field(None, alias="for")
    reviewed: Optional[str] = Field(None, description="-16:<hex>, where it is an act")


class NodeAsk(BaseModel):
    """One question to one of the node's adapters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    call: NodeCall
    asker: NodeAsker
    patience_ms: int = Field(..., gt=0, description="For the whole of it. To stop waiting here does not end it there")


class NodeBytes(BaseModel):
    digest: str
    size: int


class NodeCapture(BaseModel):
    """What a service was asked and what it answered, by their digests, and the row the node signed for it."""

    kind: str
    unit: str
    endpoint: str
    status: str
    at_ms: int
    request: NodeBytes
    response: Optional[NodeBytes] = None
    row: Dict[str, str] = Field(default_factory=dict)

    @property
    def signed(self) -> Optional[str]:
        """The id of the signed row, where there is one."""
        return self.row.get("signed")


class NodeRefusal(BaseModel):
    """No answer, and why."""

    whose: Literal["node", "service", "unreachable"]
    reason: str
    text: str
    detail: Optional[str] = None
    retry_after_ms: Optional[int] = None
    captures: List[NodeCapture] = Field(default_factory=list)


class NodeAnswer(BaseModel):
    """What the service gave back. Prose of other people stands in it as ``{"untrusted_text": ".."}``."""

    said: JSONValue = None
    captures: List[NodeCapture] = Field(default_factory=list)


class NodeTool(BaseModel):
    name: str
    what: str = ""
    when: Optional[str] = None
    arguments: JSONDict = Field(default_factory=dict)
    context: Optional[JSONDict] = None


class NodeSetting(BaseModel):
    """What is set for an adapter at the node, by whomever. Of a secret it says only which address it is for."""

    name: str
    value: JSONDict = Field(default_factory=dict)
    secret_for: Optional[str] = None


class NodeUnit(BaseModel):
    """An adapter of the node."""

    id: str
    what: str = ""
    sends: str = ""
    kind: str
    digest: str
    recorded: bool = False
    on: bool = True
    tools: List[NodeTool] = Field(default_factory=list)
    settings: List[NodeSetting] = Field(default_factory=list)


class ModelText(BaseModel):
    """A text in a message."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    part: Literal["text"] = "text"
    text: str


class ModelPicture(BaseModel):
    """A picture in a message, by its bytes. The node fetches none from an address."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    part: Literal["picture"] = "picture"
    data: str = Field(..., pattern=r"^data:image/[^,]*;base64,")


class ModelMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["system", "user", "assistant"]
    content: Union[str, List[Union[ModelText, ModelPicture]]]


class ModelObject(BaseModel):
    """The JSON object an answer must be."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    name: str
    schema_text: str = Field(
        ..., alias="schema", description="As text: a model writes the members in the order it reads"
    )


class ModelForm(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    object: ModelObject


class ModelAsk(BaseModel):
    """The arguments of ``model.ask``: one exchange with one model of the owner's."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str = Field(..., description="The name it was told to the node by")
    messages: List[ModelMessage]
    form: ModelForm
    most_tokens: int
    temperature: float
    seed: Optional[int] = None


class OwnersModel(BaseModel):
    """A model the owner has set, as the node is told of it. Its key goes beside it, never in it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    address: str
    model: str
    speaks: Literal["openai", "anthropic"]
    object_by: Literal["json", "words", "function"] = "json"
    more: JSONDict = Field(default_factory=dict, description="Laid over the request; null takes a member away")
    wants_key: bool = True
    silence_s: Optional[int] = Field(None, gt=0, description="How long its service may send nothing at all")
    names_work: bool = Field(False, description="Its service is told which task a question is for, by a digest")


class ModelUsage(BaseModel):
    """Tokens, as the service counted them."""

    asked: int = 0
    answered: int = 0


class ModelSent(BaseModel):
    """What the service was told of these. None: nothing."""

    temperature: Optional[float] = None
    seed: Optional[int] = None


class ModelAnswer(BaseModel):
    """What ``model.ask`` says: the answer as it came. Whether it fits is the asker's to judge."""

    text: str
    object: Optional[str] = Field(None, description="The JSON object in it, as text")
    finish: Optional[str] = None
    served_as: str
    served_by: Optional[str] = None
    usage: ModelUsage = Field(default_factory=ModelUsage)
    sent: ModelSent = Field(default_factory=ModelSent)


__all__ = [
    "ModelAnswer",
    "ModelAsk",
    "ModelForm",
    "ModelMessage",
    "ModelObject",
    "ModelPicture",
    "ModelSent",
    "ModelText",
    "ModelUsage",
    "NodeAnswer",
    "NodeAsk",
    "NodeAsker",
    "NodeBytes",
    "NodeCall",
    "NodeCapture",
    "NodeRefusal",
    "NodeSetting",
    "NodeTool",
    "NodeUnit",
    "OwnersModel",
]
