"""Every registered service must be health-checkable.

`check_provider_health` is tri-state: True healthy, False unhealthy, **None
unknown** — the provider exposes no `is_healthy()` and cannot be asked. Unknown
deliberately counts as NOT healthy (#943), because the aggregate test is
`healthy == total` and an unaskable provider counted as healthy is one that can
help manufacture a 100% score.

That default is right, and it makes a missing method expensive. Four adapter
services had none (three are still in the tree; the fourth was the wallet
adapter's tool service):

    AccordMetricsService    registered for wise_authority
    CIRISHostedToolService  registered for tool
    CIRISVerifyService      registered for tool

so a fully working Android agent sat at 15/19 healthy services — 0.789, just
under the 0.8 threshold — and reported overall status **critical**, with
`cognitive_state=work`, while answering messages and sealing traces. Nothing was
wrong with it. Four methods were missing.

The health check's own warning always said the fix: "have X inherit base_service
(or implement is_healthy()), or stop registering it as a Y provider." This test
makes the next omission fail here instead of showing up as an unexplained
"critical" in production.
"""

from __future__ import annotations

import importlib
import inspect

import pytest

# Adapter services registered into the service registry. A new registered
# adapter service belongs in this list.
REGISTERED_ADAPTER_SERVICES = [
    ("ciris_adapters.ciris_accord_metrics.services", "AccordMetricsService"),
    ("ciris_adapters.ciris_hosted_tools.services", "CIRISHostedToolService"),
    ("ciris_adapters.ciris_verify.service", "CIRISVerifyService"),
    ("ciris_adapters.home_assistant.communication_service", "HACommunicationService"),
    ("ciris_adapters.home_assistant.tool_service", "HAToolService"),
    ("ciris_adapters.navigation.service", "NavigationToolService"),
    ("ciris_adapters.weather.service", "WeatherToolService"),
    ("ciris_adapters.web_search.service", "WebToolService"),
]


def _load(module_path: str, class_name: str) -> type:
    return getattr(importlib.import_module(module_path), class_name)


@pytest.mark.parametrize("module_path,class_name", REGISTERED_ADAPTER_SERVICES)
def test_service_exposes_is_healthy(module_path: str, class_name: str) -> None:
    """The exact `hasattr` probe check_provider_health performs."""
    cls = _load(module_path, class_name)
    assert hasattr(cls, "is_healthy"), (
        f"{class_name} is registered but exposes no is_healthy(), so it is counted as "
        f"NOT healthy on every poll and permanently drags its service group toward "
        f"degraded — this is what reported 'critical' on a working agent"
    )


@pytest.mark.parametrize("module_path,class_name", REGISTERED_ADAPTER_SERVICES)
def test_is_healthy_returns_a_bool_not_a_coroutine_of_none(module_path: str, class_name: str) -> None:
    """Signature conformance: awaited or not, the answer must be a real bool."""
    cls = _load(module_path, class_name)
    fn = cls.is_healthy
    assert callable(fn)
    sig = inspect.signature(fn)
    assert list(sig.parameters)[:1] == ["self"], f"{class_name}.is_healthy must be a method"
    ret = sig.return_annotation
    assert ret in (
        bool,
        "bool",
        inspect.Signature.empty,
    ), f"{class_name}.is_healthy should return bool, annotated {ret!r}"


@pytest.mark.parametrize("module_path,class_name", REGISTERED_ADAPTER_SERVICES)
def test_is_healthy_reports_state_rather_than_a_constant(module_path: str, class_name: str) -> None:
    """A method that always returns True is the unaskable case with extra steps.

    The point of asking is to get an answer that can be no. Reading the source is
    crude but catches the obvious regression — someone silencing this test with
    `return True`.
    """
    cls = _load(module_path, class_name)
    body = inspect.getsource(cls.is_healthy)
    # Strip the docstring so prose mentioning "True" doesn't count.
    doc = inspect.getdoc(cls.is_healthy) or ""
    code = body.replace(doc, "")
    assert "return True" not in code, (
        f"{class_name}.is_healthy returns a constant True — it can never report a "
        f"problem, which is indistinguishable from having no method at all"
    )


@pytest.mark.asyncio
async def test_an_unstarted_service_reports_unhealthy() -> None:
    """End to end on the one with the clearest lifecycle."""
    from ciris_adapters.ciris_verify.service import CIRISVerifyService

    svc = CIRISVerifyService.__new__(CIRISVerifyService)
    svc._initialized = False
    svc._client = None
    assert await svc.is_healthy() is False

    svc._initialized = True
    assert await svc.is_healthy() is False, "initialized with no client is not healthy"

    svc._client = object()
    assert await svc.is_healthy() is True


