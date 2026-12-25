"""Which LLM provider is asked first: what the person set, and their own before CIRIS's hosted AI where they set nothing.

The app files every provider somebody adds in Settings as "last resort" and offers no choice there. Up to 3.1.2 nothing
looked at that word: a home set up with the hosted AI sent most messages to the person's own provider, because it
answered faster. With the order followed, all of them would go to the hosted AI and cost credits. So until somebody
sets a rank by hand, their own comes first and the hosted AI stands by.
"""

import logging
from typing import Any, Dict, Optional

from ciris_engine.config.ciris_services import is_ciris_proxy_url
from ciris_engine.logic.registries.base import Priority, ServiceProvider, ServiceRegistry
from ciris_engine.schemas.runtime.enums import ServiceType

logger = logging.getLogger(__name__)

#: The ranks set by hand, by the provider's name. The settings file and the graph's list of providers hold no rank for
#: the main provider, the second one and the hosted AI, which a start builds.
ORDER_CONFIG_KEY = "llm_provider_order"


def is_hosted(provider: ServiceProvider[Any]) -> bool:
    """Is this CIRIS's hosted AI? By its address: "ciris_secondary" is the second provider from setup, whosever it is."""
    settings = getattr(provider.instance, "openai_config", None)
    return is_ciris_proxy_url(getattr(settings, "base_url", None) or "")


def _known_as(provider: ServiceProvider[Any]) -> str:
    """Its name in the list; the copies a provider shares its load with (CIRIS_LLM_REPLICAS) go by the original's."""
    return str((provider.metadata or {}).get("replica_of") or provider.name)


async def _set_by_hand(config_service: Any) -> Dict[str, Priority]:
    entry = await config_service.get_config(ORDER_CONFIG_KEY) if config_service else None
    ranks = (entry.value.dict_value if entry else None) or {}
    return {name: Priority[str(rank)] for name, rank in ranks.items() if str(rank) in Priority.__members__}


async def remember_rank(config_service: Any, name: str, rank: Optional[Priority]) -> None:
    """Keep the rank somebody set for a provider, so that the next start has it too; None once the provider is gone."""
    ranks = {known: priority.name for known, priority in (await _set_by_hand(config_service)).items() if known != name}
    if rank is not None:
        ranks[name] = rank.name
    await config_service.set_config(key=ORDER_CONFIG_KEY, value=ranks, updated_by="llm_provider_order")


async def put_in_order(registry: ServiceRegistry, config_service: Any) -> None:
    """Rank the registered providers. After a start has built them, and after each change of the list."""
    providers = list(registry._services.get(ServiceType.LLM, []))
    by_hand = await _set_by_hand(config_service)
    ranks = {_known_as(provider): by_hand.get(_known_as(provider), provider.priority) for provider in providers}
    hosted = {_known_as(provider) for provider in providers if is_hosted(provider)}
    own = ranks.keys() - hosted
    if hosted and own:
        for name in own - by_hand.keys():
            if ranks[name] is Priority.FALLBACK:
                ranks[name] = Priority.NORMAL
        stands_by = any(ranks[name] is not Priority.FALLBACK for name in own)
        for name in hosted - by_hand.keys():
            ranks[name] = Priority.FALLBACK if stands_by else Priority.NORMAL
    for provider in providers:
        if ranks[_known_as(provider)] is not provider.priority:
            registry.set_provider_priority(provider.name, ranks[_known_as(provider)], ServiceType.LLM)
