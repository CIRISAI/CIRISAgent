"""The agent writes its own key record when its engine starts; a failure is an error, never silence."""

import logging
from typing import Any

import pytest

from ciris_engine.logic.persistence.db import core


class _Engine:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list = []

    def register_self_federation_key(self, identity_type: str) -> str:
        self.calls.append(identity_type)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return str(self.outcome)


def test_the_record_is_written_with_identity_agent(caplog: pytest.LogCaptureFixture) -> None:
    engine = _Engine("urn:ietf:params:oauth:ckt:sha-256:abc")
    with caplog.at_level(logging.INFO, logger=core.logger.name):
        core._register_agent_key(engine)
    assert engine.calls == ["agent"]
    assert any("agent key record in place: urn:ietf" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "failure",
    [
        TypeError("register_self_federation_key() missing 1 required positional argument: 'identity_ref'"),
        ValueError("composite_signing_unavailable: no ML-DSA-65 half"),
        RuntimeError("store closed"),
    ],
)
def test_every_failure_is_logged_as_an_error_and_never_raised(failure: Exception, caplog: pytest.LogCaptureFixture) -> None:
    """A TypeError used to be read as "an older engine" and logged at DEBUG: the agent then ran with every
    signature reading verify_unknown_key and nothing said why. There is no older engine on 3.0."""
    with caplog.at_level(logging.DEBUG, logger=core.logger.name):
        core._register_agent_key(_Engine(failure))
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "was NOT written" in errors[0].getMessage() and type(failure).__name__ in errors[0].getMessage()


def test_an_engine_without_the_call_is_an_error_too(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=core.logger.name):
        core._register_agent_key(object())
    assert [r.levelno for r in caplog.records if "AGENT-KEY" in r.getMessage()] == [logging.ERROR]
