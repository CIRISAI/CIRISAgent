#!/usr/bin/env python3
"""Put untagged test builds of ciris-server and ciris-client under one harness run.

A harness run can name a component that is not published (docs of CIRISHarness, components.py):

    client: preview-<tag>          a CIRISClient prerelease
    server: test-X.Y.Z-<8 hex>     a CIRISServer prerelease (or candidate-X.Y.Z-cN)

The harness resolves them and hands every job $HARNESS_COMPONENTS. This turns that into a tree and an environment
in which the test builds are the only versions that can be installed:

  1. the release's wheels for this runner are downloaded into one directory;
  2. requirements.txt is rewritten to pin exactly their versions, so the agent wheel built here REQUIRES them and
     a leg that cannot find them fails instead of falling back to the published pin;
  3. PIP_FIND_LINKS names the directory, so pip finds what no index has;
  4. Android: the wheels go where Chaquopy looks (apps/android/wheels) and build.gradle asks for the version;
     iOS and the .aar / .xcframework: CIRIS_SERVER_RELEASE_TAG, CIRIS_CLIENT_RELEASE_TAG and CIRIS_CLIENT_VERSION
     tell the fetch scripts which release to read.

With `pin` for both (every ordinary run) it does nothing.

    python3 tools/dev/harness_candidates.py --platform linux|macos|windows|android|ios

Needs `gh` and GH_TOKEN. The rewritten files are the runner's checkout and are never committed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional

ROOT = Path(__file__).resolve().parents[2]
REPOS = {"server": "CIRISAI/CIRISServer", "client": "CIRISAI/CIRISClient"}
DISTS = {"server": "ciris_server", "client": "ciris_client"}
#: The component forms that name an unpublished release, per component.
TEST_FORMS = {"server": "candidate", "client": "preview"}

DESKTOP_WHEEL = {"linux": "manylinux*x86_64", "macos": "macosx*arm64", "windows": "win_amd64"}
#: Every ABI build.gradle packs (`abiFilters`): Chaquopy installs the wheel once per ABI.
ANDROID_ABIS = ("android_24_x86_64", "android_24_arm64_v8a", "android_24_armeabi_v7a")


class CandidateError(RuntimeError):
    """A test build cannot be used; the message says which and why."""


@dataclass(frozen=True)
class Candidate:
    component: str
    tag: str


@dataclass
class Prepared:
    versions: Dict[str, str] = field(default_factory=dict)
    env: Dict[str, str] = field(default_factory=dict)


def candidates(env: Mapping[str, str]) -> List[Candidate]:
    """The components this run resolved to a test release. A form that is neither that nor the pin is refused:
    building the pin while the record names something else would test the wrong thing."""
    raw = env.get("HARNESS_COMPONENTS", "").strip()
    if not raw:
        return []
    try:
        doc = json.loads(raw)
    except ValueError:
        raise CandidateError("$HARNESS_COMPONENTS is not JSON") from None
    found = []
    for component, form in TEST_FORMS.items():
        entry = doc.get(component) if isinstance(doc, dict) else None
        if not isinstance(entry, dict):
            continue
        got = str(entry.get("form") or "pin")
        if got in ("pin", "none"):
            continue
        if got != form:
            raise CandidateError(f"the run resolved {component} to form {got!r}; this build takes `pin` or {form!r}")
        found.append(Candidate(component, str(entry.get("version") or "")))
        if not found[-1].tag:
            raise CandidateError(f"the run resolved {component} to a {form} with no tag")
    return found


def wheel_patterns(component: str, platform: str) -> List[str]:
    """The wheels of a component this platform installs; each must match exactly one asset."""
    dist = DISTS[component]
    if platform in DESKTOP_WHEEL:
        return [f"{dist}-*{DESKTOP_WHEEL[platform]}.whl"]
    if platform == "android":
        return [f"{dist}-*{abi}.whl" for abi in ANDROID_ABIS] if component == "server" else [f"{dist}-*none-any.whl"]
    return []  # iOS embeds the server from its tarball and the client from its xcframework


def version_of(wheel: str) -> str:
    return wheel.split("-")[1]


def _gh(argv: List[str]) -> str:
    done = subprocess.run(["gh", *argv], capture_output=True, text=True)
    if done.returncode != 0:
        raise CandidateError(f"gh {' '.join(argv[:3])}: {done.stderr.strip()[:300]}")
    return done.stdout


def assets_of(c: Candidate) -> List[str]:
    out = _gh(["release", "view", c.tag, "--repo", REPOS[c.component], "--json", "assets"])
    return [str(a["name"]) for a in json.loads(out)["assets"]]


def pick(c: Candidate, platform: str, assets: List[str]) -> List[str]:
    """The assets to download, or an error naming what the release lacks for this platform."""
    import fnmatch

    names = []
    for pattern in wheel_patterns(c.component, platform):
        hits = fnmatch.filter(assets, pattern)
        if len(hits) != 1:
            raise CandidateError(f"{c.component} {c.tag} has {len(hits)} assets matching {pattern}; {platform} needs one")
        names.append(hits[0])
    return names


def version_in(c: Candidate, assets: List[str]) -> str:
    """The one version the release's files are named for."""
    if c.component == "client":
        found = {m.group(1) for a in assets if (m := re.match(r"ciris-client-(.+)\.aar$", a))}
        found |= {version_of(a) for a in assets if a.startswith("ciris_client-") and a.endswith(".whl")}
    else:
        found = {version_of(a) for a in assets if a.startswith("ciris_server-") and a.endswith(".whl")}
        found |= {m.group(1) for a in assets if (m := re.match(r"ciris-server-v?(\d+\.\d+\.\d+)-ios\.tar\.gz$", a))}
    if len(found) != 1:
        raise CandidateError(f"{c.component} {c.tag} carries files for {sorted(found) or 'no version'}; expected one")
    return found.pop()


