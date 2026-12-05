"""An accord holder signs a shipped manifest: the prepare / attach / check steps both manifest tools share.

The holder's keys never touch this code. ``prepare`` writes the exact bytes to sign and prints the command; the
holder runs ``ciris-server accord sign-bytes`` (which signs the file's bytes exactly as read: no domain wrapping,
no canonicalisation, no newline handling); ``attach`` checks that tool's JSON output against what was prepared and
writes the signature file the agent verifies at boot.

What is signed (ciris_engine/logic/utils/holder_manifest_signature.py, Persist 2026-12-04):
message = sha256(JCS({domain, manifest_sha256, manifest_size, signer_identity})), 32 bytes;
preimage = b"ciris.signing_domain/v1\\0" + u32le(len(tag)) + tag + message (84 bytes accord, 86 template).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
from typing import Any, List, Optional

ROOT = pathlib.Path(__file__).resolve().parents[2]

#: The hardware signing verb (ciris-server 0.6) and its output members.
SIGN_VERB = ("accord", "sign-bytes")

#: --check-signature results.
VERIFIED, REFUSED, COULD_NOT_VERIFY = 0, 1, 2


def _hms() -> Any:
    sys.path.insert(0, str(ROOT))
    from ciris_engine.logic.utils import holder_manifest_signature

    return holder_manifest_signature


def _engine_message(domain: str, sha256_hex: str, size: int, signer: str) -> Optional[bytes]:
    """The Engine's own message for these members, when a ciris-server with the call is installed. None otherwise."""
    name = {"ciris.accord_manifest.v2": "accord_manifest_v2_message", "ciris.identity_template.v1": "identity_template_v1_message"}[domain]
    try:
        import ciris_server  # type: ignore[import-untyped,import-not-found,unused-ignore]
    except Exception:  # noqa: BLE001
        return None
    call = getattr(ciris_server, name, None)
    if call is not None:
        return bytes(call(sha256_hex, size, signer))
    engine_type = getattr(ciris_server, "Engine", None)
    if engine_type is None or getattr(engine_type, name, None) is None:
        return None
    # 0.6.0: the builders are Engine methods. A throwaway engine on an empty database in a temporary home answers;
    # it holds no key and nothing of the operator's home is read or written.
    import tempfile

    prior_home = os.environ.get("CIRIS_HOME")
    with tempfile.TemporaryDirectory(prefix="manifest-message-") as tmp:
        os.environ["CIRIS_HOME"] = tmp
        try:
            engine = engine_type(f"sqlite:///{tmp}/message.db", "manifest-message-probe")
            return bytes(getattr(engine, name)(sha256_hex, size, signer))
        finally:
            if prior_home is None:
                os.environ.pop("CIRIS_HOME", None)
            else:
                os.environ["CIRIS_HOME"] = prior_home
            reset = getattr(ciris_server, "reset_engine", None)
            if reset is not None:
                try:
                    reset()
                except Exception:  # noqa: BLE001 - the answer is already in hand
                    pass


def sign_command(key_label: str, signer: str, preimage_path: pathlib.Path, server_bin: str = "ciris-server") -> List[str]:
    """The exact sign-bytes command line; the seed path is the holder's to fill in."""
    return [server_bin, *SIGN_VERB, "--key-id", key_label, "--mldsa-seed", "<path to the ML-DSA seed>",
            "--in", str(preimage_path), "--identity-ref", signer]


