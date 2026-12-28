"""A home whose agent and server can be changed between two starts."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Optional, Tuple

from tools.qa_runner.two_places import REPO, Place

#: Where the libraries of the agent are.
SITE = os.environ.get("SITE", "")


class Versioned(Place):
    """A home whose agent and server can be changed between two starts."""

    version: Tuple[Path, str] = (Path("."), "")

    def start(self, root: Optional[Path] = None, python: str = sys.executable) -> None:  # noqa: ARG002
        """As in `Place`, but each home has a working folder of its own, the same one for every version: the key of the
        secrets lies in there (`.ciris_keys`), as on a person's computer."""
        agent, server = self.version
        self.runs += 1
        self.token = ""
        works_in = self.dir / "works-in"
        works_in.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.update(
            HOME=str(self.dir),
            CIRIS_HOME=str(self.home),
            CIRIS_LOG_DIR=str(self.dir / "logs"),
            CIRIS_TESTING_MODE="true",
            CIRIS_API_RATE_LIMIT_ENABLED="false",
            CIRIS_DISABLE_TASK_APPEND="1",
            CIRIS_TRACE_RUN_KIND="qa",
            PYTHONUNBUFFERED="1",
            PYTHONFAULTHANDLER="1",
            PLACE_LISTEN=f"{self.address}:4242",
            PLACE_DIALS=self.dials,
            PYTHONPATH=f"{server}:{SITE}",
        )
        for name in ("CIRIS_CONFIGURED", "CIRIS_DATA_DIR", "CIRIS_DB_URL"):
            env.pop(name, None)
        env.update(self.also)
        starter = [python, str(REPO / "tools/qa_runner/two_places_agent.py"), str(agent / "main.py")]
        with open(self.output, "wb") as output:
            self.process = subprocess.Popen(
                ["ip", "netns", "exec", self.network, *starter, "--adapter", "api", "--mock-llm", "--port", "8080"],
                env=env,
                cwd=works_in,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
