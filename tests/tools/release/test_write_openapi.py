"""The interface's description that goes with a release (CIRISAgent#1088, #880)."""

import json
from pathlib import Path

from ciris_engine.constants import CIRIS_VERSION
from tools.release.write_openapi import main


def test_it_names_the_release_and_what_that_serves(tmp_path: Path) -> None:
    target = tmp_path / "openapi.json"
    assert main(str(target)) == 0
    description = json.loads(target.read_text(encoding="utf-8"))
    assert description["info"]["version"] == CIRIS_VERSION, "it said 1.0.0 in every release"
    assert {"/v1/system/health", "/v1/system/runtime/state", "/v1/wa/deferrals"} <= set(description["paths"])
    assert "get" in description["paths"]["/v1/system/runtime/state"]
