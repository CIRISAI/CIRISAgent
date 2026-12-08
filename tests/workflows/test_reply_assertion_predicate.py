"""What counts as "the agent replied" — the rule that decides five platforms.

Every case below is a way this assertion has already gone green, or would have,
while the product was silent or broken. A gate is only worth having if it can
fail, and a predicate that accepts an error message is worse than no predicate:
it reports success at the exact moment the product stops working.
"""

from __future__ import annotations

import pytest

from tools.qa_runner.modules.web_ui.__main__ import _is_new_agent_reply

SENT = "Hello, can you hear me?"
REPLY = "Hello! Yes, I can hear you. How can I assist you today?"


def _msg(**kw):
    base = {"id": "m-new", "message_type": "agent", "content": REPLY}
    base.update(kw)
    return base


def test_a_new_agent_row_is_a_reply() -> None:
    assert _is_new_agent_reply(_msg(), set(), SENT)


def test_an_error_row_is_not_a_reply() -> None:
    """THE ONE THAT MATTERED MOST.

    routes/agent.py sets `is_agent = True` for message_type "system" AND "error"
    deliberately, so the agent does not re-observe its own notifications. The
    first version of this assertion keyed on `is_agent`, so the error text
    emitted when processing FAILED counted as proof that it had succeeded — the
    gate going green precisely when the product broke.
    """
    assert not _is_new_agent_reply(_msg(message_type="error"), set(), SENT)


def test_a_system_notification_is_not_a_reply() -> None:
    assert not _is_new_agent_reply(_msg(message_type="system"), set(), SENT)


def test_a_row_from_an_earlier_interaction_is_not_a_reply() -> None:
    """Without a pre-send baseline, "an agent row exists" is trivially true.

    Any prior conversation in the same channel satisfies it, so the gate would
    pass on a send that produced nothing at all.
    """
    assert not _is_new_agent_reply(_msg(id="m-old"), {"m-old"}, SENT)


def test_our_own_echo_is_not_a_reply() -> None:
    assert not _is_new_agent_reply(_msg(content=SENT), set(), SENT)


@pytest.mark.parametrize("content", ["", "   ", None])
def test_an_empty_row_is_not_a_reply(content) -> None:
    assert not _is_new_agent_reply(_msg(content=content), set(), SENT)


def test_a_user_row_is_not_a_reply() -> None:
    assert not _is_new_agent_reply(_msg(message_type="user", content="something else"), set(), SENT)


def test_the_predicate_does_not_key_on_is_agent() -> None:
    """Pin the distinction itself, not just its consequences.

    An error row carries is_agent=True and message_type="error". If someone
    later "simplifies" this back to `is_agent`, this row starts passing and the
    hole reopens silently — so assert the exact shape that would reopen it.
    """
    error_row = _msg(message_type="error", content="I encountered an issue processing your request.")
    error_row["is_agent"] = True
    assert not _is_new_agent_reply(error_row, set(), SENT)


def test_the_history_check_follows_the_configured_backend_port() -> None:
    """`--port 9000` must not leave the assertion talking to 8080.

    Everything else honours --port: the adb forward, the health probe, the app's
    own backend. A hardcoded 8080 here meant the UI could send successfully to
    the configured port while the reply assertion logged into a closed one — or
    worse, an unrelated server that answers, so the check would report on a
    conversation that was never had.
    """
    import argparse

    from tools.qa_runner.modules.web_ui.__main__ import _apply_platform_defaults

    args = argparse.Namespace(
        command="desktop-chat", platform="desktop", port=9000, api_port=None,
        desktop_port=8091, android=False, ios=False, ios_physical=False,
    )
    _apply_platform_defaults(args)
    assert args.api_port == 9000, "the reply assertion would query the wrong backend"


def test_the_port_default_is_unchanged_when_not_given() -> None:
    import argparse

    from tools.qa_runner.modules.web_ui.__main__ import _apply_platform_defaults

    args = argparse.Namespace(
        command="desktop-chat", platform="desktop", port=8080, api_port=None,
        desktop_port=8091, android=False, ios=False, ios_physical=False,
    )
    _apply_platform_defaults(args)
    assert args.api_port == 8080


def test_the_apk_is_built_and_found_in_the_same_tree() -> None:
    """Builder and finder must agree on where the Android app comes from.

    They did not: the finder pointed at apps/android/build/... while the builder
    ran gradle in `client/`, a directory this repo does not contain — so on a
    runner with a booted emulator the bring-up died with FileNotFoundError. And
    the finder looked for `androidApp-debug.apk`, the pre-migration module name,
    while gradle emits `android-debug.apk`.
    """
    from tools.qa_runner.modules.web_ui.__main__ import _apps_root

    apps = _apps_root()
    assert apps.name == "apps", "the app shells live in apps/, not client/"
    assert (apps / "settings.gradle.kts").exists()
    assert (apps / "gradlew").exists(), "no gradle wrapper in the build root"


def test_the_apk_finder_globs_rather_than_hardcoding_a_name() -> None:
    import inspect

    from tools.qa_runner.modules.web_ui import __main__ as m

    src = inspect.getsource(m._find_debug_apk)
    assert "glob" in src
    assert "androidApp-debug.apk" not in src, "that module name predates apps/settings.gradle.kts"