def repin(text: str, dist: str, version: str) -> str:
    """requirements.txt with `dist` pinned to exactly `version`, its comment replaced by what this is."""
    new, n = re.subn(rf"(?m)^{re.escape(dist)}==.*$", f"{dist}=={version}", text)
    if n != 1:
        raise CandidateError(f"requirements.txt pins {dist} {n} times; expected exactly one")
    return new


def prepare(platform: str, dest: Path, env: Mapping[str, str], root: Path = ROOT) -> Prepared:
    out = Prepared()
    chosen = candidates(env)
    if not chosen:
        return out
    dest.mkdir(parents=True, exist_ok=True)
    requirements = root / "requirements.txt"
    text = requirements.read_text(encoding="utf-8")
    for c in chosen:
        assets = assets_of(c)
        version = version_in(c, assets)
        wheels = pick(c, platform, assets)
        for name in wheels:
            _gh(["release", "download", c.tag, "--repo", REPOS[c.component], "--pattern", name, "--dir", str(dest), "--clobber"])
        text = repin(text, f"ciris-{c.component}", version)
        out.versions[c.component] = version
        out.env[f"CIRIS_{c.component.upper()}_RELEASE_TAG"] = c.tag
        if c.component == "client":
            out.env["CIRIS_CLIENT_VERSION"] = version
        if platform == "android":
            _android(c.component, version, wheels, dest, root)
        print(f"::warning::TESTING A {c.component.upper()} TEST BUILD: ciris-{c.component} {version} from "
              f"{REPOS[c.component]} {c.tag}, not the requirements.txt pin")
    requirements.write_text(text, encoding="utf-8")
    out.env["PIP_FIND_LINKS"] = dest.resolve().as_posix()
    return out


def _android(component: str, version: str, wheels: List[str], dest: Path, root: Path) -> None:
    folder = root / "apps" / "android" / "wheels"
    for old in folder.glob(f"{DISTS[component]}-*.whl"):
        old.unlink()
    for name in wheels:
        (folder / name).write_bytes((dest / name).read_bytes())
    if component != "server":
        return  # build.gradle reads CIRIS_CLIENT_VERSION
    gradle = root / "apps" / "android" / "build.gradle"
    new, n = re.subn(r'install "ciris-server==[^"]+"', f'install "ciris-server=={version}"', gradle.read_text(encoding="utf-8"))
    if n != 1:
        raise CandidateError(f"build.gradle installs ciris-server {n} times; expected exactly one")
    gradle.write_text(new, encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--platform", required=True, choices=[*DESKTOP_WHEEL, "android", "ios"])
    ap.add_argument("--dest", type=Path, default=None)
    args = ap.parse_args(argv)
    dest = args.dest or Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "harness-candidates"
    try:
        done = prepare(args.platform, dest, os.environ)
    except CandidateError as e:
        print(f"::error::harness_candidates: {e}", file=sys.stderr)
        return 1
    if not done.versions:
        print("harness_candidates: no test build in this run; the pins stand")
        return 0
    target = os.environ.get("GITHUB_ENV")
    if target:
        with open(target, "a", encoding="utf-8") as f:
            f.writelines(f"{k}={v}\n" for k, v in done.env.items())
    print("harness_candidates: " + ", ".join(f"{k} {v}" for k, v in done.versions.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
