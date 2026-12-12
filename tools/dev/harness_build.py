#!/usr/bin/env python3
"""The agent's build for a CIRISHarness platform leg (tools/qa_runner/harness_legs.yaml, one argv per platform).

    python3 tools/dev/harness_build.py desktop     # linux, macos, windows
    python3 tools/dev/harness_build.py android     # not yet: exits 3 with the reason

DESKTOP is what build.yml and five-platform-modular-qa.yml do today, as one script (the harness takes one argv per
platform, and runs it without a shell):

  1. the pinned `ciris-client` PLATFORM wheel downloaded (`requirements.txt` `ciris-client==`), and the CIRIS Desktop
     uber-jar lifted out of it into ciris_engine/desktop_app/ by tools/dev/vendor_desktop_jar.py, BEFORE the wheel
     is built (that is what setup.py packages and what desktop_launcher.py globs for);
  2. the agent wheel built (`python -m build --wheel`) and installed: the wheel, not the checkout, because
     `pip install .` exercises a source tree no user receives;
  3. the qa_runner's own client libraries (requests, httpx) installed for the suites.

THE VERSIONS THE RUN RESOLVED. The harness's `resolve` job writes every component's identity into
$HARNESS_COMPONENTS. A client or server other than the pin (a preview, a candidate) is refused here by name for now:
installing it over the pin is the next step (five-platform-modular-qa.yml's preview paths), and building the pin
while the record says a preview would be a run that tests something other than what it names.

Exit codes: 0 built, 1 a step failed (its output is above), 3 this platform is not built by this script yet.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS = ROOT / "requirements.txt"
DESKTOP_APP = ROOT / "ciris_engine" / "desktop_app"
NOT_YET = 3


class BuildFailed(RuntimeError):
    """A step did not do what it says; the message is the reason."""


def pinned(name: str, requirements: Path = REQUIREMENTS) -> str:
    """The exact version `requirements.txt` pins `name` to (`name==X.Y.Z`)."""
    pat = re.compile(rf"^{re.escape(name)}==([0-9][0-9A-Za-z.+-]*)", re.M)
    found = pat.findall(requirements.read_text(encoding="utf-8"))
    if len(found) != 1:
        raise BuildFailed(f"{requirements.name} pins {name} {len(found)} times ({found}); expected exactly one")
    return str(found[0])


def resolved_form(component: str, env: Optional[dict[str, str]] = None) -> str:
    """The form the run resolved `component` to (`pin`, `preview`, `candidate`, ...), or `pin` outside a run."""
    raw = (os.environ if env is None else env).get("HARNESS_COMPONENTS", "").strip()
    if not raw:
        return "pin"
    try:
        doc = json.loads(raw)
    except ValueError:
        raise BuildFailed("$HARNESS_COMPONENTS is not JSON") from None
    entry = doc.get(component) if isinstance(doc, dict) else None
    form = entry.get("form") if isinstance(entry, dict) else None
    return str(form or "pin")


def run(argv: List[str], cwd: Path = ROOT) -> None:
    print("+ " + " ".join(argv), flush=True)
    rc = subprocess.run(argv, cwd=str(cwd)).returncode
    if rc != 0:
        raise BuildFailed(f"exit {rc}: {' '.join(argv)}")


def build_desktop() -> str:
    for component in ("client", "server"):
        form = resolved_form(component)
        if form not in ("pin", "none"):
            raise BuildFailed(
                f"the run resolved {component} to form {form!r}; this build installs only the requirements.txt "
                f"pin so far (a {component} preview over the pin is the next step)"
            )
    py = sys.executable
    client_version = pinned("ciris-client")
    run([py, "-m", "pip", "install", "--quiet", "--upgrade", "pip", "build"])
    with tempfile.TemporaryDirectory(prefix="harness-clientwheel-") as tmp:
        run([py, "-m", "pip", "download", f"ciris-client=={client_version}", "--no-deps", "-d", tmp])
        run([py, str(ROOT / "tools" / "dev" / "vendor_desktop_jar.py"), tmp, str(DESKTOP_APP), client_version])
    dist = Path(tempfile.mkdtemp(prefix="harness-dist-"))
    try:
        run([py, "-m", "build", "--wheel", "--outdir", str(dist)])
        wheels = sorted(dist.glob("ciris_agent-*.whl"))
        if len(wheels) != 1:
            raise BuildFailed(f"the build left {len(wheels)} agent wheels in {dist}: {[w.name for w in wheels]}")
        run([py, "-m", "pip", "install", "--quiet", str(wheels[0])])
        built = wheels[0].name
    finally:
        shutil.rmtree(dist, ignore_errors=True)
    run([py, "-m", "pip", "install", "--quiet", "requests", "httpx"])
    jars = sorted(DESKTOP_APP.glob("CIRIS-*.jar"))
    if not jars:
        raise BuildFailed(f"no CIRIS-*.jar in {DESKTOP_APP} after vendoring")
    return f"{built} installed, with {jars[-1].name} (ciris-client {client_version})"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=["desktop", "android", "ios"])
    args = ap.parse_args(argv)
    if args.kind != "desktop":
        print(
            f"harness_build: {args.kind} is not built by this script yet (five-platform-modular-qa.yml still "
            "carries that build); the leg is not declared in tools/qa_runner/harness_legs.yaml",
            file=sys.stderr,
        )
        return NOT_YET
    try:
        print(f"harness_build: {build_desktop()}")
    except BuildFailed as e:
        print(f"::error::harness_build desktop: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
