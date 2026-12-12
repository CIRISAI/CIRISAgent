"""Every name the conscience schema module exports exists.

The IRIS shards (#1406) removed the four consciences' result classes but left
their names in __all__, so `from ciris_engine.schemas.conscience.core import *`
raised AttributeError (SonarCloud BLOCKER on the PR).
"""

import importlib

import pytest


@pytest.mark.parametrize("module_name", ["ciris_engine.schemas.conscience.core"])
def test_every_exported_name_exists(module_name: str) -> None:
    module = importlib.import_module(module_name)
    missing = [name for name in module.__all__ if not hasattr(module, name)]
    assert missing == [], f"{module_name}.__all__ names {missing}, which the module does not define"
