"""
Where a provider's key may be sent. The one place that answers it.

An OpenAI client that is given no address calls api.openai.com. So a provider this agent had no address for had its
key, and every request made with it, sent to OpenAI. The app offered four such providers (Mistral, Cohere, DeepSeek,
xAI) in every version up to 3.1.1: it has a list of its own, longer than ours, and sends no address for a provider it
takes to be known.

THE RULE. A key goes to the address the person typed, else to the address its provider publishes, else NOWHERE.
OpenAI's address is OpenAI's alone, and nobody's default: a provider without an address is refused, in words the
person can act on, before any request is made. So a provider this table does not know costs a sentence, not a key.
"""

from __future__ import annotations

from typing import Dict, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit


class NamedProvider(NamedTuple):
    """What is known about a provider a person can pick by name."""

    name: str
    #: Its OpenAI-compatible API.
    address: str
    #: How its keys begin, where no other provider's do.
    key_marks: Tuple[str, ...] = ()
    #: It has an SDK, which knows its own address. The address above is for a build without that SDK.
    own_sdk: bool = False
    #: It lists its models to anybody, so a list that came back proves nothing about the key.
    lists_without_a_key: bool = False


#: Each address is the one in the provider's own documentation, and answered a request with a made-up key on
#: 2026-12-24. MODEL_CAPABILITIES.json and PRICING_DATA.json name some of them too; a test keeps the three in step.
NAMED_PROVIDERS: Mapping[str, NamedProvider] = {
    "openai": NamedProvider("OpenAI", "https://api.openai.com/v1", ("sk-proj-", "sk-svcacct-", "sk-admin-")),
    "anthropic": NamedProvider("Anthropic", "https://api.anthropic.com/v1", ("sk-ant-",), own_sdk=True),
    "google": NamedProvider(
        "Google", "https://generativelanguage.googleapis.com/v1beta/openai", ("AIza",), own_sdk=True
    ),
    "openrouter": NamedProvider("OpenRouter", "https://openrouter.ai/api/v1", ("sk-or-",), lists_without_a_key=True),
    "groq": NamedProvider("Groq", "https://api.groq.com/openai/v1", ("gsk_",)),
    "together": NamedProvider("Together AI", "https://api.together.xyz/v1"),
    "deepinfra": NamedProvider("DeepInfra", "https://api.deepinfra.com/v1/openai"),
    "mistral": NamedProvider("Mistral", "https://api.mistral.ai/v1"),
    "cohere": NamedProvider("Cohere", "https://api.cohere.ai/compatibility/v1"),
    "deepseek": NamedProvider("DeepSeek", "https://api.deepseek.com"),
    "xai": NamedProvider("xAI", "https://api.x.ai/v1", ("xai-",)),
}

OPENAI_ADDRESS = NAMED_PROVIDERS["openai"].address

#: The model on the phone itself (ciris_adapters/mobile_local_llm). Not one of the named providers above: other servers
#: run at 127.0.0.1 too, and those may be given any key.
ON_DEVICE_PROVIDER = "mobile_local"
ON_DEVICE_ADDRESS = "http://127.0.0.1:8091/v1"

#: What LLM_PROVIDER holds once the person has removed their main provider (persistence/llm_providers.py). A start then
#: builds none, whichever other keys the settings still hold: a key left from an earlier provider must not become the
#: main one again by being found. "none" is setup's own word for it; with "ciris" the hosted AI, which stood in their
#: list beside the provider they removed, stays.
NO_PROVIDER = "none"
HOSTED_ONLY = "ciris"

_OTHER_SPELLINGS: Mapping[str, str] = {"claude": "anthropic", "gemini": "google"}


class NoProviderAddress(ValueError):
    """No address was typed for this provider and it publishes none we know, so its key is sent nowhere."""

    def __init__(self, provider_id: Optional[str]) -> None:
        self.provider_id = provider_key(provider_id)
        named = f" '{self.provider_id}'" if self.provider_id else ""
        super().__init__(
            f"No address is known for the provider{named}. Enter its address (base URL). Nothing was sent."
        )


