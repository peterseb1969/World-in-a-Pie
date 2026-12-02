"""``_overall_status``'s own words matched the verdict it can reach.

The served description of Document-Store's ``status`` has said since the
disabled-check work that a check the caller switched off leaves the verdict
alone. The function that computes it kept the older sentence — "healthy only when
every check ran" — which describes a stricter rule than the one in force, and the
next reader to take it literally would "fix" the code to match.

Pinned beside the docstring: the decision really does ignore ``checks_disabled``,
so the docstring has to carry the exception itself.
"""

import inspect

from document_store.services.integrity_service import (
    IntegritySummary,
    _overall_status,
)


def test_the_docstring_scopes_healthy_to_disabled_checks():
    doc = inspect.getdoc(_overall_status) or ""
    assert "checks_disabled" in doc, doc
    assert "switched off" in doc, doc


def test_a_disabled_check_leaves_the_verdict_alone():
    assert _overall_status([], IntegritySummary(checks_disabled=["term_reference"])) == "healthy"


def test_a_check_that_could_not_run_is_still_incomplete():
    assert _overall_status([], IntegritySummary(checks_not_run={"term_reference:def-store": 3})) == "incomplete"
