#!/usr/bin/env python3
"""The signed Android app from this checkout, in one command, ready to upload to Google Play.

    tools/build_release_aab.sh              look, fetch, build, verify
    tools/build_release_aab.sh --check      only look whether everything is here
    tools/build_release_aab.sh --apk        the .apk for the website as well, from the same build
    tools/build_release_aab.sh --without-push   an app that cannot be woken while it is closed (it says so itself)

It looks for everything it needs before it builds anything, says all that is missing at once, and what to do about each.
That includes the signing key: its password has to open it, and it has to be the key Google knows for this app. And the
publisher's settings for Google's push service (a google-services.json, never in the repository): without them the app
is not woken for a call or a message while it is closed, so a store build without them has to be asked for. At the end
it reads the finished file again: whose signature it carries, its version and build number, and what is inside.

The files are put into dist/android/. Of builds with the same build number Google takes one, and never a second.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
APPS = ROOT / "apps"
ANDROID = APPS / "android"
BUILD_GRADLE = ANDROID / "build.gradle"
WHEELS = ANDROID / "wheels"
OUTPUTS = ANDROID / "build" / "outputs"
#: Where apps/android/build.gradle reads the publisher's settings for Google's push service, if the file is there.
PUSH_SETTINGS = ANDROID / "google-services.json"

#: The certificate Google Play knows for ai.ciris.mobile. It is in every app we have published, so it is no secret.
SIGNER = "cb47948236f92f989e273cbe3b42c48e82016266dbf8e489886c28f8a7b2aebc"
PACKAGE = "ai.ciris.mobile"
CLIENT_REPO = "CIRISAI/CIRISClient"
#: The kinds of processor the app is for, and how a library for each begins (ELF e_machine).
PROCESSORS = {"arm64-v8a": 183, "armeabi-v7a": 40, "x86_64": 62}
FREE_GB = 12
#: The one the Android Gradle plugin of apps/build.gradle.kts asks for. Without it the libraries are packed as they are, and
#: Google gets no symbols for crashes in them; Gradle says so in one line among thousands and goes on.
NDK = "27.0.12077973"

_PASSWORD_VARIABLE = "CIRIS_ANDROID_RELEASE_PASSWORD_FOR_KEYTOOL"


class Push(NamedTuple):
    """The publisher's settings for Google's push service: where the file lies, and what of it is looked for again."""

    file: Path
    app_id: str
    project: str


class Missing(NamedTuple):
    """Something the build needs and doesn't have, and what to do about it."""

    what: str
    then: str


class Pins(NamedTuple):
    version: str
    code: str
    sdk: str
    server: str
    client: str


class Tools(NamedTuple):
    java: Path
    python: Path
    sdk: Path


# ---------------------------------------------------------------------------------------------- what this checkout says


def read_pins(root: Path = ROOT) -> Pins:
    gradle = (root / "apps" / "android" / "build.gradle").read_text(encoding="utf-8")
    requirements = (root / "requirements.txt").read_text(encoding="utf-8")

    def one(pattern: str, text: str, what: str) -> str:
        found = re.search(pattern, text, re.M)
        if found is None:
            raise SystemExit(f"{what} is not to be found in this checkout")
        return found.group(1)

    return Pins(
        version=one(r'^\s*versionName "([^"]+)"', gradle, "versionName"),
        code=one(r"^\s*versionCode (\d+)", gradle, "versionCode"),
        sdk=one(r"^\s*compileSdk (\d+)", gradle, "compileSdk"),
        server=one(r"^ciris-server==([0-9.]+)", requirements, "the pin of ciris-server"),
        client=one(r"^ciris-client==([0-9.]+)", requirements, "the pin of ciris-client"),
    )


def _run(*command: str, env: Optional[Dict[str, str]] = None, cwd: Path = ROOT) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(command, capture_output=True, text=True, check=False, env=env, cwd=cwd)