def test_a_rate_limit_error_is_still_not_a_reply() -> None:
    """The retry must not soften what counts as an answer.

    A provider rate-limit row is an error row, and the gate now resends once when
    it sees one. That resend is about WHOSE fault the failure is — it must not
    make the error itself acceptable, or a permanently rate-limited key would
    report green.
    """
    from tools.qa_runner.modules.web_ui.__main__ import _is_new_agent_reply

    row = _msg(
        message_type="error",
        content="Rate limited by openai_compatible_primary. Retrying in 6.7s...",
    )
    assert not _is_new_agent_reply(row, set(), SENT)


def test_the_retry_is_bounded_and_narrow() -> None:
    """One resend, and only for rate limiting.

    A silent agent (no new rows) and a real DMA error (no rate-limit text) must
    still fail on the first deadline — otherwise the gate spends twice as long
    to reach the same verdict, and a genuine regression gets a second chance to
    look intermittent.
    """
    import inspect

    from tools.qa_runner.modules.web_ui import __main__ as m

    src = inspect.getsource(m.DesktopAppTestRunner.test_chat_flow)
    assert '"rate limit" in (m.get("content") or "").lower()' in src, "the retry is not gated on rate limiting"
    assert src.count("await _poll_for_reply()") == 2, "exactly two polls: the attempt and one resend"


def test_no_nested_function_rebinds_a_variable_it_only_meant_to_mutate() -> None:
    """The bug class my other tests could not see.

    `baseline_ids |= {...}` inside a nested function is an ASSIGNMENT, so Python
    binds the name locally and the enclosing one becomes unreachable:

        cannot access free variable 'baseline_ids' where it is not associated
        with a value in enclosing scope

    That failed a Windows platform at runtime while every test here passed,
    because they all read the SOURCE and never executed it. This walks the AST
    instead: any augmented assignment inside a nested function, to a name the
    outer function owns and that is not declared `nonlocal`, is the same trap.
    """
    import ast
    import inspect
    import textwrap

    from tools.qa_runner.modules.web_ui import __main__ as m

    tree = ast.parse(textwrap.dedent(inspect.getsource(m.DesktopAppTestRunner.test_chat_flow)))
    outer = tree.body[0]
    outer_names = {
        t.id
        for node in ast.walk(outer)
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name)
    }

    offenders = []
    for node in ast.walk(outer):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node is outer:
            continue
        declared = {n for d in ast.walk(node) if isinstance(d, ast.Nonlocal) for n in d.names}
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.AugAssign)
                and isinstance(inner.target, ast.Name)
                and inner.target.id in outer_names
                and inner.target.id not in declared
            ):
                offenders.append(f"{node.name}: {inner.target.id} {type(inner.op).__name__}")

    assert not offenders, (
        "augmented assignment to an enclosing-scope name inside a nested function — "
        f"use .update()/.append() or declare nonlocal: {offenders}"
    )


def test_no_input_or_click_failure_is_swallowed() -> None:
    """A driving call that fails must reach the runner, not a bare except.

    `input_text` RAISES on `success: false` rather than returning False, so the
    `if not await ...` guards at the call sites are belt-and-braces and the real
    contract is the exception. That contract only became load-bearing on mobile
    with ciris-client 0.5.199: before it, Android and iOS `handleInput` returned
    `success: true` whether or not a field was listening, so a setup step could
    go green having entered nothing — the same vacuous pass as an error row
    counting as a reply. Now that the client tells the truth, a broad `except`
    around a driving call would put the hole straight back.
    """
    import ast
    import inspect

    from tools.qa_runner.modules.web_ui import __main__ as m

    src = inspect.getsource(m)
    tree = ast.parse(src)

    def drives(node) -> str | None:
        for n in ast.walk(node):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                if n.func.attr in ("input_text", "click"):
                    return n.func.attr
        return None

    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        driven = drives(node)
        if not driven:
            continue
        for h in node.handlers:
            broad = h.type is None or (isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException"))
            if broad and not any(isinstance(x, ast.Raise) for x in ast.walk(h)):
                offenders.append(f"line {node.lineno}: {driven}() failure swallowed")

    assert not offenders, (
        "a failed input/click must propagate — catching it broadly restores the "
        f"silent-success bug ciris-client 0.5.199 fixed: {offenders}"
    )


@pytest.mark.parametrize(
    "text",
    [
        # Android leg of run 48164574143: the task FAILED, the agent posted this as message_type "agent",
        # and the gate printed "Agent replied after 58.1s" and passed.
        "I encountered an issue processing your request. Please try again.",
    ],
)
def test_the_task_failed_notice_is_not_a_reply(text: str) -> None:
    assert not _is_new_agent_reply(_msg(content=text), set(), SENT)


def test_every_locales_task_failed_notices_are_not_replies() -> None:
    """Every agent.error_* string in every locale: a failure in Amharic is still a failure."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "ciris_engine" / "data" / "localized"
    checked = 0
    for f in sorted(root.glob("*.json")):
        agent = json.loads(f.read_text(encoding="utf-8")).get("agent", {})
        for key, text in agent.items():
            if key.startswith("error_") and isinstance(text, str) and text.strip():
                assert not _is_new_agent_reply(_msg(content=text), set(), SENT), f"{f.stem} agent.{key}"
                checked += 1
    assert checked >= 29 * 2, f"only {checked} notices found: the locale files moved?"