def prepare(domain: str, manifest: pathlib.Path, preimage_path: pathlib.Path, key_label: str = "A1") -> int:
    """Write the BINARY preimage file (no trailing newline) and print everything the holder needs to check it."""
    hms = _hms()
    signer = hms.ACCORD_HOLDERS.get(key_label)
    if signer is None:
        print(f"FAIL: {key_label!r} is not an accord holder {sorted(hms.ACCORD_HOLDERS)}")
        return 1
    body = manifest.read_bytes()
    sha256_hex, size = hashlib.sha256(body).hexdigest(), len(body)
    message = hms.mirror_message(domain, sha256_hex, size, signer)
    from_engine = _engine_message(domain, sha256_hex, size, signer)
    if from_engine is not None and from_engine != message:
        print(f"FAIL: the engine's message ({from_engine.hex()}) and this tool's ({message.hex()}) differ; nothing written")
        return 1
    preimage = hms.signing_preimage(domain, message)
    preimage_path.parent.mkdir(parents=True, exist_ok=True)
    preimage_path.write_bytes(preimage)
    print(f"manifest:      {manifest}")
    print(f"  sha256:      {sha256_hex}")
    print(f"  size:        {size}")
    print(f"signer:        {key_label}  {signer}")
    print(f"statement JCS: {hms.manifest_statement_jcs(domain, sha256_hex, size, signer).decode('utf-8')}")
    print(f"message:       {message.hex()}  (32 bytes: sha256 of the JCS)")
    print(f"  engine:      {'agrees' if from_engine is not None else 'not cross-checked (no ciris-server with the call here)'}")
    print(f"preimage:      {preimage.hex()}  ({len(preimage)} bytes)")
    print(f"preimage file: {preimage_path}")
    print(f"  sha256:      {hashlib.sha256(preimage).hexdigest()}")
    print("sign it (the tool signs the file's bytes exactly as read):")
    print("  " + " ".join(sign_command(key_label, signer, preimage_path)) + " [--pin-stdin] [--piv-slot 9c] [--module <libykcs11>] > signed.json")
    print("then: --attach signed.json --preimage " + str(preimage_path))
    return 0


