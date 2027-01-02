"""The substrate pin line is rewritten intact, and its absence fails the alignment check (#1262).

The 0.5.226 re-pin shipped a requirements.txt whose ciris-server line had lost
its `ciris-server==0.5.226  #` prefix. pip refused the whole file
("Expected matching RIGHT_PARENTHESIS"), every five-platform leg failed to
build, and check_version_alignment.py still reported green, because it
returned early when it found no pin.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

from tools.update_substrate_libs import pin_requirement_line

ROOT = Path(__file__).resolve().parents[3]

OLD = (
    "pkg-a>=1.0\n"
    "ciris-server==0.5.223  # 0.5.223 (2026-10-07, tag v0.5.223): replaces 0.5.222 (heap fix). Previously: 0.5.222 x\n"
    "ciris-client==0.5.228  # floor\n"
)


def _alignment():
    spec = importlib.util.spec_from_file_location(
        "check_version_alignment", ROOT / "tools/dev/check_version_alignment.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_a_digit_leading_version_keeps_the_prefix_and_the_history():
    out = pin_requirement_line(OLD, "ciris-server", "0.5.226", "(2026-10-14): one reader (#763); tee first (#767).")
    line = next(l for l in out.splitlines() if "ciris-server" in l)
    assert line.startswith("ciris-server==0.5.226  # 0.5.226 (2026-10-14): one reader (#763); tee first (#767). ")
    assert line.endswith(
        "Previously: 0.5.223 (2026-10-07, tag v0.5.223): replaces 0.5.222 (heap fix). Previously: 0.5.222 x"
    )
    # Everything else is untouched.
    assert out.splitlines()[0] == "pkg-a>=1.0" and out.splitlines()[2] == "ciris-client==0.5.228  # floor"
    assert _alignment()._unparseable_requirement_lines(out) == []


@pytest.mark.parametrize(
    "text, version",
    [
        ("pkg-a>=1.0\n", "0.5.226"),  # no pin to rewrite
        (OLD + "ciris-server==0.5.1\n", "0.5.226"),  # two pins
        (OLD, "v0.5.226"),  # not X.Y.Z
        (OLD, "10.5.226 # sneaky"),
    ],
)
def test_refuses_what_it_cannot_rewrite_exactly(text, version):
    with pytest.raises(ValueError):
        pin_requirement_line(text, "ciris-server", version, "note")


def _check(monkeypatch, tmp_path, requirements: str):
    module = _alignment()
    (tmp_path / "requirements.txt").write_text(requirements)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    return module._check_substrate_client_version()


def test_alignment_fails_when_the_server_pin_is_missing(monkeypatch, tmp_path):
    errors = _check(monkeypatch, tmp_path, "pkg-a>=1.0\nciris-client==0.5.228\n")
    assert any("no parseable `ciris-server==X.Y.Z` pin" in e for e in errors)


def test_alignment_fails_on_the_mangled_line_that_shipped(monkeypatch, tmp_path):
    """The exact shape of the #1262 breakage: the note survived, the `name==version  #` did not."""
    mangled = "pkg-a>=1.0\n0.5.223 (2026-10-07, tag v0.5.223): replaces 0.5.222\nciris-client==0.5.228\n"
    errors = _check(monkeypatch, tmp_path, mangled)
    assert any("line 2 is not a valid requirement" in e for e in errors)
    assert any("no parseable `ciris-server==X.Y.Z` pin" in e for e in errors)


def test_alignment_passes_a_well_formed_file(monkeypatch, tmp_path):
    assert _check(monkeypatch, tmp_path, OLD) == []


def test_the_repo_requirements_file_is_well_formed():
    module = _alignment()
    text = (ROOT / "requirements.txt").read_text()
    assert module._unparseable_requirement_lines(text) == []
    assert "\nciris-server==" in "\n" + text


@pytest.mark.parametrize(
    "line, wrong",
    [
        ("      server_ref: v0.7.10\n", False),
        ("      server_ref: v0.7.9\n", True),  # an older server's installer files
        ("", True),  # none named: the installers would be wrapped with the files of the server's main
    ],
)
def test_the_installers_are_wrapped_with_the_files_of_the_pinned_server(monkeypatch, tmp_path, line, wrong):
    flows = tmp_path / ".github" / "workflows"
    flows.mkdir(parents=True)
    (flows / "build.yml").write_text("jobs:\n  desktop-installers:\n    with:\n      agent_ref: x\n" + line)
    errors = _check(monkeypatch, tmp_path, "ciris-server==0.7.10  # x\nciris-client==0.8.2\n")
    assert any("server_ref" in e for e in errors) is wrong


A_COMMIT, ANOTHER = "ea334d121ba1ee79ff4f45a2379f962ca9d9677f", "bba10672" + "0" * 32


@pytest.mark.parametrize(
    "units, server, wrong",
    [
        (f'rev = "{A_COMMIT}"', f'rev = "{A_COMMIT}"', 0),
        (f'rev = "{A_COMMIT}"', None, 0),
        ('tag = "v0.5.223"', 'tag = "v0.5.223"', 0),
        (f'rev = "{A_COMMIT}"', f'rev = "{ANOTHER}"', 1),
        (f'rev = "{A_COMMIT}"', 'tag = "v0.5.223"', 1),
        ('tag = "v0.5.222"', 'tag = "v0.5.222"', 2),
        ('branch = "main"', 'branch = "main"', 2),
        ('rev = "ea334d12"', 'rev = "ea334d12"', 2),
        ("", "", 2),
    ],
)
def test_the_rust_brain_takes_the_node_from_one_place_and_a_release_from_the_pinned_one(
    monkeypatch, tmp_path, units, server, wrong
):
    manifest = tmp_path / "rust" / "Cargo.toml"
    manifest.parent.mkdir()
    at = 'git = "https://github.com/CIRISAI/CIRISServer"'
    lines = [
        f"{name} = {{ {at}{place and ', '}{place} }}"
        for name, place in (("ciris-units", units), ("ciris-server", server))
        if place is not None
    ]
    manifest.write_text("[workspace.dependencies]\n" + "\n".join(lines) + "\n")
    errors = _check(monkeypatch, tmp_path, OLD)
    assert len(errors) == wrong and all("rust/Cargo.toml" in e for e in errors), errors


def test_the_repository_s_own_brain_passes():
    module = _alignment()
    assert module._check_the_node_of_the_rust_brain("0.7.13") == []
    assert "CIRISAI/CIRISServer" in (ROOT / "rust" / "Cargo.toml").read_text(
        encoding="utf-8"
    ), "or nothing was looked at"
