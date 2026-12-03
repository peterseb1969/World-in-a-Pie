"""The two ``checks_skipped`` fields say which one the reader should open.

The integrity scan answers a count in ``summary.checks_skipped`` and the detail
in a top-level ``checks_skipped`` list. Both descriptions used the same words —
"see checks_skipped" — so the summary's pointed at itself and a caller following
it learned nothing about where the per-reference detail lives. A description that
names a field has to name the one the reader can actually dereference.
"""

import pytest

from template_store.main import app


@pytest.fixture(scope="module")
def schemas():
    return app.openapi()["components"]["schemas"]


def test_the_summary_count_points_at_the_detail_list(schemas):
    description = schemas["IntegritySummary"]["properties"]["checks_skipped"]["description"]
    assert "top-level checks_skipped" in description, description


def test_the_verdict_names_the_list_beside_it(schemas):
    properties = schemas["IntegrityCheckResult"]["properties"]
    description = properties["status"]["description"]
    # A bare "(see checks_skipped)" reads as either sibling; the verdict sits
    # at the top level, so it must say which list it means.
    assert "see checks_skipped)" not in description, description
    assert "checks_skipped list" in description, description
    assert properties["checks_skipped"]["type"] == "array", properties["checks_skipped"]
