"""The root's description describes the investigation; it does not repeat its name.

A description that only repeats the name meets the presence requirement while
saying nothing, so the ISA-Tox profile reports it (``9_investigation_strict.ttl``).
"""

from __future__ import annotations

from builder.state import CrateState
from builder.tools.validation import build_and_validate

DESCRIPTION = "http://schema.org/description"


def _description_issues(state: CrateState) -> list[dict]:
    result = build_and_validate(state, severity="recommended", profile="tox")
    return [i for i in result["issues"] if i.get("property") == DESCRIPTION]


def test_a_description_that_repeats_the_name_is_reported():
    state = CrateState()
    state.metadata.title = "Exposure matters"
    state.metadata.description = "Exposure matters"
    assert _description_issues(state)


def test_a_description_of_its_own_is_not_reported():
    state = CrateState()
    state.metadata.title = "Exposure matters"
    state.metadata.description = "How the exposure scenario shapes pesticide toxicity."
    assert _description_issues(state) == []
