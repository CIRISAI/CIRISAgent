#!/usr/bin/env python3
"""Rebuild and sign pre-approved-templates.json from the templates on disk.

Replaces four near-identical generators (tools/generate_template_manifest.py,
tools/templates/generate_manifest.py, tools/templates/generate-template-manifest.py,
tools/dev/generate-template-manifest.py). Each carried its own hardcoded dict of
template names, and that is precisely how the manifest drifted: when ally.yaml was
renamed default.yaml the dicts were not updated, so the manifest went on naming a
template that no longer existed and stopped naming three that did. This one globs
the directory and reads each description from the template itself, so a rename or
an addition cannot silently fall out of coverage.

    python3 tools/dev/regen_template_manifest.py                  # rebuild the UNSIGNED manifest, write the preimage
    python3 tools/dev/regen_template_manifest.py --check          # coverage and checksums, write nothing
    python3 tools/dev/regen_template_manifest.py --prepare [dir]  # rebuild the unsigned manifest, write its preimage
    python3 tools/dev/regen_template_manifest.py --prepare [dir] --as-is  # preimage for the bytes on disk, unchanged
    python3 tools/dev/regen_template_manifest.py --attach <signed.json|-> --preimage <file>
    python3 tools/dev/regen_template_manifest.py --check-signature
    python3 tools/dev/regen_template_manifest.py --sign      # the holder's one step: finds the signer and the
                                                             # holder's USB stick, says what is signed, asks, signs
    python3 tools/dev/regen_template_manifest.py --explain   # that summary alone, signing nothing
    (overrides for --sign: --server-bin <ciris-server> or CIRIS_SERVER_BIN, --mldsa-seed <file> or --usb <dir>,
     --key-id A1|B1|C1, --piv-slot 9c, --module <libykcs11>, --pin-stdin, --yes)

The signature is the release step that PRE-APPROVES the shipped templates (Eric, 2026-11-20: "the template ships
pre-approved"): one composite signature by an accord holder under the domain ciris.identity_template.v1, made with
`ciris-server accord sign-bytes` on the holder's own machine (tools/dev/holder_signing.py). The result is
pre-approved-templates.hybrid.json. A shipped template whose bytes match a holder-signed manifest gets its identity
base link at first boot with no Wise Authority step; a custom or modified template still asks a WA.

This tool signs nothing itself. The 2025 classical root that used to sign the manifest is retired (100% PQC,
2.20.0): the default run writes the manifest with no root_public_key / root_signature and stops at the prepare step.

--check exits 0 when the manifest covers every template with a matching checksum, 1 when it does not.
--check-signature exits 0 when a real 0.6 engine verifies the holder's signature, 1 when it is refused, and 2 when
it cannot tell (no such engine here): "cannot verify" and "verified bad" must never be reported the same way.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
TEMPLATES = REPO / "ciris_engine" / "ciris_templates"
MANIFEST = REPO / "ciris_engine" / "data" / "seed" / "pre-approved-templates.json"
HYBRID = REPO / "ciris_engine" / "data" / "seed" / "pre-approved-templates.hybrid.json"

DOMAIN = "ciris.identity_template.v1"
PREIMAGE_NAME = "pre-approved-templates.preimage.bin"
#: The retired classical root's key location. Naming it now stops the tool: nothing signs with that key.
RETIRED_KEY_ENV = "CIRIS_ROOT_WA_KEY"

sys.path.insert(0, str(REPO))
from tools.dev import holder_signing  # noqa: E402


def collect() -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for p in sorted(TEMPLATES.glob("*.yaml")):
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        out[p.stem] = {
            "checksum": "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest(),
            "description": doc.get("description") or f"{p.stem} template",
        }
    return out


def unsigned_manifest(templates: dict) -> bytes:
    """The manifest's bytes, a function of the templates and nothing else.

    No root key and no root signature (the classical root is retired), and no time: a stamp made every rebuild a
    different manifest with no template changed.
    """
    doc = {"version": "1.0", "templates": templates}
    return (json.dumps(doc, indent=2) + "\n").encode("utf-8")


def check() -> int:
    if not MANIFEST.exists():
        print("FAIL: no manifest")
        return 1
    man = json.loads(MANIFEST.read_text(encoding="utf-8"))
    live, recorded = collect(), man.get("templates", {})
    ok = True
    for name in sorted(set(live) | set(recorded)):
        if name not in recorded:
            print(f"FAIL: {name} ships but the manifest does not name it")
            ok = False
        elif name not in live:
            print(f"FAIL: the manifest names {name}, which does not exist")
            ok = False
        elif recorded[name]["checksum"] != live[name]["checksum"]:
            print(f"FAIL: {name} checksum does not match the file")
            ok = False
    problems = holder_signing.structural_problems(DOMAIN, MANIFEST, HYBRID, holder_signing.pinned_holders())
    for line in problems:
        print(f"NOT PRE-APPROVED: {line} (shipped templates would ask a Wise Authority for their base link)")
    print("OK" if ok else "manifest is stale")
    return 0 if ok else 1


def freeze() -> bool:
    """Bring the manifest up to the templates on disk. True when it was rewritten (any signature over it is void)."""
    templates = collect()
    built = unsigned_manifest(templates)
    if MANIFEST.exists() and MANIFEST.read_bytes() == built:
        return False
    MANIFEST.write_bytes(built)
    HYBRID.unlink(missing_ok=True)
    for name in templates:
        print(f"  {name}: {templates[name]['checksum'][7:19]}...")
    return True


def regen(out_dir: pathlib.Path | None = None, key_label: str = "A1") -> int:
    """Write the unsigned manifest and the preimage an accord holder signs. Signs nothing."""
    if os.environ.get(RETIRED_KEY_ENV):
        print(
            f"FAIL: {RETIRED_KEY_ENV} is set, but the classical root is retired and nothing signs with it. "
            "An accord holder signs the manifest (one ML-DSA-65-Ed25519 composite): unset it and run --prepare, "
            "then --attach, or --sign on the holder's machine."
        )
        return 1
    if "--as-is" in sys.argv:
        print(f"manifest left as it is on disk: {MANIFEST}")
    else:
        rewritten = freeze()
        print(f"manifest {'rewritten (unsigned)' if rewritten else 'already up to date'}: {MANIFEST}")
    return holder_signing.prepare(DOMAIN, MANIFEST, (out_dir or REPO / "template-ceremony") / PREIMAGE_NAME, key_label)


def check_signature() -> int:
    return holder_signing.check_signature(DOMAIN, MANIFEST, HYBRID)


def sign_manifest() -> int:
    """Freeze, sign through ciris-server's hardware path on this machine, attach, verify. A failure restores the files."""
    import tempfile

    prior_manifest = MANIFEST.read_bytes() if MANIFEST.exists() else None
    prior_hybrid = HYBRID.read_bytes() if HYBRID.exists() else None
    freeze()
    HYBRID.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="template-preimage-") as tmp:
        rc = holder_signing.sign_here(DOMAIN, MANIFEST, HYBRID, pathlib.Path(tmp) / PREIMAGE_NAME)
    if rc != 0:
        for path, prior in ((MANIFEST, prior_manifest), (HYBRID, prior_hybrid)):
            if prior is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(prior)
        print("FAIL: not signed; the previous files are restored")
        return 1
    print(f"done: commit {MANIFEST.name} and {HYBRID.name}")
    return 0


