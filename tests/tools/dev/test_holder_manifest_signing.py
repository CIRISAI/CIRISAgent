"""The manifest tools' signing steps: prepare -> `ciris-server accord sign-bytes` -> attach -> check.

One composite signature (ML-DSA-65-Ed25519) by an accord holder over the binary preimage file, exactly as read.
The holder's keys never reach Python: the tests stand a fixture in for the sign-bytes tool and verify what was
attached with the agent's own verifier over the persist-62 fake.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import stat
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from ciris_engine.logic.utils import holder_manifest_signature as hms
from tests.fixtures.composite_engine import CompositeEngine
from tools.dev import holder_signing

ROOT = Path(__file__).resolve().parents[3]
ACCORD, TEMPLATE = "ciris.accord_manifest.v2", "ciris.identity_template.v1"
A1, B1 = hms.ACCORD_HOLDERS["A1"], hms.ACCORD_HOLDERS["B1"]
BODY = b'{"files":{},"signed_at":"2026-12-04T00:00:00Z"}\n'


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / f"tools/dev/{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def files(tmp_path: Path) -> Dict[str, Path]:
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(BODY)
    return {"manifest": manifest, "sig": tmp_path / "manifest.hybrid.json", "preimage": tmp_path / "out" / "m.preimage.bin"}


def _sign_bytes_output(engine: CompositeEngine, preimage: bytes, signer: str = A1, **override: Any) -> str:
    """What `ciris-server accord sign-bytes` prints: one JSON object."""
    out = {
        "key_id": hms.holder_label(signer),
        "identity_ref": signer,
        "alg": "ML-DSA-65-Ed25519",
        "composite_signature_base64": base64.b64encode(engine.sign_bytes_as(signer, preimage)).decode(),
        "composite_public_key_base64": base64.b64encode(b"k" * 32).decode(),
        "sha256": hashlib.sha256(preimage).hexdigest(),
    }
    return json.dumps({**out, **override})


@pytest.mark.parametrize("domain, length", [(ACCORD, 84), (TEMPLATE, 86)])
def test_prepare_sign_attach_round_trip_verifies(files, capsys, domain: str, length: int) -> None:
    engine = CompositeEngine("node-key").seat_holder(A1)
    assert holder_signing.prepare(domain, files["manifest"], files["preimage"]) == 0
    preimage = files["preimage"].read_bytes()
    printed = capsys.readouterr().out
    message = hms.mirror_message(domain, hashlib.sha256(BODY).hexdigest(), len(BODY), A1)
    assert len(preimage) == length and preimage == hms.signing_preimage(domain, message), "binary, no trailing newline"
    for shown in (
        str(files["preimage"]), hashlib.sha256(preimage).hexdigest(), message.hex(), preimage.hex(),
        hms.manifest_statement_jcs(domain, hashlib.sha256(BODY).hexdigest(), len(BODY), A1).decode(),
        hashlib.sha256(BODY).hexdigest(), str(len(BODY)), A1,
        f"ciris-server accord sign-bytes --key-id A1 --mldsa-seed <path to the ML-DSA seed> --in {files['preimage']} --identity-ref {A1}",
    ):
        assert shown in printed, shown

    assert holder_signing.attach(domain, files["manifest"], files["sig"], files["preimage"], _sign_bytes_output(engine, preimage)) == 0
    doc = json.loads(files["sig"].read_text())
    assert set(doc) == {"domain", "signer_identity", "manifest_sha256", "manifest_size", "signature_alg", "signature"}
    assert doc["signer_identity"] == A1 and doc["domain"] == domain
    assert hms.verify_holder_signature(engine, domain, BODY, files["sig"]) == "A1"
    assert holder_signing.structural_problems(domain, files["manifest"], files["sig"], holder_signing.pinned_holders()) == []


def _prepared(files) -> bytes:
    assert holder_signing.prepare(ACCORD, files["manifest"], files["preimage"]) == 0
    return files["preimage"].read_bytes()


@pytest.mark.parametrize(
    "check, override",
    [
        ("sha256", {"sha256": "0" * 64}),
        ("identity_ref", {"identity_ref": B1}),
        ("identity_ref", {"identity_ref": "A1"}),
        ("alg", {"alg": "Ed25519"}),
        ("signature", {"composite_signature_base64": base64.b64encode(b"e" * 64).decode()}),
        ("signature", {"composite_signature_base64": base64.urlsafe_b64encode(b"\xfb\xff" * 1687).decode()[:-1]}),
        ("signature", {"composite_signature_base64": None}),
    ],
)
def test_attach_refuses_by_name_and_writes_nothing(files, capsys, check: str, override: Dict[str, Any]) -> None:
    engine = CompositeEngine("node-key").seat_holder(A1)
    preimage = _prepared(files)
    capsys.readouterr()
    rc = holder_signing.attach(ACCORD, files["manifest"], files["sig"], files["preimage"], _sign_bytes_output(engine, preimage, **override))
    assert rc == 1 and f"FAIL ({check})" in capsys.readouterr().out
    assert not files["sig"].exists()


def test_attach_refuses_when_the_manifest_moved_after_prepare(files, capsys) -> None:
    engine = CompositeEngine("node-key").seat_holder(A1)
    preimage = _prepared(files)
    files["manifest"].write_bytes(BODY + b" ")
    capsys.readouterr()
    assert holder_signing.attach(ACCORD, files["manifest"], files["sig"], files["preimage"], _sign_bytes_output(engine, preimage)) == 1
    assert "FAIL (manifest)" in capsys.readouterr().out and not files["sig"].exists()


def test_attach_refuses_a_preimage_file_for_the_other_domain(files, capsys) -> None:
    engine = CompositeEngine("node-key").seat_holder(A1)
    assert holder_signing.prepare(TEMPLATE, files["manifest"], files["preimage"]) == 0
    preimage = files["preimage"].read_bytes()
    capsys.readouterr()
    assert holder_signing.attach(ACCORD, files["manifest"], files["sig"], files["preimage"], _sign_bytes_output(engine, preimage)) == 1
    assert "FAIL (manifest)" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["not json", "[]", ""])
def test_attach_refuses_output_that_is_not_one_object(files, capsys, text: str) -> None:
    _prepared(files)
    capsys.readouterr()
    assert holder_signing.attach(ACCORD, files["manifest"], files["sig"], files["preimage"], text) == 1
    assert "FAIL (output)" in capsys.readouterr().out


def test_a_non_holder_label_is_refused(files, capsys) -> None:
    assert holder_signing.prepare(ACCORD, files["manifest"], files["preimage"], "Z9") == 1
    assert not files["preimage"].exists()


def test_prepare_refuses_when_the_engine_disagrees(files, monkeypatch, capsys) -> None:
    monkeypatch.setattr(holder_signing, "_engine_message", lambda *a: b"\x00" * 32)
    assert holder_signing.prepare(ACCORD, files["manifest"], files["preimage"]) == 1
    assert "differ" in capsys.readouterr().out and not files["preimage"].exists()


def test_check_signature_says_when_it_could_not_verify(files, monkeypatch, capsys) -> None:
    engine = CompositeEngine("node-key").seat_holder(A1)
    preimage = _prepared(files)
    assert holder_signing.attach(ACCORD, files["manifest"], files["sig"], files["preimage"], _sign_bytes_output(engine, preimage)) == 0
    monkeypatch.setattr(holder_signing, "holder_verifier_available", lambda: False)
    capsys.readouterr()
    assert holder_signing.check_signature(ACCORD, files["manifest"], files["sig"]) == holder_signing.COULD_NOT_VERIFY
    assert "COULD NOT VERIFY" in capsys.readouterr().out and "NOT checked" not in ""
    files["manifest"].write_bytes(BODY + b" ")
    assert holder_signing.check_signature(ACCORD, files["manifest"], files["sig"]) == holder_signing.REFUSED


def test_the_installed_server_is_reported_honestly() -> None:
    """True only where a ciris-server with persist's holder verifier (0.6) is installed."""
    import ciris_server

    has = any(
        getattr(o, "verify_accord_holder_signature", None) is not None for o in (ciris_server, getattr(ciris_server, "Engine", None))
    )
    assert holder_signing.holder_verifier_available() is has


