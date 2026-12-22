"""The reads check: what passes, what fails, and what the node's own log adds."""

import json

import pytest

from tools.qa_runner import harness_live_probe as probe
from tools.qa_runner import harness_reads_check as rc


def reads(ms, status=200, n=20):
    return [rc.Read("/v1/communities", status, ms) for _ in range(n)]


def test_quick_reads_pass_and_say_their_numbers():
    ok, said = rc.judge("alone", reads(18) + [rc.Read("/v1/chat/abc/messages", 200, 44)])
    assert ok and "middle 18 ms" in said and "slowest 44 ms" in said and "chat" in said


def test_the_released_pairs_numbers_fail():
    """3.0.13 on server 0.7.5, six at once, on a computer whose key is in the TPM (2026-12-22)."""
    ok, said = rc.judge("six at once", reads(2623))
    assert not ok and "middle 2623 ms" in said


@pytest.mark.parametrize("slowest", [9000, 30000])
def test_one_read_of_the_phones_kind_fails(slowest):
    assert not rc.judge("alone", reads(20) + [rc.Read("/v1/communities", 200, slowest)])[0]


def test_a_read_that_was_not_answered_fails_and_names_the_route():
    ok, said = rc.judge("alone", reads(20) + [rc.Read("/v1/notes", 500, 5)])
    assert not ok and "/v1/notes: 500" in said


def test_reads_refused_as_too_many_are_not_a_pass():
    ok, said = rc.judge("six at once", reads(20, n=10) + reads(1, status=429, n=5))
    assert not ok and "429" in said
    assert not rc.judge("alone", [])[0]


SLOW_LINE = (
    '2026-12-22 16:12:01.194 - ciris_node.ciris_server - WARNING - ciris_server::http_log: request slow (counts) '
    'method=GET path="{path}" status=200 took_ms=3793 in_flight_at_start=1 in_flight_at_end=1 process_cpu_ms=2553 '
    "store_rows_read=107 owner_key_opens={opens} owner_key_open_ms=0\n"
)
MAIL_LINE = "ciris_server::rooms: rooms: a slow mail pass total_ms=2394 lock_wait_ms={wait} mail_ms=2319 envelopes=0\n"


def log_verdict(new, before="start\n"):
    report = probe.Report()
    rc.judge_log(report, before, before + new)
    return {t.name: (t.status, t.why) for t in report.tests}


def test_a_slow_read_that_ran_while_the_key_was_opened_fails():
    got = log_verdict(SLOW_LINE.format(path="/v1/communities", opens=2))
    assert got["no_slow_read_opened_the_key"][0] == "failed"


def test_slow_reads_without_a_key_open_pass_and_other_routes_are_not_counted():
    new = SLOW_LINE.format(path="/v1/chat/abc/messages", opens=0) + SLOW_LINE.format(path="/v1/wa/deferrals", opens=3)
    status, why = log_verdict(new)["no_slow_read_opened_the_key"]
    assert status == "passed" and "logged 1 of these reads" in why


def test_it_says_when_there_was_nothing_to_count():
    status, why = log_verdict("")["no_slow_read_opened_the_key"]
    assert status == "passed" and "no count of key opens" in why


def test_a_mail_pass_that_waited_past_the_ceiling_fails():
    assert log_verdict(MAIL_LINE.format(wait=10))["mail_pass_waits"][0] == "passed"
    assert log_verdict(MAIL_LINE.format(wait=rc.SLOWEST_MS + 1))["mail_pass_waits"][0] == "failed"


def test_a_log_that_could_not_be_read_is_said_and_fails():
    report = probe.Report()
    rc.judge_log(report, None, "x")
    assert [(t.name, t.status) for t in report.tests] == [("node_log_read", "failed")]


def test_filling_stops_at_the_first_refusal_and_says_which(monkeypatch):
    calls = []

    def call(method, url, body=None, token="", timeout=0):
        calls.append(url)
        if url.endswith("/v1/communities"):
            return 201, json.dumps({"community_id": "room-1"})
        return (403, '{"detail":"no"}') if len(calls) > 3 else (201, "{}")

    monkeypatch.setattr(probe, "_call", call)
    made, writes, wrong = rc.fill("http://n", "t", 2, 5)
    assert made == ["room-1"] and "message 3 in room 1: 403" in wrong and len(writes) == 4


def test_the_routes_that_open_no_key_are_the_servers_list():
    yes = ["/v1/communities", "/v1/communities/abc", "/v1/communities/abc/invites", "/v1/chat/abc/messages",
           "/v1/self/invites", "/v1/notes"]
    no = ["/v1/contacts", "/v1/chat/abc/call", "/v1/wa/deferrals", "/v1/communities/abc/members/x"]
    assert all(rc.NO_KEY.match(p) for p in yes) and not any(rc.NO_KEY.match(p) for p in no)