def checkout_state(pins: Pins) -> Tuple[str, List[str], List[str]]:
    """The commit, the tracked files that are changed, and what is worth saying about it."""
    commit = _run("git", "log", "-1", "--format=%h %s").stdout.strip()
    changed = [line[3:] for line in _run("git", "status", "--porcelain", "-uno").stdout.splitlines()]
    tags = _run("git", "tag", "--points-at", "HEAD").stdout.split()
    remarks = []
    if f"v{pins.version}-stable" not in tags:
        remarks.append(f"this is not the commit tagged v{pins.version}-stable: right for a try, not for an upload")
    return commit, changed, remarks


# ------------------------------------------------------------------------------------------------ what has to be there


def find_java() -> Optional[Path]:
    """The home of a Java 17: JAVA_HOME if it is one, else where the systems put it."""
    homes = [Path(os.environ["JAVA_HOME"])] if os.environ.get("JAVA_HOME") else []
    if sys.platform == "darwin":
        told = _run("/usr/libexec/java_home", "-v", "17") if Path("/usr/libexec/java_home").exists() else None
        homes += [Path(told.stdout.strip())] if told is not None and told.returncode == 0 else []
        homes += [Path("/opt/homebrew/opt/openjdk@17"), Path("/usr/local/opt/openjdk@17")]
    homes += sorted(Path("/usr/lib/jvm").glob("*17*")) if Path("/usr/lib/jvm").is_dir() else []
    on_path = shutil.which("javac")
    homes += [Path(on_path).resolve().parent.parent] if on_path else []
    for home in homes:
        if (home / "bin" / "javac").exists() and re.search(
            r"\b17[.\s]", _run(str(home / "bin" / "javac"), "-version").stdout + " "
        ):
            return home
    return None


def find_python() -> Optional[Path]:
    """Python 3.10, which the app's own Python is prepared with (Chaquopy)."""
    named = os.environ.get("CIRIS_BUILD_PYTHON")
    for place in (named, "/usr/bin/python3.10", shutil.which("python3.10")):
        if place and _run(place, "-c", "import sys; print(sys.version_info[:2])").stdout.strip() == "(3, 10)":
            return Path(place)
    return None