# ── the sweep: what is REGISTERED, read from the adapters themselves ────────
#
# The list above is kept by hand, and that is how the Home Assistant adapter's two services went missing from
# it: a phone with Home Assistant set up logged "PROVIDER CANNOT BE HEALTH-CHECKED AND NEVER WILL BE" for
# HACommunicationService and HAToolService (3.0.9). This reads every `AdapterServiceRegistration(provider=...)`
# in ciris_adapters/ and asks the class behind it the same `hasattr` question the health check asks.

# Registered today with no is_healthy(). Each is counted NOT healthy whenever its adapter is loaded. The list may
# only shrink: a class that gains the method must leave it, and a new registered class may not join it.
KNOWN_UNHEALTHCHECKABLE = frozenset(
    """
    A2AService AppleNotesToolService AppleRemindersToolService BearNotesToolService BirdToolService
    BlogwatcherToolService BlucliToolService BluebubblesToolService CamsnapToolService CodingAgentToolService
    EightctlToolService GeminiToolService GifgrepToolService GithubToolService GogToolService GoplacesToolService
    HimalayaToolService ImsgToolService LocalPlacesToolService McporterToolService ModelUsageToolService
    NanoBananaProToolService NanoPdfToolService NotionToolService ObsidianToolService
    OnepasswordToolService OpenaiImageGenToolService OpenaiWhisperApiToolService OpenaiWhisperToolService
    OpenhueToolService OracleToolService OrdercliToolService PeekabooToolService SagToolService
    SampleCommunicationService SampleToolService SampleWisdomService SessionLogsToolService
    SherpaOnnxTtsToolService SkillCreatorToolService SlackToolService SongseeToolService SonoscliToolService
    SpotifyPlayerToolService SummarizeToolService ThingsMacToolService TmuxToolService TrelloToolService
    VideoFramesToolService VoiceCallToolService WacliToolService
    """.split()
)


def _registered_provider_classes() -> dict[str, type]:
    """{class name: class} for every provider an adapter in ciris_adapters/ hands to the service registry."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    found: dict[str, type] = {}
    unresolved: list[str] = []
    for path in sorted((root / "ciris_adapters").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "AdapterServiceRegistration(" not in source:
            continue
        tree = ast.parse(source)
        providers = {
            ast.unparse(kw.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("AdapterServiceRegistration")
            for kw in node.keywords
            if kw.arg == "provider"
        }
        # `self.tool_service = SomeToolService(...)`: the class behind each registered attribute.
        built: dict[str, set[str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if isinstance(value, ast.Call) and ast.unparse(target) in providers:
                built.setdefault(ast.unparse(target), set()).add(ast.unparse(value.func))
        module_name = ".".join(path.relative_to(root).with_suffix("").parts)
        module = importlib.import_module(module_name)
        for provider in sorted(providers):
            classes = [getattr(module, name, None) for name in sorted(built.get(provider, ()))]
            if not classes or not all(inspect.isclass(cls) for cls in classes):
                unresolved.append(f"{module_name}: provider={provider}")
            for cls in classes:
                if inspect.isclass(cls):
                    found[cls.__name__] = cls
    assert not unresolved, f"could not tell which class is registered, so the sweep cannot vouch for it: {unresolved}"
    return found


def test_the_sweep_sees_the_adapters() -> None:
    """The sweep is not vacuous: it finds the services the hand-kept list names, the two this fixed included."""
    found = _registered_provider_classes()
    assert len(found) >= 60, f"only {len(found)} registered provider classes found: the sweep has gone blind"
    for _, name in REGISTERED_ADAPTER_SERVICES:
        assert name in found, f"{name} is registered by its adapter and the sweep did not find it"


def test_the_sweep_question_answers_no_for_a_class_without_the_method() -> None:
    """The negative: a known-unaskable class really is unaskable, so the sweep can tell the two apart."""
    found = _registered_provider_classes()
    assert not hasattr(found["SampleToolService"], "is_healthy")
    assert hasattr(found["HAToolService"], "is_healthy")


def test_no_registered_adapter_service_is_newly_unhealthcheckable() -> None:
    found = _registered_provider_classes()
    unaskable = {name for name, cls in found.items() if not hasattr(cls, "is_healthy")}
    new = sorted(unaskable - KNOWN_UNHEALTHCHECKABLE)
    assert not new, (
        f"{new} are registered with the service registry and expose no is_healthy(): each is counted NOT healthy "
        "on every poll (#943). Implement is_healthy() so it reports the service's real precondition."
    )
    stale = sorted(KNOWN_UNHEALTHCHECKABLE - unaskable)
    assert not stale, (
        f"KNOWN_UNHEALTHCHECKABLE is out of date: {stale} now have is_healthy() or are no longer registered. "
        "Remove them, so the list only ever shrinks."
    )
