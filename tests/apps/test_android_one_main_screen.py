"""Android has ONE main screen: every way of opening the app lands on the MainActivity that exists.

A second MainActivity on top of the first replays the startup sequence over a backend that is
already serving (about 10 s of "LOADING SERVICES 0 / 22"). On a phone on 3.0.8 the task held two:
one from the first start and one from a launcher tap whose intent did not match it. A tap on the
foreground-service notification did the same. The real-device check is two starts with different
intents leaving one ActivityRecord in the task; this pins the declaration that makes it so.
"""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "apps" / "android" / "src" / "main" / "AndroidManifest.xml"
KOTLIN = ROOT / "apps" / "android" / "src" / "main" / "kotlin" / "ai" / "ciris" / "mobile"
ANDROID = "{http://schemas.android.com/apk/res/android}"

#: Launch modes under which a start aimed at MainActivity, while it is on top, reuses it.
REUSING = {"singleTop", "singleTask", "singleInstance", "singleInstancePerTask"}


def _launch_mode(manifest_text: str) -> str:
    root = ET.fromstring(manifest_text)
    activities = [a for a in root.iter("activity") if a.get(f"{ANDROID}name") == ".MainActivity"]
    assert len(activities) == 1, "MainActivity must be declared exactly once"
    return activities[0].get(f"{ANDROID}launchMode", "standard")


def test_main_activity_is_reused_not_stacked() -> None:
    mode = _launch_mode(MANIFEST.read_text())
    assert mode in REUSING, (
        f"MainActivity launchMode is {mode!r}: a notification tap or a launcher tap with a different "
        "intent stacks a second main screen, which replays startup over a running backend"
    )


def test_the_check_sees_the_old_declaration() -> None:
    """The negative: the manifest as it shipped in 3.0.8 (no launchMode) is what this refuses."""
    old = re.sub(r'\s*android:launchMode="[^"]*"', "", MANIFEST.read_text(), count=1)
    assert _launch_mode(old) == "standard" and "standard" not in REUSING


def test_every_start_of_the_main_screen_in_our_code_is_covered() -> None:
    """Our own code starts MainActivity from the service notification and the sign-in callback.

    With the launch mode above none of them needs flags of its own; this lists them so a new start
    site is looked at when it is added (a start from a different TASK would need more than singleTop).
    """
    sites = sorted(
        f"{path.name}"
        for path in KOTLIN.rglob("*.kt")
        for line in path.read_text().splitlines()
        if re.search(r"Intent\([^)]*MainActivity::class\.java\)", line)
    )
    assert set(sites) <= {"PythonRuntimeService.kt", "OAuthCallbackActivity.kt", "NodeLifecycle.kt"}, sites
    assert sites, "no start site found: the pattern no longer matches the code"
