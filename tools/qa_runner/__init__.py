"""
QA Runner - Modular Quality Assurance Testing Framework.

A comprehensive QA testing framework for running integration tests
against the CIRIS API and various adapters.

The package's names are resolved LAZILY (PEP 562). Importing a light submodule
must not import the runner and its dependencies: CIRISHarness's `resolve` job
imports `tools.qa_runner.harness_adapters` (the manifest's `adapters`) in an
environment that holds only the harness and PyYAML, where an eager
`from .runner import QARunner` here would fail on the runner's dependencies.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import QAConfig, QAModule
    from .runner import QARunner

__all__ = ["QARunner", "QAConfig", "QAModule"]


def __getattr__(name: str) -> Any:
    if name == "QARunner":
        from .runner import QARunner

        return QARunner
    if name in ("QAConfig", "QAModule"):
        from . import config

        return getattr(config, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
