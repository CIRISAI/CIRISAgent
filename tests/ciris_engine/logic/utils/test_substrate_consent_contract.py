"""What the agent relies on in the node's consent surface: the owner's stance is read, never authored here, and the
disclosure says what a location would look like on the wire (a rough cell, never coordinates)."""

import inspect
import json

import ciris_server as cs
import pytest


def test_the_agent_reads_the_stance_and_the_wheel_offers_it_no_grant_author():
    """On 0.6 consent to share traces is the owner's grant on the node. The agent's
    whole surface is the stance read; a wheel that offers a grant author under any
    of these names has put the owner's act back in the agent's hands."""
    for name in ("grant_capacity_analysis", "revoke_capacity_analysis"):
        assert not hasattr(cs, name), f"ciris_server.{name} exists: the grant is the owner's, on the node's own route"
    read = getattr(cs, "capacity_analysis_consent", None)
    if read is None:
        pytest.skip("this ciris-server has no capacity_analysis_consent (pre-0.6): the agent reads 'unreadable'")
    assert list(inspect.signature(read).parameters) == []


def test_disclosure_publishes_the_location_contract():
    d = json.loads(cs.consent_disclosure())
    loc = d["location"]
    assert loc["carrier"] == "location_proof"
    assert loc["cell_format"] == "h3"
    assert isinstance(loc["max_resolution"], int)
