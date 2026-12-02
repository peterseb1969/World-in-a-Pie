"""``validate_namespace`` tells the agent where the run says what it skipped.

The job's record carries ``result.summary.checks_disabled`` — the checks the
caller switched off, which the conventions make part of reading the verdict: a
``healthy`` with a check named there covers less than the same verdict with an
empty list. The tool's description listed the four statuses and the issue
sample but never mentioned the field, so an agent polling the job had nothing to
point it at and could read a narrowed scan as a clean one.
"""

import inspect

from wip_mcp import server


def _served_description(name: str) -> str:
    return {t.name: t for t in server.mcp._tool_manager.list_tools()}[name].description


def test_the_served_description_names_the_disabled_checks_field():
    description = _served_description("validate_namespace")
    assert "result.summary.checks_disabled" in description, description


def test_the_tool_keeps_the_rule_about_its_own_parameters():
    """The field is only useful if the reader knows which parameters fill it."""
    doc = inspect.getdoc(server.validate_namespace) or ""
    assert "check_term_refs" in doc and "check_identity" in doc, doc
    assert "checks_disabled" in doc, doc
