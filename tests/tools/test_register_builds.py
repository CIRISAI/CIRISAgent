"""A build is registered on every node or refused, and never in a form that makes installed agents read it as changed."""

import hashlib
import zipfile
from pathlib import Path

import pytest

from tools.release import register_builds as rb

V = "9.9.9"  # a version with no known tree


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "ciris_engine").mkdir()
    (tmp_path / "ciris_engine/a.py").write_text("a")
    (tmp_path / "ciris_engine/b.py").write_text("b")
    return tmp_path


MADE = 1_797_900_000


@pytest.fixture
def nodes(monkeypatch, tree, tmp_path_factory):
    """Three nodes that hold what the tool sends them, each with its own idea of the row."""

    class Nodes:
        version = {n: "0.7.6" for n in rb.NODES}
        serve = staticmethod(lambda files: files)
        signer = rb.PIPELINE_KEY
        payload = {n: "a1" + rb.HEAD + "58" + rb.STANDS_ON for n in rb.NODES}

    state = Nodes()
    state.rows = {}
    state.held, state.sent = {}, []  # node -> (files, seconds); the argv of every send
    state.asked = []  # every address that was asked, in order
    files = rb.tree_hashes(tree)

    def call(url, body=None):
        state.asked.append(url)
        node = next(n for n in rb.NODES if url.startswith(n))
        if url.endswith("/health"):
            return 200, {"version": state.version[node]}
        if url.endswith("/v1/builds/draft"):
            assert body["kind"] == "file_manifest" and body["pipeline_key_id"].endswith(rb.PIPELINE_KEY)
            return 200, {"payload": state.payload[node]}
        if "/v1/builds/ciris-agent/" in url:
            assert url.endswith(f"/{V}?target=python-source-tree")
            return 200, {"rows": state.rows.get(node, [])}
        assert f"/v1/builds/{V}?project=ciris-agent&target=python-source-tree" in url
        if node not in state.held:
            return 404, None
        got, made = state.held[node]
        return 200, {"file_manifest_json": {"files": state.serve(got)}, "registered_at": made}

    def value(argv, flag):
        return argv[argv.index(flag) + 1]

    def tool(argv):
        if argv[0] == "file-manifest":
            Path(value(argv, "-o")).write_bytes(b"blob")
            return ""
        Path(value(argv, "--statement-output")).write_bytes(b"\xd2" + (rb.KEY_PREFIX + state.signer).encode() + b"\x00")
        if "--server" in argv:
            state.sent.append(argv)
            state.held[value(argv, "--server")] = (files, int(value(argv, "--asserted-at")) // 1000)
        return ""

    keys = tmp_path_factory.mktemp("keys")
    for name in ("CIRIS_PIPELINE_ED25519_SEED_FILE", "CIRIS_PIPELINE_MLDSA_SEED_FILE"):
        (keys / name).write_bytes(b"0" * 32)
        monkeypatch.setenv(name, str(keys / name))
    monkeypatch.setattr(rb, "_call", call)
    monkeypatch.setattr(rb, "_tool", tool)
    return state


def go(tree, send=True):
    rb.register(V, rb.TARGET, tree, list(rb.NODES), send)


def test_a_dry_run_sends_nothing(nodes, tree):
    go(tree, send=False)
    assert nodes.sent == [] and nodes.held == {}


def test_a_dry_run_asks_every_node_what_a_real_run_asks(nodes, tree):
    """Its version, its own draft of the row, the rows it holds and the build that stands there."""
    go(tree, send=False)
    for node in rb.NODES:
        asked = [url.removeprefix(node) for url in nodes.asked if url.startswith(node)]
        assert asked == [
            "/health",
            "/v1/builds/draft",
            f"/v1/builds/ciris-agent/{V}?target=python-source-tree",
            f"/v1/builds/{V}?project=ciris-agent&target=python-source-tree",
        ]


def test_a_dry_run_says_which_nodes_would_get_the_row(nodes, tree, capsys):
    nodes.held[rb.NODES[1]] = (rb.tree_hashes(tree), MADE)
    go(tree, send=False)
    said = capsys.readouterr().out
    assert f"{rb.NODES[1]}: already stands" in said
    for node in (rb.NODES[0], rb.NODES[2]):
        assert f"{node}: asked, and nothing speaks against the row" in said
    assert "nothing sent (2 of 3 would get the row)" in said
    assert nodes.sent == []


def test_every_node_gets_the_same_row(nodes, tree):
    go(tree)
    assert [a[a.index("--server") + 1] for a in nodes.sent] == list(rb.NODES)
    assert len({a[a.index("--asserted-at") + 1] for a in nodes.sent}) == 1


@pytest.mark.parametrize("send", [False, True])
def test_one_old_node_stops_it_before_anything_is_sent(nodes, tree, send):
    nodes.version[rb.NODES[2]] = "0.7.5"
    with pytest.raises(rb.RegisterError, match="0.7.5"):
        go(tree, send)
    assert nodes.sent == []


def test_hashes_served_without_their_prefix_are_a_failure(nodes, tree):
    nodes.serve = lambda files: {k: v.removeprefix("sha256:") for k, v in files.items()}
    with pytest.raises(rb.RegisterError, match="without `sha256:`"):
        go(tree)
    assert len(nodes.sent) == 1, "it stops at the first node"


def test_a_build_that_stands_is_not_sent_again(nodes, tree):
    go(tree)
    nodes.sent.clear()
    go(tree)
    assert nodes.sent == []


@pytest.mark.parametrize("send", [False, True])
def test_other_files_under_the_same_version_are_refused(nodes, tree, send):
    nodes.held[rb.NODES[0]] = ({"ciris_engine/a.py": "sha256:" + "0" * 64}, MADE)
    with pytest.raises(rb.RegisterError, match="already holds another"):
        go(tree, send)
    assert nodes.sent == []


@pytest.mark.parametrize("send", [False, True])
def test_another_key_stops_it_even_in_a_dry_run(nodes, tree, send):
    """The CIRIS_BUILD_* secrets hold the old registry's key; a row signed with it stands on no grant."""
    nodes.signer = "tk-oweQS" + "x" * 35
    with pytest.raises(rb.RegisterError, match="not by the pipeline key"):
        go(tree, send)
    assert nodes.sent == []


@pytest.mark.parametrize("send", [False, True])
@pytest.mark.parametrize("lost", ["HEAD", "STANDS_ON"])
def test_a_node_on_another_trust_root_stops_it_before_anything_is_sent(nodes, tree, lost, send):
    """In a dry run too. On 2026-12-31 the nodes had moved to the trust root's version 2; the dry run for 3.1.5 asked
    no node and passed, and the run the owner then approved was the first to find it."""
    nodes.payload[rb.NODES[2]] = nodes.payload[rb.NODES[2]].replace(getattr(rb, lost), "ab" * 32)
    with pytest.raises(rb.RegisterError, match="out of date"):
        go(tree, send)
    assert nodes.sent == []


def test_a_rerun_after_a_partial_one_makes_the_same_row(nodes, tree):
    nodes.held[rb.NODES[1]] = (rb.tree_hashes(tree), MADE)
    go(tree)
    assert [a[a.index("--server") + 1] for a in nodes.sent] == [rb.NODES[0], rb.NODES[2]]
    assert {a[a.index("--asserted-at") + 1] for a in nodes.sent} == {str(MADE * 1000)}


@pytest.mark.parametrize("send", [False, True])
def test_a_moved_tag_is_not_signed(nodes, tree, send):
    with pytest.raises(rb.RegisterError, match="not the 3.0.11 that was released"):
        rb.register("3.0.11", rb.TARGET, tree, list(rb.NODES), send)
    assert nodes.sent == []


def test_the_known_versions():
    assert len(rb.KNOWN_TREES) == 12 and {"2.18.0", "3.0.11", "3.0.13"} <= set(rb.KNOWN_TREES)
    assert all(len(h) == 64 for h in rb.KNOWN_TREES.values())


OURS = hashlib.sha256(b"blob").hexdigest()


@pytest.mark.parametrize("stands", [True, False])
@pytest.mark.parametrize("other", ["cd" * 32, None])
def test_another_blob_on_any_node_stops_it_before_anything_is_sent(nodes, tree, stands, other):
    """Standing or refused: a second blob for one version loses it everywhere."""
    nodes.rows[rb.NODES[2]] = [{"manifest_hash": OURS, "stands": True}, {"manifest_hash": other, "stands": stands}]
    with pytest.raises(rb.RegisterError, match="another blob"):
        go(tree)
    assert nodes.sent == []


def test_our_own_blob_is_no_obstacle(nodes, tree):
    nodes.rows[rb.NODES[1]] = [{"manifest_hash": OURS, "stands": False}]
    go(tree)
    assert len(nodes.sent) == 3


def test_no_address_that_spreads_over_nodes():
    assert not [n for n in rb.NODES if "//registry." in n or "//api.registry." in n]


@pytest.mark.parametrize("version", ["3.0.12", "3.0.13", "3.1.0", "3.1.4"])
@pytest.mark.parametrize("send", [True, False])
def test_a_version_whose_installs_misread_a_row_is_never_registered(nodes, tree, version, send):
    """Started for 3.1.4 on 2026-12-28 and stopped by word: each of its installs would have shown every file as changed."""
    with pytest.raises(rb.RegisterError, match="never registered.*can't be taken back"):
        rb.register(version, rb.TARGET, tree, list(rb.NODES), send)
    assert nodes.sent == []


@pytest.mark.parametrize(
    "version, server, may",
    [
        ("3.0.11", "0.7.1", True),  # it stands already
        ("2.18.0", None, True),
        ("3.1.4", "0.7.11", False),  # whatever is said about its server
        ("3.1.5", "0.7.10", False),
        ("3.1.5", "0.7.11", True),
        ("3.2.0", "0.8.0", True),
    ],
)
def test_the_question_before_anything_is_staged(capsys, version, server, may):
    asked = ["--version", version, "--only-ask", *(["--server", server] if server else [])]
    assert rb.main(asked) == (0 if may else 1)
    assert ("never registered" in capsys.readouterr().err) is not may


@pytest.fixture
def wheel(tree, tmp_path_factory):
    """The package of this tree, with what every package has besides."""

    def made(**other):
        files = {p.relative_to(tree).as_posix(): p.read_text() for p in tree.rglob("*") if p.is_file()}
        files |= {"ciris_agent-9.9.9.dist-info/RECORD": "its papers", "main.py": "the start", **other}
        path = tmp_path_factory.mktemp("package") / "ciris_agent-9.9.9-py3-none-any.whl"
        with zipfile.ZipFile(path, "w") as z:
            for name, text in files.items():
                if text is not None:
                    z.writestr(name, text)
        return path

    return made


def test_a_tree_that_is_the_package(tree, wheel, capsys):
    assert rb.check_package(tree, wheel()) == 2
    assert rb.main(["--version", V, "--tree", str(tree), "--same-as", str(wheel())]) == 0
    assert "2 files, each as ciris_agent-9.9.9-py3-none-any.whl has it" in capsys.readouterr().out


@pytest.mark.parametrize(
    "other, named",
    [
        ({"ciris_engine/a.py": "changed"}, "ciris_engine/a.py"),
        ({"ciris_engine/a.py": None}, "ciris_engine/a.py"),
        ({"ciris_engine/more.py": "only in the package"}, "ciris_engine/more.py"),
        ({"ciris_engine/main.py": "not the one at the top"}, "ciris_engine/main.py"),
    ],
)
def test_a_tree_that_is_another_one_is_refused(tree, wheel, capsys, other, named):
    assert rb.main(["--version", V, "--tree", str(tree), "--same-as", str(wheel(**other))]) == 1
    said = capsys.readouterr().err
    assert "is not what ciris_agent-9.9.9-py3-none-any.whl installs" in said
    assert named in said
