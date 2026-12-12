"""mesh_dump reads a node's own transport log into paths, path requests and link dials (CIRISServer#944)."""

from __future__ import annotations

from pathlib import Path

from tools.qa_runner.mesh_dump import dump, render

LOG = """\
2026-12-07T23:37:30.551740Z DEBUG leviculum_core::transport: event="PATH_ADD" dst=f577 hops=1 iface=tcp_client_1 next_hop=None source="announce" reason="new_destination" ok=true table_len=1
2026-12-07T23:37:30.560448Z  INFO ciris_server::mesh_runtime: mesh started (edge 47) destination=27e4 listen=Some(0.0.0.0:4242)
2026-12-07T23:37:30.592861Z DEBUG leviculum_core::link: LINK_REQUEST_TX link=c064 dest=f577 t_ms=77 hops=1 routed=true attempt=1 retries_left=2
2026-12-07T23:37:30.611113Z DEBUG leviculum_core::link: LINK_ESTAB link=c064 rtt_ms=18 keepalive_ms=30000 hops=1 initiator=true
2026-12-07T23:37:49.920564Z DEBUG leviculum_core::transport: event="PATH_TABLE" size=1
2026-12-07T23:37:50.000000Z DEBUG leviculum_core::transport: Path request for <e665> on tcp_client_1
2026-12-07T23:37:52.461501Z DEBUG leviculum_core::link: LINK_REQUEST_TX link=9b15 dest=e665 t_ms=12757 hops=1 routed=false attempt=1 retries_left=2
2026-12-07T23:37:57.462367Z  INFO ciris_server::rooms: rooms: contact x: the dial by its code did not open a link: Link(DialTimeout)
"""


def test_the_dump_names_each_hop(tmp_path: Path) -> None:
    (tmp_path / "ciris-server.log.2026-12-07").write_text(LOG, encoding="utf-8")
    facts = dump(tmp_path)
    assert facts["own_destination"] == ["27e4"]
    assert facts["path_table_size"] == {"max": 1, "last": 1}
    assert [r["dest"] for r in facts["path_requests_sent"]] == ["e665"]  # type: ignore[index]
    dials = {d["dest"]: d for d in facts["link_requests"]}  # type: ignore[union-attr]
    assert dials["f577"]["routed"] == "true" and dials["f577"]["established"] is True
    assert dials["e665"]["routed"] == "false" and dials["e665"]["established"] is False
    assert facts["dial_timeouts"] == 1
    text = render("node-a", facts)
    assert "path request 2026-12-07T23:37:50.000000Z dest=e665 answered=no" in text
    assert "dest=e665 hops=1 routed=false established=no" in text
