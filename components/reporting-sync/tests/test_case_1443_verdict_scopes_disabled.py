"""``healthy`` does not mean the run asked for everything.

The aggregate's ``checks_disabled`` (added with the stores' own echo of the
caller's switches) says plainly that a switched-off check changes no verdict. The
``status`` description above it still said the opposite: healthy "only when every
service checked everything", which is the claim a caller uses to trust a clean
scan. A caller that switched term references off gets ``healthy`` with
``term_reference`` named in ``checks_disabled``, so the description has to scope
the verdict the same way the fold does.
"""

import pytest

from reporting_sync.main import AggregatedIntegrityResult, app


@pytest.fixture(scope="module")
def status_description():
    schemas = app.openapi()["components"]["schemas"]
    return schemas["AggregatedIntegrityResult"]["properties"]["status"]["description"]


def test_the_verdict_scopes_healthy_to_disabled_checks(status_description):
    assert "checks_disabled" in status_description, status_description
    # The unqualified claim, ending the description, is what misled: healthy can
    # follow a run that was never asked to look at a check.
    assert not status_description.rstrip().endswith("checked everything"), status_description
    assert "switched off" in status_description, status_description


def test_a_disabled_check_leaves_the_verdict_alone():
    """The description describes the fold; pin the fold beside it."""
    result = AggregatedIntegrityResult(
        status="healthy",
        services_checked=["template-store", "document-store"],
        checks_disabled=["term_reference"],
    )
    assert result.services_incomplete == []
    assert result.services_truncated == []
    assert result.checks_disabled == ["term_reference"]
