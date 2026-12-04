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

    python3 tools/dev/regen_accord_manifest.py [--check]

--check verifies the hashes and that A1's signature names this manifest, without writing.

An accord holder (A1, B1 or C1) signs on the holder's own machine, keys never leaving
the YubiKey and the USB drive:

    python3 tools/dev/regen_accord_manifest.py --sign \
        --server-bin <ciris-server> --usb <holder usb dir> [--key-id A1|B1|C1] [--module <ykcs11.so>]
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[2]
# Import this checkout's ciris_engine, never an installed copy: the startup
# check and the statement it signs must be the ones this tree ships.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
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
    prev = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    doc = {
        # The served edition (constants.DEFAULT_CORPUS_EDITION).
        "version": "1.3",
        "files": {name: {"sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for name, p in manifest_files().items()},
        "signed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "signer": "accord holder",
    }
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _manifest_signers() -> tuple:
    """The pinned holder set, read from source: --check runs where the agent's deps aren't installed."""
    import ast

    src = (ROOT / "ciris_engine" / "logic" / "utils" / "accord_manifest_hybrid.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "ACCORD_MANIFEST_SIGNERS" for t in node.targets):
            return tuple(ast.literal_eval(node.value))
    raise RuntimeError("ACCORD_MANIFEST_SIGNERS not found in accord_manifest_hybrid.py")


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
    # The holder's signature names the manifest by size and sha256; the composite is
    # verified by the agent at startup against the holder's directory record (it
    # needs the engine). Here: the statement must name these exact bytes.
    sig = json.loads(HYBRID.read_text(encoding="utf-8"))
    body = MANIFEST.read_bytes()
    signers = _manifest_signers()
    if sig.get("signature_alg") != SIGNATURE_ALG or not sig.get("signature"):
        bad.append(f"the signature file is not one {SIGNATURE_ALG} composite (the earlier two-signature form is not accepted): re-run --sign")
    if sig.get("signer_identity") not in signers:
        bad.append(f"signature names signer {sig.get('signer_identity')!r}, not an accord holder {signers}")
    if sig.get("manifest_size") != len(body) or sig.get("manifest_sha256") != hashlib.sha256(body).hexdigest():
        bad.append("the holder's signature is over a different manifest (size or sha256 differs): re-run --sign")
    for b in bad:
        print(f"  {b}")
    if not bad:
        print(f"hashes ok over {len(doc['files'])} files; {sig.get('signer_identity')}'s signature names this manifest (verified at agent startup)")
    return 1 if bad else 0


HYBRID = MANIFEST.with_name("accord_manifest.hybrid.json")

#: PROVISIONAL (2026-12-04): the server's hardware signing path still makes the two-signature pair; its composite
#: form is not built. This is the call and the output this tool expects once it is; change both here when Server
#: publishes the real shape. Until then --sign cannot succeed and --attach takes a signature made elsewhere.
SIGNER_SUBCOMMAND = ("accord", "sign-composite")
SIGNER_OUTPUT_KEY = "composite_signature_base64"
SIGNATURE_ALG = "ML-DSA-65-Ed25519"
SIGNATURE_LEN = 3373


def prepare_signing(out_dir: pathlib.Path) -> int:
    """Write what the holder signs, for the ceremony device (a holder's key never sits on a build machine).

    One composite signature (ML-DSA-65-Ed25519) under the domain ciris.accord_manifest.v2 over the 32-byte
    statement digest.
    """
    # Freeze the bytes the holder will sign: build once, write, and never rebuild
    # before --attach (build() stamps signed_at). A stale signature file
    # would not cover these bytes, so it goes.
    MANIFEST.write_bytes(build())
    if HYBRID.exists():
        HYBRID.unlink()
    from ciris_engine.logic.utils.accord_manifest_hybrid import ACCORD_MANIFEST_DOMAIN, accord_manifest_signed_bytes

    out_dir.mkdir(parents=True, exist_ok=True)
    signed = accord_manifest_signed_bytes(MANIFEST.read_bytes(), "A1")
    (out_dir / "accord_manifest.signed.bin").write_bytes(signed)
    print(f"wrote {out_dir / 'accord_manifest.signed.bin'} (32 bytes: sha256 of the JCS statement, {signed.hex()})")
    print(f"sign it with A1: one {SIGNATURE_ALG} composite under the domain {ACCORD_MANIFEST_DOMAIN}")
    print("then: regen_accord_manifest.py --attach <signature_b64>")
    return 0


def attach_signature(signature_b64: str, signer: str = "A1") -> int:
    """Write the holder's composite signature beside the manifest; the agent verifies it at startup."""
    try:
        raw = base64.b64decode(signature_b64, validate=True)
    except ValueError:
        print("FAIL: the signature is not base64")
        return 1
    if len(raw) != SIGNATURE_LEN:
        print(f"FAIL: the signature is {len(raw)} bytes, not a {SIGNATURE_LEN}-byte {SIGNATURE_ALG} composite")
        return 1
    from ciris_engine.logic.utils.accord_manifest_hybrid import accord_manifest_statement

    statement = accord_manifest_statement(MANIFEST.read_bytes(), signer)
    doc = {
        "domain": statement["domain"],
        "signer_identity": signer,
        "manifest_sha256": statement["manifest_sha256"],
        "manifest_size": statement["manifest_size"],
        "signature_alg": SIGNATURE_ALG,
        "signature": signature_b64,
    }
    HYBRID.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {HYBRID}; the agent verifies it against {signer}'s directory record when the engine starts")
    return 0


#: The startup check, run in a scratch home: the real engine resolves A1 and
#: verifies the composite signature exactly as every agent will at boot.
_SCRATCH_VERIFY = (
    "from ciris_engine.logic.persistence.db.core import initialize_database\n"
    "from ciris_engine.logic.persistence.models import graph as g\n"
    "from ciris_engine.logic.utils.accord_manifest_hybrid import verify_accord_manifest_hybrid\n"
    "import os\n"
    "initialize_database(db_path=os.environ['CIRIS_DB_PATH'])\n"
    "assert verify_accord_manifest_hybrid(g.get_persist_engine()) is True\n"
    "print('HOLDER_HYBRID_VERIFIED')\n"
)

#: Every data-path key the agent resolves, pinned to the scratch home so the
#: check can never open the operator's live install (~/ciris/.env wins otherwise).
_DATA_PATH_KEYS = {
    "CIRIS_HOME": "",
    "CIRIS_DATA_DIR": "data",
    "CIRIS_DB_PATH": "data/ciris_engine.db",
    "SECRETS_DB_PATH": "data/secrets.db",
    "CIRIS_SECRETS_DB_PATH": "data/secrets.db",
    "AUDIT_LOG_PATH": "data/audit.jsonl",
    "CIRIS_AUDIT_DB_PATH": "data/audit.db",
    "CIRIS_LOG_DIR": "logs",
}


def verify_in_scratch_home() -> int:
    """Boot the engine in a throwaway home and run the startup signature check."""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory(prefix="accord-a1-verify-") as home:
        env = dict(os.environ)
        for key, rel in _DATA_PATH_KEYS.items():
            env[key] = str(pathlib.Path(home) / rel) if rel else home
        env["CIRIS_FORCE_FIRST_RUN"] = "1"
        (pathlib.Path(home) / "data").mkdir()
        (pathlib.Path(home) / "logs").mkdir()
        proc = subprocess.run(
            [sys.executable, "-c", _SCRATCH_VERIFY], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300
        )
        db_in_scratch = (pathlib.Path(home) / "data" / "ciris_engine.db").exists()
        ok = proc.returncode == 0 and "HOLDER_HYBRID_VERIFIED" in proc.stdout and db_in_scratch
        if not ok:
            print("FAIL: the startup check did not verify the holder's signature in a scratch home")
            if not db_in_scratch:
                print("  (the engine did not open its database under the scratch home)")
            print("\n".join(proc.stderr.strip().splitlines()[-15:]))
            return 1
    print("verified: the agent's startup check resolves the holder and accepts the signature")
    return 0


def _opt(name: str) -> Optional[str]:
    if name in sys.argv:
        i = sys.argv.index(name)
        if len(sys.argv) > i + 1:
            return sys.argv[i + 1]
    return None


def sign_manifest() -> int:
    """Sign the manifest with a holder's key on this machine, through ciris-server's hardware signing path.

    The keys never pass through Python: the server binary opens the holder's
    key (YubiKey over PKCS#11 and the USB drive) and returns one composite
    signature under the domain ciris.accord_manifest.v2. This side freezes
    the bytes, has A1 sign a short statement of their digest, checks the returned digest, attaches, then re-runs the agent's
    own startup check in a scratch home. Any failure puts the previous
    manifest back, so the tree is never left in a state that fails to boot.
    """
    import subprocess

    from ciris_engine.logic.utils.accord_manifest_hybrid import ACCORD_MANIFEST_SIGNERS

    server_bin, usb = _opt("--server-bin"), _opt("--usb")
    key_id = _opt("--key-id") or "A1"
    if key_id not in ACCORD_MANIFEST_SIGNERS:
        print(f"FAIL: {key_id!r} is not an accord holder {ACCORD_MANIFEST_SIGNERS}")
        return 1
    if not server_bin or not usb:
        print("usage: regen_accord_manifest.py --sign --server-bin <ciris-server> --usb <dir> [--key-id A1|B1|C1] [--module <ykcs11.so>]")
        return 1
    prior_manifest = MANIFEST.read_bytes()
    prior_hybrid = HYBRID.read_bytes() if HYBRID.exists() else None

    def restore(why: str) -> int:
        MANIFEST.write_bytes(prior_manifest)
        if prior_hybrid is None:
            HYBRID.unlink(missing_ok=True)
        else:
            HYBRID.write_bytes(prior_hybrid)
        print(f"FAIL: {why}; the previous manifest is restored")
        return 1

    import tempfile

    from ciris_engine.logic.utils.accord_manifest_hybrid import (
        ACCORD_MANIFEST_DOMAIN,
        accord_manifest_signed_bytes,
        accord_manifest_statement,
    )

    body = build()
    MANIFEST.write_bytes(body)
    HYBRID.unlink(missing_ok=True)
    print(f"manifest frozen: {len(body)} bytes, sha256 {hashlib.sha256(body).hexdigest()}")
    # The holder signs a short statement of the manifest's digest: a hardware key
    # refuses multi-KB inputs (CKR_DATA_LEN_RANGE, CIRISVerify#113).
    statement = accord_manifest_statement(body, key_id)
    signed = accord_manifest_signed_bytes(body, key_id)
    digest = hashlib.sha256(signed).hexdigest()
    print(f"statement: {json.dumps(statement, sort_keys=True)}")
    print(f"{key_id} signs sha256(JCS(statement)) = {signed.hex()}")
    print(f"{key_id} signs next: enter the YubiKey PIN and touch the key when asked", file=sys.stderr)
    tmp = tempfile.NamedTemporaryFile(prefix="accord-statement-", suffix=".bin", delete=False)
    tmp.write(signed)
    tmp.close()
    statement_path = pathlib.Path(tmp.name)

    cmd = [server_bin, *SIGNER_SUBCOMMAND, "--key-id", key_id, "--domain", ACCORD_MANIFEST_DOMAIN]
    cmd += ["--usb", usb, "--in", str(statement_path)]
    for flag in ("--module", "--piv-slot"):
        val = _opt(flag)
        if val:
            cmd += [flag, val]
    try:
        # stdin and stderr stay on the terminal for the PIN prompt; only the JSON comes back.
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return restore(f"could not run the signer ({type(exc).__name__})")
    finally:
        statement_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        return restore(f"the signer exited {proc.returncode}")
    try:
        out = json.loads(proc.stdout)
        out_key_id, got = out["key_id"], out["sha256"]
        signature_b64 = out[SIGNER_OUTPUT_KEY]
    except (ValueError, KeyError, TypeError):
        return restore("the signer's output is not the expected JSON")
    if out_key_id != key_id:
        return restore(f"the signer signed as {out_key_id!r}, not {key_id}")
    if got != digest or MANIFEST.read_bytes() != body:
        return restore("the signed bytes are not the frozen manifest's statement")
    if attach_signature(signature_b64, signer=key_id) != 0:
        return restore("the signature did not attach")
    if verify_in_scratch_home() != 0:
        return restore("the agent's startup check refused the signature")
    print("done: commit ciris_engine/data/seed/accord_manifest.json and accord_manifest.hybrid.json")
    return 0


def main() -> int:
    if "--sign" in sys.argv:
        return sign_manifest()
    if "--check" in sys.argv:
        return check()
    if "--prepare" in sys.argv:
        i = sys.argv.index("--prepare")
        return prepare_signing(pathlib.Path(sys.argv[i + 1]) if len(sys.argv) > i + 1 else ROOT / "accord-ceremony")
    if "--attach" in sys.argv:
        i = sys.argv.index("--attach")
        return attach_signature(sys.argv[i + 1])
    print("usage: regen_accord_manifest.py --check | --sign --server-bin <ciris-server> --usb <dir>")
    print("  (the 2025 WA root that signed this manifest is retired; A1 signs it, CC 3.1.2)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
