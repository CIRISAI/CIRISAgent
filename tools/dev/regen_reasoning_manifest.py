"""Rebuild ciris_engine/data/seed/reasoning_manifest.json: the files that shape the agent's reasoning, by sha256.

WHAT IT IS. The accord manifest names the ethics texts and the template manifest the identity templates. This one
names the rest of the reasoning text (CIRISAgent#1410): the context policy and its ledger, the DMA and conscience
prompt files with their localized mirrors, the per-language strings file (language guidance, conscience strings)
and the crisis resources.

ONLY WHAT THE AGENT READS (Eric, 2026-12-07: "delete from our manifests everything client handles"). A strings file
``data/localized/<lang>.json`` holds about 6,900 keys and the agent reads about 240 of them (``prompts``,
``conscience``, ``handlers``, two ``agent`` keys); the rest are the app's screens, which CIRISClient owns and merges
in on every client bump (tools/dev/check_client_strings.py). So a strings file's entry is not the file's sha256: it
is the sha256 of the agent-read keys alone (``covers: agent_keys``), and a client string change does not move this
manifest. Which keys those are is check_client_strings.agent_reads, the one definition. Its sha256 is carried on every trace as ``reasoning_manifest_sha256`` (ACTION_RESULT, and
each call's context_manifest; RATCHET crc-v1e section 10), so a run names the reasoning set it ran under by digest.

NOT YET SIGNED. At agent 3.0 the manifest is generated and its digest emitted without a check (Eric, 2026-12-05:
"add the field to 4.0.0 and generate it at 3.0.0 just without a check"). The holder signature (domain
``ciris.reasoning_manifest.v1``), ``--prepare``/``--attach``/``--check-signature`` and the boot refusal come with
#1410's ceremony. Until then a trace's digest names a manifest that may be unsigned.

The JSON is written LF-only with a trailing newline, the same as the accord manifest, and ``ciris_engine/data/seed/**``
is ``-text`` in .gitattributes, so its bytes (and so its digest) are the same on every checkout.

    python3 tools/dev/regen_reasoning_manifest.py           # write the manifest from the files on disk
    python3 tools/dev/regen_reasoning_manifest.py --check   # exit 1 when the manifest is not the files on disk
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_client_strings import AGENT_RETIRED, agent_reads, flatten  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "ciris_engine"
MANIFEST = ENGINE / "data" / "seed" / "reasoning_manifest.json"

#: The covered set, as globs under ciris_engine/ (CIRISAgent#1410's draft coverage). Names in the manifest are
#: these paths relative to ciris_engine/, in sorted order.
COVERED_GLOBS = (
    "data/context_policy.yaml",
    "data/context_policy_ledger.json",
    "logic/dma/prompts/*.yml",
    "logic/dma/prompts/localized/*/*.yml",
    "logic/conscience/prompts/*.yml",
    "logic/conscience/prompts/localized/*/*.yml",
    "data/localized/??.json",
    "data/localized/crisis_resources_*.json",
)

#: The format of this file; a change to what a name or an entry means moves it.
MANIFEST_FORMAT = "ciris.reasoning_manifest/2"

#: The strings files: covered by their agent-read keys, not by their bytes.
STRINGS_GLOB = "data/localized/??.json"


def agent_keys_sha256(path: Path) -> str:
    """sha256 over the agent-read keys of a strings file: sorted ``{key: value}``, compact JSON, UTF-8.

    The client's keys (the app's screens) and the keys the agent retired are left out, so neither moves the digest.
    """
    flat = flatten(json.loads(path.read_text(encoding="utf-8")))
    kept = {k: v for k, v in sorted(flat.items()) if agent_reads(k) and k not in AGENT_RETIRED}
    if not kept:
        raise SystemExit(f"{path.name} holds no key the agent reads")
    encoded = json.dumps(kept, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def entry(name: str, path: Path) -> dict[str, str]:
    if path.match(STRINGS_GLOB) and path.parent.name == "localized":
        return {"sha256": agent_keys_sha256(path), "covers": "agent_keys"}
    return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def manifest_files() -> dict[str, Path]:
    """Every covered file, by its path relative to ciris_engine/, sorted."""
    found: dict[str, Path] = {}
    for pattern in COVERED_GLOBS:
        matches = sorted(p for p in ENGINE.glob(pattern) if p.is_file())
        if not matches:
            raise SystemExit(f"the covered pattern {pattern!r} matches no file")
        for p in matches:
            found[p.relative_to(ENGINE).as_posix()] = p
    return dict(sorted(found.items()))


def build() -> bytes:
    """The manifest's bytes, a function of the covered files and nothing else (no time, no signer)."""
    doc = {
        "format": MANIFEST_FORMAT,
        "files": {name: entry(name, p) for name, p in manifest_files().items()},
    }
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv: list[str]) -> int:
    built = build()
    current = MANIFEST.read_bytes() if MANIFEST.exists() else None
    if "--check" in argv:
        if current == built:
            print(f"reasoning manifest current: {len(json.loads(built)['files'])} files, sha256 {hashlib.sha256(built).hexdigest()}")
            return 0
        print(f"{MANIFEST.relative_to(ROOT)} is not the files on disk; run tools/dev/regen_reasoning_manifest.py", file=sys.stderr)
        return 1
    if current != built:
        MANIFEST.write_bytes(built)
    print(f"{MANIFEST.relative_to(ROOT)}: {len(json.loads(built)['files'])} files, sha256 {hashlib.sha256(built).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
