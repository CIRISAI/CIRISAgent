"""The direct-link verdict, including the failures it exists to catch."""

from tools.qa_runner.check_direct_links import read_node, verdict

MUTUAL = "2026-11-04T10:00:00Z INFO contact_trace: CONTACT mutual owner=a"
EST = "2026-11-04T10:02:00Z INFO reticulum: direct link ESTABLISHED: the link runs over a punched interface link=" + "ab" * 16


def test_both_sides_on_one_link_after_mutual_passes() -> None:
    assert verdict(read_node([MUTUAL, EST]), read_node([MUTUAL, EST])) == []


def test_the_older_established_text_still_counts() -> None:
    line = "2026-11-04T10:02:00Z INFO direct link: established, link moved onto the direct interface link=" + "cd" * 16
    assert verdict(read_node([MUTUAL, line]), read_node([MUTUAL, line])) == []


def test_a_one_sided_move_fails() -> None:
    assert "one-sided" in verdict(read_node([MUTUAL, EST]), read_node([MUTUAL]))[0]


def test_a_one_sided_attempt_fails_even_after_a_good_retry() -> None:
    first = EST.replace(EST.rsplit("link=", 1)[1], "b" * 32)
    problems = verdict(read_node([MUTUAL, EST]), read_node([MUTUAL, first, EST]))
    assert len(problems) == 1 and "one-sided" in problems[0]


def test_no_direct_link_fails() -> None:
    assert verdict(read_node([MUTUAL]), read_node([MUTUAL])) == ["no direct link established"]


def test_going_direct_before_mutual_fails() -> None:
    late = "2026-11-04T10:05:00Z INFO contact_trace: CONTACT mutual owner=a"
    assert any("before the contact was accepted" in p for p in verdict(read_node([EST, late]), read_node([MUTUAL, EST])))


def test_the_accepting_side_logs_accept_not_mutual() -> None:
    accept = "2026-11-04T10:00:00Z INFO contact_trace: CONTACT accept owner=b"
    assert verdict(read_node([MUTUAL, EST]), read_node([accept, EST])) == []


def test_exhaustion_a_stall_close_or_a_lost_link_fails() -> None:
    for bad in (
        "2026-11-04T10:03:00Z WARN link closed: ChannelExhausted",
        "2026-11-04T10:03:00Z WARN stalled link closed (CIRISEdge#926) link=x",
        "2026-11-04T10:03:00Z WARN direct link LOST: the punched interface went down",
    ):
        peer_still_up = "2026-11-04T10:09:00Z INFO still running"
        assert verdict(read_node([MUTUAL, EST, bad]), read_node([MUTUAL, EST, peer_still_up])), bad


def test_a_loss_after_the_peer_stopped_does_not_count() -> None:
    bad = "2026-11-04T10:03:00Z WARN direct link LOST: the punched interface went down"
    assert verdict(read_node([MUTUAL, EST, bad]), read_node([MUTUAL, EST])) == []


def test_a_later_time_quoted_in_a_line_does_not_extend_the_peer() -> None:
    bad = "2026-11-04T10:03:00Z WARN direct link LOST: the punched interface went down"
    quoted = "2026-11-04T10:02:30Z INFO grant expires_at=2026-12-04T10:00:00Z"
    assert verdict(read_node([MUTUAL, EST, bad]), read_node([MUTUAL, EST, quoted])) == []



# ---- server 0.6.6: ``link`` is each node's own table number, so the two ends are matched by ``peer``

KEY_A = "urn:ietf:params:oauth:ckt:sha-256:nodeA"
KEY_B = "urn:ietf:params:oauth:ckt:sha-256:nodeB"


def _node(own: str, *lines: str) -> list:
    registered = "2026-12-08T04:00:00Z INFO ciris_server::node_key: node key registered (identity_type=node)"
    return [f"{registered} node_key_id={own}", *lines]


def _est(peer: str, link: str, at: str = "2026-12-08T04:02:00Z") -> str:
    return f"{at} INFO direct link ESTABLISHED link={link} peer={peer} proposed_by_us=true took_ms=812"


ACCEPT_6 = "2026-12-08T04:01:00Z INFO contact_trace: CONTACT accept owner=b contact=a request=addressed_owner_binding"
MUTUAL_6 = "2026-12-08T04:01:00Z INFO contact_trace: CONTACT mutual owner=a contact=b node=x"


def test_two_ends_with_different_link_numbers_match_by_peer() -> None:
    a = read_node(_node(KEY_A, MUTUAL_6, _est(KEY_B, "00000000000000a1")))
    b = read_node(_node(KEY_B, ACCEPT_6, _est(KEY_A, "00000000000000f7")))
    assert verdict(a, b) == []


def test_a_link_toward_some_other_node_does_not_count() -> None:
    a = read_node(_node(KEY_A, MUTUAL_6, _est("urn:other", "00000000000000a1")))
    b = read_node(_node(KEY_B, ACCEPT_6, _est(KEY_A, "00000000000000f7")))
    assert any("one-sided" in p and "node a" in p for p in verdict(a, b))


def test_one_side_established_by_peer_is_one_sided() -> None:
    a = read_node(_node(KEY_A, MUTUAL_6, _est(KEY_B, "00000000000000a1")))
    b = read_node(_node(KEY_B, ACCEPT_6))
    assert any("one-sided" in p and "node b" in p for p in verdict(a, b))


def test_going_direct_before_acceptance_fails_by_peer_too() -> None:
    a = read_node(_node(KEY_A, _est(KEY_B, "00000000000000a1", "2026-12-08T04:00:30Z"), MUTUAL_6))
    b = read_node(_node(KEY_B, ACCEPT_6, _est(KEY_A, "00000000000000f7")))
    assert any("before the contact was accepted" in p for p in verdict(a, b))


def test_a_failed_punch_is_its_own_outcome_not_a_missing_one() -> None:
    failed = "2026-12-08T04:02:00Z WARN direct link not established peer=x failure=symmetric_nat retry_in_ms=3600000"
    a = read_node(_node(KEY_A, MUTUAL_6, failed))
    b = read_node(_node(KEY_B, ACCEPT_6))
    (problem,) = verdict(a, b)
    assert "tried and failed" in problem and "symmetric_nat" in problem
    untried = verdict(read_node(_node(KEY_A, MUTUAL_6)), read_node(_node(KEY_B, ACCEPT_6)))
    assert untried == ["no direct link established"]


def test_a_refused_first_proposal_then_a_link_passes() -> None:
    """Before mutual the added side refuses the adder's proposal; the link comes up when it proposes itself."""
    refused = "2026-12-08T04:01:05Z INFO direct link not established peer=b failure=refused retry_in_ms=60000"
    a = read_node(_node(KEY_A, MUTUAL_6, refused, _est(KEY_B, "00000000000000a1", "2026-12-08T04:01:40Z")))
    b = read_node(_node(KEY_B, ACCEPT_6, _est(KEY_A, "00000000000000f7", "2026-12-08T04:01:40Z")))
    assert verdict(a, b) == []
