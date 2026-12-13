#!/usr/bin/env python3
"""The agent's build for CIRISHarness: the manifest's `build.agent` (ciris-harness.json) runs this.

    python3 tools/dev/harness_build.py wheel       # the agent wheel, the desktop jar inside, in dist/
    python3 tools/dev/harness_build.py android     # the debug APK (the android leg's build line, on its runner)

WHEEL is what build.yml does for a desktop wheel, as one argv (the harness's build job runs `build.agent.cmd` without
a shell, at the checkout's root, and takes the one file `dist/*.whl` leaves):

  1. the pinned `ciris-client` PLATFORM wheel downloaded (`requirements.txt` `ciris-client==`), and the CIRIS Desktop
     uber-jar lifted out of it into ciris_engine/desktop_app/ by tools/dev/vendor_desktop_jar.py, BEFORE the wheel
     is built (that is what setup.py packages, and what tags the wheel for this platform);
  2. the agent wheel built (`python -m build --wheel --outdir dist`). The platform leg's host installs it
     (tools/qa_runner/harness_adapters.py `install`, from HARNESS_AGENT_WHEEL): the wheel, not the checkout,
     because `pip install .` exercises a source tree no user receives.

THE VERSIONS THE RUN RESOLVED. The harness's `resolve` job writes every component's identity into
$HARNESS_COMPONENTS. A client or server other than the pin (a preview, a candidate) is refused here by name for now:
building the pin while the record says a preview would be a run that tests something other than what it names.

ANDROID is the android leg's build line (tools/qa_runner/harness_legs.yaml), run on the leg's own runner after the
setup hook (.github/actions/harness-platform) fetched the pinned client .aar into apps/android/libs and linked the
Python 3.10 Chaquopy builds with: `./gradlew :android:assembleDebug` in apps/, the debug APK (ai.ciris.mobile.debug,
the build that honours the harness's debug.ciris.* properties) in apps/android/build/outputs/apk/debug/.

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
APPS = ROOT / "apps"
APK_DIR = APPS / "android" / "build" / "outputs" / "apk" / "debug"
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


def build_wheel(dist: Path = ROOT / "dist") -> str:
    for component in ("client", "server"):
        form = resolved_form(component)
        if form not in ("pin", "none"):
            raise BuildFailed(
                f"the run resolved {component} to form {form!r}; this build packages only the requirements.txt "
                f"pin so far (a {component} preview over the pin is the next step)"
            )
    py = sys.executable
    client_version = pinned("ciris-client")
    run([py, "-m", "pip", "install", "--quiet", "--upgrade", "pip", "build"])
    with tempfile.TemporaryDirectory(prefix="harness-clientwheel-") as tmp:
        run([py, "-m", "pip", "download", f"ciris-client=={client_version}", "--no-deps", "-d", tmp])
        run([py, str(ROOT / "tools" / "dev" / "vendor_desktop_jar.py"), tmp, str(DESKTOP_APP), client_version])
    jars = sorted(DESKTOP_APP.glob("CIRIS-*.jar"))
    if not jars:
        raise BuildFailed(f"no CIRIS-*.jar in {DESKTOP_APP} after vendoring")
    if dist.exists():
        shutil.rmtree(dist)
    run([py, "-m", "build", "--wheel", "--outdir", str(dist)])
    wheels = sorted(dist.glob("ciris_agent-*.whl"))
    if len(wheels) != 1:
        raise BuildFailed(f"the build left {len(wheels)} agent wheels in {dist}: {[w.name for w in wheels]}")
    return f"{wheels[0].name}, with {jars[-1].name} (ciris-client {client_version})"


def build_android() -> str:
    for component in ("client", "server"):
        form = resolved_form(component)
        if form not in ("pin", "none"):
            raise BuildFailed(f"the run resolved {component} to form {form!r}; the APK links only the pinned client")
    aars = sorted((APPS / "android" / "libs").glob("*.aar"))
    if not aars:
        raise BuildFailed("no client .aar in apps/android/libs (the setup hook runs "
                          "tools/fetch_client_artifacts.py --platform android)")
    run(["./gradlew", ":android:assembleDebug", "--no-daemon", "--stacktrace"], cwd=APPS)
    apks = sorted(APK_DIR.glob("*-debug.apk"))
    if len(apks) != 1:
        raise BuildFailed(f"the build left {len(apks)} debug APKs in {APK_DIR}: {[a.name for a in apks]}")
    return f"{apks[0].relative_to(ROOT)} ({apks[0].stat().st_size // (1 << 20)} MB), with {aars[-1].name}"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=["wheel", "android", "ios"])
    args = ap.parse_args(argv)
    if args.kind == "ios":
        print("harness_build: ios is built by the leg's setup hook (apps/ios/scripts/rebuild_and_deploy.sh), not "
              "by this script", file=sys.stderr)
        return NOT_YET
    try:
        print(f"harness_build: {build_wheel() if args.kind == 'wheel' else build_android()}")
    except BuildFailed as e:
        print(f"::error::harness_build {args.kind}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