def find_sdk() -> Optional[Path]:
    places = [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT")]
    local = APPS / "local.properties"
    if local.is_file():
        named = re.search(r"^sdk\.dir=(.+)$", local.read_text(encoding="utf-8"), re.M)
        places.append(named.group(1).strip() if named else None)
    places += [str(Path.home() / "Android" / "Sdk"), str(Path.home() / "Library" / "Android" / "sdk")]
    return next((Path(place) for place in places if place and (Path(place) / "platforms").is_dir()), None)


def _install(sdk: Path, part: str, in_the_studio: str) -> str:
    """How to get a part of the SDK on this computer: by its command line tool, if it is there."""
    places = [*sorted(sdk.glob("cmdline-tools/*/bin/sdkmanager")), sdk / "tools" / "bin" / "sdkmanager"]
    on_path = shutil.which("sdkmanager")
    tool = next((place for place in places if place.exists()), Path(on_path) if on_path else None)
    if tool is not None:
        return f"'{tool}' --sdk_root='{sdk}' '{part}'"
    return f"in Android Studio: Settings, Languages & Frameworks, Android SDK, {in_the_studio} (show package details)"


def password(variable: str, gradle_property: str) -> str:
    """The password where the build looks for it: the environment, Gradle's own settings, ~/.keystore_pass."""
    if os.environ.get(variable):
        return os.environ[variable]
    settings = Path.home() / ".gradle" / "gradle.properties"
    if settings.is_file():
        named = re.search(rf"^\s*{gradle_property}\s*=\s*(.+?)\s*$", settings.read_text(encoding="utf-8"), re.M)
        if named:
            return named.group(1)
    file = Path.home() / ".keystore_pass"
    return file.read_text(encoding="utf-8").strip() if file.is_file() else ""


def key_problem(java: Path) -> Optional[Missing]:
    """Why nothing can be signed with the key as it is here. None: it opens, and it is the one Google knows."""
    keystore = Path(os.environ.get("CIRIS_KEYSTORE_PATH") or Path.home() / "ciris-release-key.jks")
    alias = os.environ.get("CIRIS_KEY_ALIAS") or "ciris-release-key"
    if not keystore.is_file():
        return Missing(
            f"the signing key: {keystore} is not there",
            "copy it from the computer that has it, or name its place in CIRIS_KEYSTORE_PATH. "
            "Don't make a new one: Google takes updates only from the key it knows",
        )
    secret = password("CIRIS_KEYSTORE_PASSWORD", "cirisKeystorePassword")
    if not secret or not password("CIRIS_KEY_PASSWORD", "cirisKeyPassword"):
        return Missing(
            "the password of the signing key: none is set, or it is empty",
            "write it into ~/.keystore_pass (then: chmod 600 ~/.keystore_pass), "
            "or set CIRIS_KEYSTORE_PASSWORD and CIRIS_KEY_PASSWORD",
        )
    # By its environment, not on the command line, where every program on the computer could read it.
    env = {**os.environ, _PASSWORD_VARIABLE: secret, "LC_ALL": "C"}
    told = _run(
        *(str(java / "bin" / "keytool"), "-J-Duser.language=en", "-list", "-v", "-keystore", str(keystore)),
        *("-alias", alias, "-storepass:env", _PASSWORD_VARIABLE),
        env=env,
    )
    if told.returncode != 0:
        said = " ".join((told.stdout + told.stderr).split())
        if "password was incorrect" in said or "tampered" in said:
            return Missing(
                f"the password does not open {keystore}", "check ~/.keystore_pass or CIRIS_KEYSTORE_PASSWORD"
            )
        if "does not exist" in said:
            return Missing(f"{keystore} holds no key named {alias}", "name the right one in CIRIS_KEY_ALIAS")
        return Missing(f"{keystore} could not be read: {said[:200]}", "look at it with keytool -list")
    found = _fingerprint(told.stdout)
    if found != SIGNER:
        return Missing(
            f"the right signing key: the one in {keystore} has the certificate {found or 'unknown'}",
            f"Google knows {SIGNER} for this app and refuses every other",
        )
    return None


def push_settings(without: bool) -> Tuple[Optional[Push], Optional[Missing]]:
    """The publisher's google-services.json for this app, or what is missing. It is never in the repository.

    Without it the app is built all the same: it has no push source then, asks Google nothing, and tells the person
    that a closed phone is not told of calls and messages. Right for a try; for the store somebody has to have
    decided it, so it is asked for with --without-push. Then the file must not lie in the checkout either, because
    the build takes it wherever it finds it.
    """
    if without:
        if PUSH_SETTINGS.is_file():
            return None, Missing(
                f"--without-push, but {PUSH_SETTINGS} is there and the build would take it",
                "move it out of the checkout, or build without --without-push",
            )
        return None, None
    named = os.environ.get("CIRIS_GOOGLE_SERVICES_PATH")
    places = [Path(named)] if named else [PUSH_SETTINGS, Path.home() / "ciris-google-services.json"]
    found = next((place for place in places if place.is_file()), None)
    if found is None:
        return None, Missing(
            "Google's push settings for the app: no google-services.json at " + " or ".join(str(p) for p in places),
            "copy the publisher's file there (it is not in the repository), or name its place in "
            "CIRIS_GOOGLE_SERVICES_PATH. --without-push builds an app that is not woken while it is closed",
        )
    try:
        settings = json.loads(found.read_text(encoding="utf-8"))
        ours = [c for c in settings["client"] if c["client_info"]["android_client_info"]["package_name"] == PACKAGE]
        if not ours:
            return None, Missing(
                f"{found} names no app {PACKAGE}", "it is another app's file: take the publisher's one for this app"
            )
        push = Push(found, str(ours[0]["client_info"]["mobilesdk_app_id"]), str(settings["project_info"]["project_id"]))
        # The four values the build writes into the app. One that is empty would make an app that asks with nothing.
        if not all(
            (
                push.app_id,
                push.project,
                settings["project_info"]["project_number"],
                ours[0]["api_key"][0]["current_key"],
            )
        ):
            raise KeyError("an empty value")
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        return None, Missing(
            f"{found} cannot be read as Google's push settings ({type(exc).__name__})",
            "download it again from the Firebase console of the publisher's project",
        )
    return push, None


@contextlib.contextmanager
def push_settings_in_place(push: Optional[Push]) -> Iterator[None]:
    """For the time of the build, the settings lie where Gradle reads them. What this put there, it takes away again."""
    put = push is not None and push.file.resolve() != PUSH_SETTINGS.resolve()
    if put and push is not None:
        shutil.copyfile(push.file, PUSH_SETTINGS)
    try:
        yield
    finally:
        if put:
            PUSH_SETTINGS.unlink(missing_ok=True)


def _fingerprint(keytool_says: str) -> str:
    found = re.search(r"SHA-?256:\s*((?:[0-9A-Fa-f]{2}:){31}[0-9A-Fa-f]{2})", keytool_says)
    return found.group(1).replace(":", "").lower() if found else ""


def _json(url: str) -> object:
    with urllib.request.urlopen(url, timeout=30) as answer:  # noqa: S310 - https addresses written out below
        return json.loads(answer.read())


def published_wheels(package: str, version: str) -> Dict[str, str]:
    """File name -> sha256, as PyPI has them."""
    said = _json(f"https://pypi.org/pypi/{package}/{version}/json")
    files = said.get("urls", []) if isinstance(said, dict) else []
    return {str(f["filename"]): str(f["digests"]["sha256"]) for f in files}


def published_aar(version: str) -> Optional[str]:
    """sha256 of the client's library as its release page has it."""
    said = _json(f"https://api.github.com/repos/{CLIENT_REPO}/releases/tags/v{version}")
    for asset in said.get("assets", []) if isinstance(said, dict) else []:
        if asset["name"] == f"ciris-client-{version}.aar":
            return str(asset.get("digest") or "").replace("sha256:", "") or None
    return None


def _sha256(file: Path) -> str:
    digest = hashlib.sha256()
    with open(file, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _tracked(*places: str) -> Set[str]:
    return set(_run("git", "ls-files", "--", *places).stdout.splitlines())


def strangers() -> List[Missing]:
    """Files the app would take although they aren't in the repository, those git ignores among them.

    The build takes every file that lies in our packages. From an old checkout a file with build keys of a wallet that is
    gone went into a test build that way, and a .backup file (2026-12-28).
    """
    sys.path.insert(0, str(ROOT))
    from tools.dev.stage_runtime import CANONICAL_RULES

    roots = [root for root in CANONICAL_RULES.include_roots if (ROOT / root).is_dir()]
    others = _run("git", "ls-files", "--others", "--", *roots).stdout.splitlines()
    # Libraries for computers are taken out again by the build (syncPythonSources).
    found = [n for n in others if not CANONICAL_RULES.is_exempt(Path(n)) and not n.endswith((".dylib", ".dll", ".so"))]
    found += _run("git", "ls-files", "--others", "--", "apps/android/src").stdout.splitlines()
    ours = ("ciris_server-", "ciris_client-")  # left_overs() compares these with the released ones
    wheels = _run("git", "ls-files", "--others", "--", "apps/android/wheels").stdout.splitlines()
    found += [name for name in wheels if not Path(name).name.startswith(ours)]
    if not found:
        return []
    shown = ", ".join(found[:6]) + (f" and {len(found) - 6} more" if len(found) > 6 else "")
    return [
        Missing(
            f"a checkout without files of its own: the app would carry {shown}",
            "move them out of the checkout, or build from a fresh clone",
        )
    ]


def left_overs(pins: Pins) -> List[Missing]:
    """Files of a test build that carry a released version's name. The build would take them without a word."""
    out: List[Missing] = []
    remove = "delete it; the released one is fetched by itself"
    try:
        for package, version in (("ciris-server", pins.server), ("ciris-client", pins.client)):
            here = sorted(WHEELS.glob(f"{package.replace('-', '_')}-{version}-*.whl"))
            known = published_wheels(package, version) if here else {}
            out += [Missing(f"{f} is not the released file", remove) for f in here if known.get(f.name) != _sha256(f)]
        aar = ANDROID / "libs" / f"ciris-client-{pins.client}.aar"
        if aar.is_file():
            released = published_aar(pins.client)
            if released and released != _sha256(aar):
                out.append(Missing(f"{aar} is not the released file", remove))
    except (OSError, urllib.error.URLError, ValueError, KeyError) as exc:
        out.append(
            Missing(f"PyPI or GitHub did not answer ({type(exc).__name__}: {exc})", "the build needs both: try again")
        )
    return out


def unpublished(pins: Pins) -> List[Missing]:
    """The pinned packages PyPI has nothing of for this app. Gradle takes them from there, and says so only on the way."""
    missing: List[Missing] = []
    for package, version, for_this_app in (
        ("ciris-client", pins.client, "-none-any.whl"),
        ("ciris-server", pins.server, "-android_"),
    ):
        try:
            files = published_wheels(package, version)
        except urllib.error.HTTPError as refused:
            if refused.code != 404:
                raise
            files = {}
        if not any(for_this_app in name for name in files):
            missing.append(
                Missing(
                    f"{package} {version} on PyPI, in the form this app needs",
                    "requirements.txt pins it, and it is not published yet: wait for it, its release may still be running",
                )
            )
    return missing


def look(pins: Pins) -> Tuple[Optional[Tools], List[Missing]]:
    """Everything the build needs, looked for in one go."""
    missing: List[Missing] = []
    java, python, sdk = find_java(), find_python(), find_sdk()
    if java is None:
        missing.append(
            Missing(
                "a Java 17 with its compiler", "Ubuntu: sudo apt install openjdk-17-jdk; Mac: brew install openjdk@17"
            )
        )
    else:
        problem = key_problem(java)
        missing += [problem] if problem else []
    if python is None:
        missing.append(
            Missing(
                "Python 3.10, with which the app's own Python is prepared",
                "Ubuntu: sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt install python3.10 python3.10-venv; "
                "elsewhere name it in CIRIS_BUILD_PYTHON",
            )
        )
    if sdk is None:
        missing.append(Missing("the Android SDK", "install it with Android Studio, or name its folder in ANDROID_HOME"))
    elif not (sdk / "platforms" / f"android-{pins.sdk}").is_dir():
        missing.append(
            Missing(
                f"Android's platform {pins.sdk} in {sdk}",
                _install(sdk, f"platforms;android-{pins.sdk}", f"SDK Platforms, API {pins.sdk}"),
            )
        )
    if sdk is not None and not (sdk / "ndk" / NDK).is_dir():
        missing.append(
            Missing(
                f"Android's NDK {NDK} in {sdk}: the app would be built without it, but larger, and crashes in its libraries unreadable",
                _install(sdk, f"ndk;{NDK}", f"SDK Tools, NDK (Side by side) {NDK}"),
            )
        )
    free = shutil.disk_usage(ROOT).free / 1e9
    if free < FREE_GB:
        missing.append(Missing(f"room on the disk: {free:.0f} GB are free", f"the build needs about {FREE_GB}"))
    missing += strangers() + left_overs(pins) + unpublished(pins)
    if java is None or python is None or sdk is None:
        return None, missing
    return Tools(java, python, sdk), missing


# ------------------------------------------------------------------------------------------------------ the finished file


def _attribute(manifest: bytes, name: str) -> str:
    """An attribute of the bundle's manifest, which is a protocol buffer: its name, then its value with a length."""
    at = manifest.find(name.encode() + b"\x1a")
    if at < 0:
        return ""
    start = at + len(name) + 1
    return manifest[start + 1 : start + 1 + manifest[start]].decode("utf-8", "replace")


def faults_of(bundle: Path, pins: Pins, java: Path, push: Optional[Push] = None) -> List[str]:
    """What is wrong with the finished file. Nothing: it can be uploaded."""
    faults: List[str] = []
    told = _run(str(java / "bin" / "keytool"), "-J-Duser.language=en", "-printcert", "-jarfile", str(bundle))
    signer = _fingerprint(told.stdout)
    if signer != SIGNER:
        faults.append(f"it is signed by {signer or 'nobody'}, not by the key Google knows")
    with zipfile.ZipFile(bundle) as z:
        names = set(z.namelist())
        manifest = z.read("base/manifest/AndroidManifest.xml")
        for what, wanted in (("package", PACKAGE), ("versionName", pins.version), ("versionCode", pins.code)):
            if _attribute(manifest, what) != wanted:
                faults.append(f"its {what} is {_attribute(manifest, what)!r}, not {wanted!r}")

        def inside(part: str) -> Optional[zipfile.ZipFile]:
            name = f"base/assets/chaquopy/{part}.imy"
            return zipfile.ZipFile(io.BytesIO(z.read(name))) if name in names else None

        engine = inside("app")
        if engine is None or "ciris_engine/constants.py" not in engine.namelist():
            faults.append("the assistant itself (ciris_engine) is not inside")
        else:
            known = _tracked("ciris_engine", "ciris_adapters", "ciris_sdk")
            # The build itself adds empty __init__.py files where Chaquopy needs one.
            added = [
                n for n in engine.namelist() if n.startswith("ciris_") and not n.endswith(("/", ".pyc", "/__init__.py"))
            ]
            foreign = [n for n in added if n not in known]
            if foreign:
                faults.append(f"it carries files that are not in the repository: {', '.join(foreign[:6])}")
        # The app's id at Google is one of its string resources when the build found the push settings.
        resources = z.read("base/resources.pb") if "base/resources.pb" in names else b""
        if push is not None and push.app_id.encode() not in resources:
            faults.append("Google's push settings are not inside: this app would not be woken while it is closed")
        if push is None and b"google_app_id" in resources:
            faults.append("it carries push settings although it was to be built without them")
        if not any(n.startswith("BUNDLE-METADATA/com.android.tools.build.debugsymbols/") for n in names):
            faults.append("it holds no symbols of its libraries: was the NDK there?")
        common = inside("requirements-common")
        packages = set(common.namelist()) if common else set()
        for package, version in (("ciris_server", pins.server), ("ciris_client", pins.client)):
            if f"{package}-{version}.dist-info/METADATA" not in packages:
                faults.append(f"{package} {version} is not inside")
        for processor, machine in PROCESSORS.items():
            part = inside(f"requirements-{processor}")
            library = "ciris_server/_native.abi3.so"
            if part is None or library not in part.namelist():
                faults.append(f"the node for {processor} is not inside")
            elif int.from_bytes(part.read(library)[18:20], "little") != machine:
                faults.append(f"the node for {processor} is one for another processor")
    return faults


# ----------------------------------------------------------------------------------------------------------------- the build


def build(tools: Tools, apk: bool) -> None:
    env = {
        **os.environ,
        "JAVA_HOME": str(tools.java),
        "ANDROID_HOME": str(tools.sdk),
        "CIRIS_BUILD_PYTHON": str(tools.python),
    }
    log = Path(tempfile.mkdtemp(prefix="ciris-android-")) / "gradle.log"
    print(f"Building. This takes about 5 minutes, longer the first time. Everything Gradle says: {log}", flush=True)
    steps = [
        [":android:clean"],
        # By itself first: the app's Python packages have to lie there before Gradle looks which there are.
        [":android:syncPythonSources"],
        [":android:bundleRelease", *([":android:assembleRelease"] if apk else [])],
    ]
    with open(log, "w", encoding="utf-8") as out:
        for tasks in steps:
            print("  " + " ".join(tasks), flush=True)
            command = ["./gradlew", "--no-daemon", "--console=plain", *tasks]
            if subprocess.run(command, cwd=APPS, env=env, stdout=out, stderr=subprocess.STDOUT, check=False).returncode:
                out.flush()
                said = log.read_text(encoding="utf-8", errors="replace").splitlines()
                telling = re.compile(r"went wrong|error:|Could not|No matching|FAILED|Exception|Missing class", re.I)
                print(
                    "\n".join(line[:300] for line in said if telling.search(line)) or "\n".join(said[-30:]),
                    file=sys.stderr,
                )
                raise SystemExit(f"\nThe build failed at {' '.join(tasks)}. All of it is in {log}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="The signed Android app from this checkout, for Google Play.")
    parser.add_argument("--check", action="store_true", help="only look whether everything is here")
    parser.add_argument("--apk", action="store_true", help="the .apk for the website as well")
    parser.add_argument(
        "--changed", action="store_true", help="build although tracked files are changed (a try, not an upload)"
    )
    parser.add_argument(
        "--without-push",
        action="store_true",
        help="build without Google's push settings: an app that is not woken while it is closed, and says so",
    )
    chosen = parser.parse_args(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)  # what is missing goes to stderr, and comes after this

    pins = read_pins()
    commit, changed, remarks = checkout_state(pins)
    print(
        f"CIRIS {pins.version}, build number {pins.code}, on ciris-server {pins.server} and ciris-client {pins.client}"
    )
    print(f"from {commit}")
    tools, missing = look(pins)
    push, no_push_settings = push_settings(chosen.without_push)
    missing += [no_push_settings] if no_push_settings else []
    if changed and not chosen.changed:
        missing.append(
            Missing(
                f"a clean checkout: {len(changed)} tracked files are changed ({', '.join(changed[:3])}{' ...' if len(changed) > 3 else ''})",
                "commit or undo them; --changed builds all the same, for a try",
            )
        )
    for remark in remarks:
        print(f"NOTE: {remark}")
    if missing or tools is None:
        print(
            f"\nNothing is built yet. {'One thing is' if len(missing) == 1 else f'{len(missing)} things are'} missing:",
            file=sys.stderr,
        )
        for need in missing:
            print(f"\n  - {need.what}\n    -> {need.then}", file=sys.stderr)
        return 1
    print(
        f"Everything is here: Java {tools.java}, Python {tools.python}, Android SDK {tools.sdk}, and the key Google knows."
    )
    if push is not None:
        print(f"With Google's push service: the project {push.project}, from {push.file}")
    else:
        print("WITHOUT Google's push service (--without-push): this app is not woken while it is closed.")
    if chosen.check:
        return 0

    fetched = subprocess.run(
        [sys.executable, "tools/fetch_client_artifacts.py", "--platform", "android"], cwd=ROOT, check=False
    )
    if fetched.returncode:
        raise SystemExit("The client's library could not be fetched; nothing was built.")
    with push_settings_in_place(push):
        build(tools, chosen.apk)

    bundle = OUTPUTS / "bundle" / "release" / "android-release.aab"
    mapping = OUTPUTS / "mapping" / "release" / "mapping.txt"
    if not bundle.is_file():
        raise SystemExit(f"Gradle says it is done, but {bundle} is not there")
    faults = faults_of(bundle, pins, tools.java, push)
    if subprocess.run(
        [sys.executable, "tools/release/check_r8_mapping.py", str(mapping)], cwd=ROOT, check=False
    ).returncode:
        faults.append("names the app looks up while it runs were taken away (see above)")
    if faults:
        print("\nDON'T UPLOAD this file:", *(f"\n  - {fault}" for fault in faults), file=sys.stderr)
        return 1

    place = ROOT / "dist" / "android"
    place.mkdir(parents=True, exist_ok=True)
    name = f"CIRIS-{pins.version}-{pins.code}"
    kept = [(bundle, place / f"{name}.aab"), (mapping, place / f"{name}-mapping.txt")]
    if chosen.apk:
        kept.insert(
            1, (OUTPUTS / "apk" / "release" / "android-release.apk", place / f"CIRIS-{pins.version}-stable-release.apk")
        )
    for source, target in kept:
        shutil.copyfile(source, target)
    sums = {target: _sha256(target) for _, target in kept}
    (place / f"{name}.SHA256SUMS").write_text("".join(f"{s}  {t.name}\n" for t, s in sums.items()), encoding="utf-8")

    print("\nDone: signed by the key Google knows, version, build number and contents read again from the file.\n")
    for target, digest in sums.items():
        print(f"  {target}\n    {target.stat().st_size:,} bytes, SHA-256 {digest}")
    print(f"\nFor Google Play: {kept[0][1]}")
    print(
        f"Google takes build number {pins.code} once. Keep the mapping of the build you upload: crash reports need it."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
