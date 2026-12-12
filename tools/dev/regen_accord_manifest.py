"""Rebuild ciris_engine/data/seed/accord_manifest.json from disk and have an accord holder sign it.

WHAT THE MANIFEST IS FOR. `ETHICS_TEXT_EXPECTED_HASHES` in constants.py is a
fail-safe against a file changing under us; the manifest is the *signed*
record of what those hashes were when a Wise Authority last vouched for
them. A hash pin an attacker can edit is a pin an attacker can move, so the
manifest closes that loop (H11/M1) -- and it only closes it for files it
actually names.

It named four: the polyglot pair and two guides under names that do not
exist on disk any more (`CIRIS_COMPREHENSIVE_GUIDE.md`; the guides moved to
`localized/*.txt` in 2.8.5). The 29 localized accord texts -- the ones the
action-selection DMAs actually put in front of the model -- were covered by
nothing. This regenerates all of it from the files that ship.

The holder's composite signature (ML-DSA-65-Ed25519, domain ciris.accord_manifest.v2)
names the manifest's EXACT BYTES by size and sha256 (accord_manifest_hybrid.py, CC 3.1.2), so the JSON is written LF-only
with a trailing newline and signed exactly as written. Every file
named here must also be byte-exact in .gitattributes, or a Windows checkout
CRLFs it and the hash check fails -- `tests/logic/utils/
test_accord_manifest_line_endings.py` holds that line.

    python3 tools/dev/regen_accord_manifest.py --check             # hashes, coverage, the file names this manifest
    python3 tools/dev/regen_accord_manifest.py --prepare [dir]     # freeze the manifest, write the 84-byte preimage
    python3 tools/dev/regen_accord_manifest.py --attach <signed.json|-> --preimage <file>
    python3 tools/dev/regen_accord_manifest.py --check-signature   # a real 0.6 engine verifies the written file

An accord holder (A1, B1 or C1) signs on the holder's own machine, in one step:

    python3 tools/dev/regen_accord_manifest.py --sign

It finds a ciris-server that has `accord sign-bytes` (the one on PATH, else a built CIRISServer binary) and the
holder's ML-DSA-65 seed by its file name on a mounted USB stick (`<stick>/GENESIS-*/A1-mldsa65.seed`), prints in
words what is being signed and what changed since the last signed manifest, and asks the holder to confirm by
typing the first characters of the manifest's sha256. The signer then asks for the YubiKey PIN itself, on the
terminal and without echo, and waits for a touch. The signature is checked and written beside the manifest; a
failure restores the previous files. To see the summary without signing: `--explain`.

Overrides, when the defaults do not find what they need: --server-bin <ciris-server> (or CIRIS_SERVER_BIN),
--mldsa-seed <file> or --usb <dir>, --key-id A1|B1|C1, --piv-slot 9c, --module <libykcs11>, --pin-stdin, --yes.

Or by hand: --prepare prints the exact `ciris-server accord sign-bytes` command; the holder runs it and hands its
JSON to --attach.

This tool never reads the seed or the key. What is signed: tools/dev/holder_signing.py.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Import this checkout's ciris_engine, never an installed copy: the startup
# check and the statement it signs must be the ones this tree ships.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.dev import holder_signing  # noqa: E402

DATA = ROOT / "ciris_engine" / "data"
LOCALIZED = DATA / "localized"
MANIFEST = DATA / "seed" / "accord_manifest.json"


def manifest_files() -> dict[str, Path]:
    """Everything the agent loads as canon, in a stable order."""
    # Every edition in constants.CORPUS_EDITIONS -- the served 1.3 and the 1.2b
    # research control -- by the same source read the pin tool uses.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    # A sibling script, not a package module: resolvable only via the sys.path entry above.
    from regen_accord_pins import pinned_files  # type: ignore[import-not-found]

    files: dict[str, Path] = dict(pinned_files((ROOT / "ciris_engine/logic/utils/constants.py").read_text("utf-8")))
    for name in ("CIRIS_COMPREHENSIVE_GUIDE.txt", "CIRIS_COMPREHENSIVE_GUIDE_MOBILE.txt"):
        p = LOCALIZED / name
        if p.exists():
            files[name] = p
    missing = [n for n, p in files.items() if not p.exists()]
    if missing:
        raise SystemExit(f"cannot manifest files that do not exist: {missing}")
    return files


def build() -> bytes:
    """The manifest's bytes, a function of the named files and nothing else.

    No time and no signer in here: who signed and over which bytes is the signature file's to say, and a stamp
    made every rebuild a different manifest (a re-run of --prepare moved the sha256 with no file changed).
    """
    doc = {
        # The served edition (constants.DEFAULT_CORPUS_EDITION).
        "version": "1.3",
        "files": {name: {"sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for name, p in manifest_files().items()},
    }
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def freeze() -> bool:
    """Bring the manifest up to the files on disk. True when its bytes changed (any signature over it is void)."""
    built = build()
    if MANIFEST.exists() and MANIFEST.read_bytes() == built:
        return False
    MANIFEST.write_bytes(built)
    HYBRID.unlink(missing_ok=True)
    return True


def check() -> int:
    if not MANIFEST.exists() or not HYBRID.exists():
        print("manifest or the holder's signature missing")
        return 1
    doc = json.loads(MANIFEST.read_text(encoding="utf-8"))
    bad = []
    on_disk = manifest_files()
    # Coverage, not just consistency: a served file the manifest does not name
    # is a file nobody has vouched for (the 1.3 edition until its first re-sign).
    for name in sorted(set(on_disk) - set(doc["files"])):
        bad.append(f"{name}: on disk and pinned, but not named by the manifest")
    for name, rec in doc["files"].items():
        p = on_disk.get(name)
        if p is None:
            bad.append(f"{name}: named by the manifest but not on disk")
        elif hashlib.sha256(p.read_bytes()).hexdigest() != rec["sha256"]:
            bad.append(f"{name}: hash differs from the manifest")
    # The holder's signature names the manifest by size and sha256; the composite is verified by the agent at
    # startup with persist's holder verifier (it needs the engine). Here: the file must name these exact bytes.
    bad += holder_signing.structural_problems(DOMAIN, MANIFEST, HYBRID, holder_signing.pinned_holders())
    for b in bad:
        print(f"  {b}")
    if not bad:
        print(f"hashes ok over {len(doc['files'])} files; the holder's signature names this manifest (verified at agent startup)")
    return 1 if bad else 0


HYBRID = MANIFEST.with_name("accord_manifest.hybrid.json")
DOMAIN = "ciris.accord_manifest.v2"
PREIMAGE_NAME = "accord_manifest.preimage.bin"


def prepare_signing(out_dir: pathlib.Path, key_label: str = "A1") -> int:
    """Freeze the manifest and write what the holder signs (a holder's key never sits on a build machine)."""
    # A rebuild that changes the bytes voids the signature file, so it goes with them; one that changes nothing
    # leaves both. --as-is: the bytes on disk, unchanged, whatever a rebuild would say.
    if "--as-is" not in sys.argv:
        print(f"manifest {'rewritten (unsigned)' if freeze() else 'already up to date'}: {MANIFEST}")
    return holder_signing.prepare(DOMAIN, MANIFEST, out_dir / PREIMAGE_NAME, key_label)


def attach_signature(signer_json: str, preimage_path: pathlib.Path, key_label: str = "A1") -> int:
    """Check the sign-bytes output and write the holder's signature beside the manifest."""
    return holder_signing.attach(DOMAIN, MANIFEST, HYBRID, preimage_path, signer_json, key_label)


def check_signature() -> int:
    return holder_signing.check_signature(DOMAIN, MANIFEST, HYBRID)


def sign_manifest() -> int:
    """Freeze, sign through ciris-server's hardware path on this machine, attach, verify. A failure restores the tree."""
    import tempfile

    prior_manifest = MANIFEST.read_bytes()
    prior_hybrid = HYBRID.read_bytes() if HYBRID.exists() else None
    MANIFEST.write_bytes(build())
    HYBRID.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="accord-preimage-") as tmp:
        rc = holder_signing.sign_here(DOMAIN, MANIFEST, HYBRID, pathlib.Path(tmp) / PREIMAGE_NAME)
    if rc != 0:
        MANIFEST.write_bytes(prior_manifest)
        if prior_hybrid is None:
            HYBRID.unlink(missing_ok=True)
        else:
            HYBRID.write_bytes(prior_hybrid)
        print("FAIL: not signed; the previous manifest is restored")
        return 1
    print("done: commit ciris_engine/data/seed/accord_manifest.json and accord_manifest.hybrid.json")
    return 0


def _signer_json(arg: str) -> str:
    return sys.stdin.read() if arg == "-" else pathlib.Path(arg).read_text(encoding="utf-8")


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
    if "--check" in sys.argv:
        return check()
    if "--check-signature" in sys.argv:
        return check_signature()
    if "--prepare" in sys.argv:
        i = sys.argv.index("--prepare")
        given = sys.argv[i + 1] if len(sys.argv) > i + 1 and not sys.argv[i + 1].startswith("--") else None
        return prepare_signing(pathlib.Path(given) if given else ROOT / "accord-ceremony", key_label)
    if "--attach" in sys.argv:
        source, preimage = holder_signing.opt("--attach"), holder_signing.opt("--preimage")
        if not source or not preimage:
            print("usage: regen_accord_manifest.py --attach <signed.json|-> --preimage <file>")
            return 1
        return attach_signature(_signer_json(source), pathlib.Path(preimage), key_label)
    print("usage: regen_accord_manifest.py --check | --prepare [dir] | --attach <signed.json|-> --preimage <file> | --check-signature | --sign ...")
    print("  (the 2025 WA root that signed this manifest is retired; an accord holder signs it, CC 3.1.2)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