def attach(
    domain: str, manifest: pathlib.Path, sig_path: pathlib.Path, preimage_path: pathlib.Path, signer_json: str,
    key_label: str = "A1",
) -> int:
    """Check the sign-bytes output against what was prepared, then write the signature file. Refuses by name."""
    hms = _hms()
    signer = hms.ACCORD_HOLDERS.get(key_label)
    if signer is None:
        print(f"FAIL (signer): {key_label!r} is not an accord holder {sorted(hms.ACCORD_HOLDERS)}")
        return 1
    try:
        out = json.loads(signer_json)
        if not isinstance(out, dict):
            raise ValueError("not an object")
    except ValueError:
        print("FAIL (output): the signer's output is not one JSON object")
        return 1
    try:
        preimage = preimage_path.read_bytes()
    except OSError as exc:
        print(f"FAIL (preimage file): cannot read {preimage_path} ({type(exc).__name__})")
        return 1
    body = manifest.read_bytes()
    expected = hms.signing_preimage(domain, hms.mirror_message(domain, hashlib.sha256(body).hexdigest(), len(body), signer))
    if preimage != expected:
        print("FAIL (manifest): the manifest on disk no longer has the sha256/size the preimage was built from; prepare again")
        return 1
    if out.get("sha256") != hashlib.sha256(preimage).hexdigest():
        print(f"FAIL (sha256): the signer signed {out.get('sha256')!r}, not the prepared preimage file ({hashlib.sha256(preimage).hexdigest()})")
        return 1
    if out.get("identity_ref") != signer:
        print(f"FAIL (identity_ref): the signer signed as {out.get('identity_ref')!r}, not {key_label} ({signer})")
        return 1
    if out.get("alg") != hms.SIGNATURE_ALG:
        print(f"FAIL (alg): {out.get('alg')!r} is not {hms.SIGNATURE_ALG}")
        return 1
    signature_b64 = out.get("composite_signature_base64")
    try:
        raw = base64.b64decode(signature_b64, validate=True) if isinstance(signature_b64, str) else b""
    except (binascii.Error, ValueError):
        print("FAIL (signature): composite_signature_base64 is not standard base64")
        return 1
    if len(raw) != hms.SIGNATURE_LEN:
        print(f"FAIL (signature): {len(raw)} bytes is not a {hms.SIGNATURE_LEN}-byte {hms.SIGNATURE_ALG} signature")
        return 1
    sig_path.write_text(json.dumps(hms.signature_document(domain, body, signer, signature_b64), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {sig_path}: {key_label}'s signature over {manifest.name} ({len(body)} bytes); verify with --check-signature")
    return 0


def structural_problems(domain: str, manifest: pathlib.Path, sig_path: pathlib.Path, holders: dict) -> List[str]:
    """What can be checked with no engine and no agent dependencies: the file names these bytes and a pinned holder."""
    if not sig_path.exists():
        return [f"no {sig_path.name}"]
    try:
        doc = json.loads(sig_path.read_text(encoding="utf-8"))
    except ValueError:
        return [f"{sig_path.name} is not JSON"]
    body, bad = manifest.read_bytes(), []
    if doc.get("signature_alg") != "ML-DSA-65-Ed25519" or not doc.get("signature"):
        bad.append("the signature file is not one ML-DSA-65-Ed25519 composite (the earlier two-signature form is not accepted)")
    if doc.get("signer_identity") not in holders.values():
        bad.append(f"signature names signer {doc.get('signer_identity')!r}, not a pinned accord holder reference")
    if doc.get("domain") != domain:
        bad.append(f"domain {doc.get('domain')!r} is not {domain}")
    if doc.get("manifest_size") != len(body) or doc.get("manifest_sha256") != hashlib.sha256(body).hexdigest():
        bad.append("the signature is over a different manifest (size or sha256 differs): prepare and sign again")
    return bad


def pinned_holders() -> dict:
    """The pinned holders (label -> reference), read from source: runs where the agent's deps aren't installed."""
    import ast

    src = (ROOT / "ciris_engine" / "logic" / "utils" / "holder_manifest_signature.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "ACCORD_HOLDERS" for t in node.targets):
            return dict(ast.literal_eval(node.value))
    raise RuntimeError("ACCORD_HOLDERS not found in holder_manifest_signature.py")


#: Run in a scratch home: a real engine verifies the signature with persist's holder verifier.
_SCRATCH_VERIFY = (
    "import os, pathlib\n"
    "from ciris_engine.logic.persistence.db.core import initialize_database\n"
    "from ciris_engine.logic.persistence.models import graph as g\n"
    "from ciris_engine.logic.utils.holder_manifest_signature import verify_holder_signature\n"
    "initialize_database(db_path=os.environ['CIRIS_DB_PATH'])\n"
    "m, s = pathlib.Path(os.environ['HOLDER_MANIFEST']), pathlib.Path(os.environ['HOLDER_SIGNATURE'])\n"
    "print('HOLDER_SIGNATURE_VERIFIED', verify_holder_signature(g.get_persist_engine(), os.environ['HOLDER_DOMAIN'], m.read_bytes(), s))\n"
)

#: Every data-path key the agent resolves, pinned to the scratch home so the check can never open the operator's
#: live install (~/ciris/.env wins otherwise).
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


def holder_verifier_available() -> bool:
    """Whether the installed ciris-server has persist's holder verifier (0.6)."""
    try:
        import ciris_server  # type: ignore[import-untyped,import-not-found,unused-ignore]
    except Exception:  # noqa: BLE001
        return False
    return any(
        getattr(o, "verify_accord_holder_signature", None) is not None for o in (ciris_server, getattr(ciris_server, "Engine", None))
    )


def check_signature(domain: str, manifest: pathlib.Path, sig_path: pathlib.Path) -> int:
    """Verify the written file through a real engine. 0 verified, 1 refused, 2 could not verify for lack of an engine."""
    bad = structural_problems(domain, manifest, sig_path, pinned_holders())
    for line in bad:
        print(f"FAIL: {line}")
    if bad:
        return REFUSED
    if not holder_verifier_available():
        print(
            "COULD NOT VERIFY: the installed ciris-server has no verify_accord_holder_signature (it needs 0.6). "
            "The file names this manifest and a pinned holder; the signature itself was NOT checked."
        )
        return COULD_NOT_VERIFY
    with tempfile.TemporaryDirectory(prefix="holder-signature-verify-") as home:
        env = dict(os.environ)
        for key, rel in _DATA_PATH_KEYS.items():
            env[key] = str(pathlib.Path(home) / rel) if rel else home
        env.update(CIRIS_FORCE_FIRST_RUN="1", HOLDER_MANIFEST=str(manifest), HOLDER_SIGNATURE=str(sig_path), HOLDER_DOMAIN=domain)
        (pathlib.Path(home) / "data").mkdir()
        (pathlib.Path(home) / "logs").mkdir()
        proc = subprocess.run([sys.executable, "-c", _SCRATCH_VERIFY], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        db_in_scratch = (pathlib.Path(home) / "data" / "ciris_engine.db").exists()
        if proc.returncode != 0 or "HOLDER_SIGNATURE_VERIFIED" not in proc.stdout or not db_in_scratch:
            print("FAIL: a real engine did not verify the holder's signature in a scratch home")
            if not db_in_scratch:
                print("  (the engine did not open its database under the scratch home)")
            print("\n".join(proc.stderr.strip().splitlines()[-15:]))
            return REFUSED
    print("verified: a real engine accepts the holder's signature over this manifest")
    return VERIFIED


KNOWN_FLAGS = frozenset(
    {"--check", "--check-signature", "--prepare", "--as-is", "--attach", "--preimage", "--sign", "--key-id",
     "--server-bin", "--mldsa-seed", "--usb", "--piv-slot", "--module", "--pin-stdin"}
)


def refuse_unknown_flags(doc: str) -> Optional[int]:
    """`--help` prints the tool's text; a flag the tool does not know stops it. Neither may fall through to a run
    that rewrites a manifest (0.6.0 candidate run, 2026-12-04: `--help` rebuilt the template manifest)."""
    flags = [a for a in sys.argv[1:] if a.startswith("-") and a != "-"]
    if "-h" in flags or "--help" in flags:
        print(doc)
        return 0
    unknown = [a for a in flags if a not in KNOWN_FLAGS]
    if unknown:
        print(f"FAIL: unknown option {unknown[0]!r}; nothing was read or written (--help lists the options)")
        return 2
    return None


def opt(name: str) -> Optional[str]:
    if name in sys.argv:
        i = sys.argv.index(name)
        if len(sys.argv) > i + 1:
            return sys.argv[i + 1]
    return None


def sign_here(domain: str, manifest: pathlib.Path, sig_path: pathlib.Path, preimage_path: pathlib.Path) -> int:
    """prepare, run sign-bytes on this machine, attach, check. Needs --server-bin and --mldsa-seed (passed through, never read)."""
    server_bin, seed, usb, key_label = opt("--server-bin"), opt("--mldsa-seed"), opt("--usb"), opt("--key-id") or "A1"
    if not server_bin or bool(seed) == bool(usb):
        print("usage: --sign --server-bin <ciris-server> (--mldsa-seed <path> | --usb <dir>) [--key-id A1|B1|C1] [--piv-slot 9c] [--module <libykcs11>] [--pin-stdin]")
        print("  (the ML-DSA-65 half: the genesis seed file, or a USB-wrapped key; exactly one. Ed25519 is the YubiKey)")
        print("  (without them: --prepare, run the printed command yourself, then --attach)")
        return 1
    if prepare(domain, manifest, preimage_path, key_label) != 0:
        return 1
    signer = _hms().ACCORD_HOLDERS[key_label]
    half = ["--mldsa-seed", seed] if seed else ["--usb", str(usb)]
    cmd = [server_bin, *SIGN_VERB, "--key-id", key_label, *half, "--in", str(preimage_path), "--identity-ref", signer]
    for flag in ("--module", "--piv-slot"):
        val = opt(flag)
        if val:
            cmd += [flag, val]
    if "--pin-stdin" in sys.argv:
        cmd.append("--pin-stdin")
    print(f"{key_label} signs next: enter the YubiKey PIN and touch the key when asked", file=sys.stderr)
    try:
        # stdin and stderr stay on the terminal for the PIN prompt; only the JSON comes back.
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"FAIL: could not run the signer ({type(exc).__name__})")
        return 1
    if proc.returncode != 0:
        print(f"FAIL: the signer exited {proc.returncode}")
        return 1
    if attach(domain, manifest, sig_path, preimage_path, proc.stdout, key_label) != 0:
        return 1
    return 1 if check_signature(domain, manifest, sig_path) == REFUSED else 0