# ------------------------------------------------------------------------------------------- the two tools


@pytest.fixture(autouse=True)
def _no_real_signer_or_stick(tmp_path, monkeypatch):
    """`--sign` looks for a ciris-server and for a holder's USB stick. A test must never find the real ones: this
    machine may have a holder's stick mounted."""
    empty = tmp_path / "no-volumes"
    empty.mkdir()
    monkeypatch.setattr(holder_signing, "MOUNT_ROOTS", (str(empty),))
    monkeypatch.setattr(holder_signing, "BUILT_SERVER_GLOBS", ())
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.delenv("CIRIS_SERVER_BIN", raising=False)


def _fake_server(tmp_path: Path, engine_secret_ref: str = A1, *, exit_code: int = 0, sha: str = "") -> Path:
    """A stand-in `ciris-server`: checks the verb and flags, signs the file's bytes as read (the fixture composite)."""
    script = tmp_path / "fake-ciris-server"
    script.write_text(
        f"""#!{sys.executable}
import base64, hashlib, hmac, json, sys
args = sys.argv[1:]
assert args[:2] == ["accord", "sign-bytes"], args
if len(args) == 2:  # the tool's probe: a server that has the verb prints its usage and signs nothing
    sys.exit("usage: ciris-server accord sign-bytes --key-id <holder> --usb <dir> --in <file>")
ref = args[args.index("--identity-ref") + 1]
assert args[args.index("--key-id") + 1] in ("A1", "B1", "C1") and "--mldsa-seed" in args, args
data = open(args[args.index("--in") + 1], "rb").read()
if {exit_code}:
    sys.exit({exit_code})
secret = hashlib.sha256(b"fixture-key:" + {engine_secret_ref!r}.encode()).digest()
sig = hashlib.shake_256(hmac.new(secret, data, hashlib.sha256).digest()).digest(3373)
print(json.dumps({{"key_id": args[args.index("--key-id") + 1], "identity_ref": ref, "alg": "ML-DSA-65-Ed25519",
                   "composite_signature_base64": base64.b64encode(sig).decode(),
                   "composite_public_key_base64": "", "sha256": {sha!r} or hashlib.sha256(data).hexdigest()}}))
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


@pytest.fixture
def accord_tool(tmp_path, monkeypatch):
    mod = _load("regen_accord_manifest")
    manifest = tmp_path / "accord_manifest.json"
    manifest.write_bytes(b'{"files":{},"old":true}\n')
    monkeypatch.setattr(mod, "MANIFEST", manifest)
    monkeypatch.setattr(mod, "HYBRID", manifest.with_name("accord_manifest.hybrid.json"))
    monkeypatch.setattr(mod, "build", lambda: BODY)
    monkeypatch.setattr(holder_signing, "holder_verifier_available", lambda: False)
    return mod


def _sign(tool, monkeypatch, server: Path, tmp_path: Path, *extra: str) -> int:
    seed = tmp_path / "seed-never-read"
    argv = ["x", "--sign", "--yes", "--server-bin", str(server), "--mldsa-seed", str(seed), *extra]
    monkeypatch.setattr(sys, "argv", argv)
    return tool.main()


def test_accord_sign_attaches_a_signature_the_agent_verifies(accord_tool, monkeypatch, tmp_path) -> None:
    assert _sign(accord_tool, monkeypatch, _fake_server(tmp_path), tmp_path) == 0
    assert accord_tool.MANIFEST.read_bytes() == BODY
    engine = CompositeEngine("node-key").seat_holder(A1)
    assert hms.verify_holder_signature(engine, ACCORD, BODY, accord_tool.HYBRID) == "A1"
    assert not (tmp_path / "seed-never-read").exists(), "the seed path is passed through, never opened or created"


@pytest.mark.parametrize("kwargs", [{"exit_code": 3}, {"sha": "0" * 64}])
def test_accord_sign_failure_restores_the_previous_files(accord_tool, monkeypatch, tmp_path, kwargs) -> None:
    accord_tool.HYBRID.write_text("previous")
    assert _sign(accord_tool, monkeypatch, _fake_server(tmp_path, **kwargs), tmp_path) == 1
    assert accord_tool.MANIFEST.read_bytes() == b'{"files":{},"old":true}\n'
    assert accord_tool.HYBRID.read_text() == "previous"


def test_accord_sign_without_the_composite_path_changes_nothing(accord_tool, monkeypatch, capsys) -> None:
    """`--sign` alone looks for the signer and the holder's stick; finding neither, it says so and changes nothing."""
    monkeypatch.setattr(sys, "argv", ["x", "--sign"])
    assert accord_tool.main() == 1
    assert accord_tool.MANIFEST.read_bytes() == b'{"files":{},"old":true}\n'
    assert "no ciris-server with `accord sign-bytes`" in capsys.readouterr().out


def test_another_holder_signs_with_key_id(accord_tool, monkeypatch, tmp_path) -> None:
    assert _sign(accord_tool, monkeypatch, _fake_server(tmp_path, B1), tmp_path, "--key-id", "B1") == 0
    assert json.loads(accord_tool.HYBRID.read_text())["signer_identity"] == B1


def test_accord_prepare_then_attach_from_a_file(accord_tool, monkeypatch, tmp_path) -> None:
    out = tmp_path / "ceremony"
    monkeypatch.setattr(sys, "argv", ["x", "--prepare", str(out)])
    assert accord_tool.main() == 0
    preimage = out / accord_tool.PREIMAGE_NAME
    signed = tmp_path / "signed.json"
    signed.write_text(_sign_bytes_output(CompositeEngine("n"), preimage.read_bytes()))
    monkeypatch.setattr(sys, "argv", ["x", "--attach", str(signed), "--preimage", str(preimage)])
    assert accord_tool.main() == 0 and accord_tool.HYBRID.exists()


@pytest.fixture
def template_tool(tmp_path, monkeypatch):
    mod = _load("regen_template_manifest")
    manifest = tmp_path / "pre-approved-templates.json"
    monkeypatch.setattr(mod, "MANIFEST", manifest)
    monkeypatch.setattr(mod, "HYBRID", tmp_path / "pre-approved-templates.hybrid.json")
    monkeypatch.setattr(mod, "REPO", tmp_path)
    monkeypatch.delenv(mod.RETIRED_KEY_ENV, raising=False)
    monkeypatch.setattr(holder_signing, "holder_verifier_available", lambda: False)
    return mod


def test_the_template_default_writes_an_unsigned_manifest_and_the_preimage(template_tool, monkeypatch, tmp_path) -> None:
    template_tool.HYBRID.write_text("stale")
    monkeypatch.setattr(sys, "argv", ["x"])
    assert template_tool.main() == 0
    doc = json.loads(template_tool.MANIFEST.read_text())
    assert set(doc) == {"version", "templates"}, "no root key, no root signature, no time: nothing was signed"
    assert doc["templates"] == template_tool.collect()
    assert not template_tool.HYBRID.exists(), "a signature over other bytes does not survive a rewrite"
    assert len((tmp_path / "template-ceremony" / template_tool.PREIMAGE_NAME).read_bytes()) == 86


def test_the_template_tool_has_no_classical_signer(template_tool) -> None:
    source = (ROOT / "tools/dev/regen_template_manifest.py").read_text()
    for gone in ("nacl", "SigningKey", "root_signature\":", "sign-composite"):
        assert gone not in source, gone


def test_naming_the_retired_root_key_stops_the_tool(template_tool, monkeypatch, tmp_path, capsys) -> None:
    key = tmp_path / "root.key"
    key.write_bytes(b"k" * 32)
    monkeypatch.setenv(template_tool.RETIRED_KEY_ENV, str(key))
    monkeypatch.setattr(sys, "argv", ["x"])
    assert template_tool.main() == 1
    assert "retired" in capsys.readouterr().out and not template_tool.MANIFEST.exists()


def test_template_sign_without_the_composite_path_fails_clearly(template_tool, monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["x", "--sign"])
    assert template_tool.main() == 1
    out = capsys.readouterr().out
    assert "--server-bin" in out and "CIRIS_SERVER_BIN" in out and not template_tool.HYBRID.exists()
    assert not template_tool.MANIFEST.exists(), "the failed run restores what was there: nothing"


def test_template_sign_attaches_a_signature_the_agent_verifies(template_tool, monkeypatch, tmp_path) -> None:
    assert _sign(template_tool, monkeypatch, _fake_server(tmp_path), tmp_path) == 0
    engine = CompositeEngine("node-key").seat_holder(A1)
    assert hms.verify_holder_signature(engine, TEMPLATE, template_tool.MANIFEST.read_bytes(), template_tool.HYBRID) == "A1"


# --- the generators are a function of the covered files and nothing else ------------------------------------------


def test_the_template_manifest_is_rebuilt_to_the_same_bytes_and_keeps_its_signature(template_tool, monkeypatch) -> None:
    """A stamp (created_at) made every rebuild a different manifest; a second --prepare then voided a good signature."""
    monkeypatch.setattr(sys, "argv", ["x"])
    assert template_tool.main() == 0
    first = template_tool.MANIFEST.read_bytes()
    assert template_tool.unsigned_manifest(template_tool.collect()) == first
    template_tool.HYBRID.write_text("a signature over these bytes")
    assert template_tool.freeze() is False and template_tool.main() == 0
    assert template_tool.MANIFEST.read_bytes() == first
    assert template_tool.HYBRID.read_text() == "a signature over these bytes"
    for retired in (b"created_at", b"root_public_key", b"root_signature"):
        assert retired not in first


def test_the_accord_manifest_is_rebuilt_to_the_same_bytes_and_keeps_its_signature(tmp_path, monkeypatch) -> None:
    """build() stamped signed_at and a signer name: a rebuild moved the sha256 with no covered file changed."""
    accord_tool = _load("regen_accord_manifest")
    monkeypatch.setattr(accord_tool, "MANIFEST", tmp_path / "accord_manifest.json")
    monkeypatch.setattr(accord_tool, "HYBRID", tmp_path / "accord_manifest.hybrid.json")
    assert accord_tool.freeze() is True
    first = accord_tool.MANIFEST.read_bytes()
    assert accord_tool.build() == accord_tool.build() == first
    assert set(json.loads(first)) == {"version", "files"}
    accord_tool.HYBRID.write_text("a signature over these bytes")
    assert accord_tool.freeze() is False
    assert accord_tool.HYBRID.read_text() == "a signature over these bytes"
    accord_tool.MANIFEST.write_bytes(first + b" ")
    assert accord_tool.freeze() is True and not accord_tool.HYBRID.exists()
    assert accord_tool.MANIFEST.read_bytes() == first


def test_the_shipped_manifests_are_what_the_generators_build() -> None:
    """The committed bytes are reproducible from the committed tree: nobody signs bytes a rebuild cannot give back."""
    accord, templates = _load("regen_accord_manifest"), _load("regen_template_manifest")
    assert accord.MANIFEST.read_bytes() == accord.build()
    assert templates.MANIFEST.read_bytes() == templates.unsigned_manifest(templates.collect())