def main() -> int:
    refused = holder_signing.refuse_unknown_flags(__doc__ or "")
    if refused is not None:
        return refused
    key_label = holder_signing.opt("--key-id") or "A1"
    if "--explain" in sys.argv:
        signer = holder_signing._hms().ACCORD_HOLDERS[key_label]
        holder_signing.explain(DOMAIN, MANIFEST, HYBRID, key_label, signer)
        return 0
    if "--sign" in sys.argv:
        return sign_manifest()
    if "--check-signature" in sys.argv:
        return check_signature()
    if "--check" in sys.argv:
        return check()
    if "--attach" in sys.argv:
        source, preimage = holder_signing.opt("--attach"), holder_signing.opt("--preimage")
        if not source or not preimage:
            print("usage: regen_template_manifest.py --attach <signed.json|-> --preimage <file>")
            return 1
        text = sys.stdin.read() if source == "-" else pathlib.Path(source).read_text(encoding="utf-8")
        return holder_signing.attach(DOMAIN, MANIFEST, HYBRID, pathlib.Path(preimage), text, key_label)
    out_dir = None
    if "--prepare" in sys.argv:
        i = sys.argv.index("--prepare")
        if len(sys.argv) > i + 1 and not sys.argv[i + 1].startswith("--"):
            out_dir = pathlib.Path(sys.argv[i + 1])
    return regen(out_dir, key_label)


if __name__ == "__main__":
    sys.exit(main())