def provider_key(provider_id: Optional[str]) -> str:
    """A provider id as the table spells it; "" when none is named."""
    lowered = (provider_id or "").strip().lower()
    return _OTHER_SPELLINGS.get(lowered, lowered)


def has_own_sdk(provider_id: Optional[str]) -> bool:
    """Is this provider reached through an SDK of its own, with a key variable of its own (Anthropic, Google)?"""
    known = NAMED_PROVIDERS.get(provider_key(provider_id))
    return known is not None and known.own_sdk


def address_for(provider_id: Optional[str], typed: Optional[str] = None) -> str:
    """The address this provider's key may be sent to.

    Raises:
        NoProviderAddress: none was typed and none is known. Callers refuse; there is no address to fall back to.
    """
    address = (typed or "").strip()
    if address:
        return address
    provider = provider_key(provider_id)
    if provider == ON_DEVICE_PROVIDER:
        return ON_DEVICE_ADDRESS
    if provider not in NAMED_PROVIDERS:
        raise NoProviderAddress(provider)
    return NAMED_PROVIDERS[provider].address


def host_of(address: Optional[str]) -> str:
    """The host of an address, lower case; "" when there is none, or none that can be read."""
    text = (address or "").strip()
    try:
        return (urlsplit(text if "://" in text else f"//{text}").hostname or "").lower()
    except ValueError:  # a typed address may be anything, "http://[::1" too
        return ""


def provider_at(address: Optional[str]) -> Optional[str]:
    """The named provider whose own host this address is, or None: a gateway, a server of the person's, a proxy."""
    host = host_of(address)
    return next((provider for provider, known in NAMED_PROVIDERS.items() if host_of(known.address) == host), None)


class KeyOwners:
    """Which provider a key is known to belong to, so that it is not sent to another one.

    The app keeps a typed key when the person picks another provider, and asks for that provider's models by itself
    0.6 s later: the second provider was handed the first one's key without anybody asking for it.

    Two things prove whose a key is: its mark, and its provider having answered it in this process. What this home is
    set up with proves nothing: a key carried over by the app may have been saved under the wrong name, and the right
    provider must not be refused for it. A key nobody has answered may be tried anywhere: the person may only have
    picked the wrong provider first. At an address that is no named provider's own, any key may be right.

    Held in memory only, and never logged.
    """

    def __init__(self) -> None:
        self._accepted: Dict[str, str] = {}

    def accepted(self, address: Optional[str], key: Optional[str]) -> None:
        """Whoever is at this address has just answered the key as one of its own."""
        provider = provider_at(address)
        if key and provider:
            self._accepted[key] = provider

    def listed(self, address: Optional[str], key: Optional[str]) -> None:
        """It has listed its models for this key: an answer too, unless it lists them to anybody."""
        provider = provider_at(address)
        if provider and not NAMED_PROVIDERS[provider].lists_without_a_key:
            self.accepted(address, key)

    def refusal(self, address: Optional[str], key: Optional[str]) -> Optional[str]:
        """Why this key is not sent to this address, in a sentence for the person. None: it may be sent."""
        provider = provider_at(address)
        if not key or provider is None:
            return None
        marked = (owner for owner, known in NAMED_PROVIDERS.items() if key.startswith(known.key_marks))
        owner = next(marked, None) or self._accepted.get(key)
        if owner is None or owner == provider:
            return None
        return (
            f"This key belongs to {NAMED_PROVIDERS[owner].name}, so it was not sent to "
            f"{NAMED_PROVIDERS[provider].name}. Enter your {NAMED_PROVIDERS[provider].name} key."
        )


#: One for the process: setup, Settings and the running assistant learn from each other whose a key is.
KEY_OWNERS = KeyOwners()
