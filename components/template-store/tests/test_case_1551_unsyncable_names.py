"""A template whose reporting tables could never be created is refused.

The reporting layer names a template's version tables ``<base>__v<N>``, where
the base is reporting.table_name or ``doc_<value lowercased>``, and PostgreSQL
identifiers end at 63 bytes. A base over 59 bytes leaves no room for ``__v1``:
the template was accepted, its documents stored, and reporting-sync failed on
every event for it. Template-store now refuses such a base with the reason,
whatever the template's reporting settings.
"""

import pytest
from pydantic import ValidationError

from template_store.models.api_models import (
    CreateTemplateRequest,
    UpdateTemplateRequest,
    reporting_version_table_overflow,
)


def _create(**over):
    kw = {"value": "sample", "label": "Sample", "namespace": "testns", "fields": []}
    kw.update(over)
    return CreateTemplateRequest(**kw)


def test_a_value_of_55_bytes_is_accepted():
    assert _create(value="V" * 55).value == "V" * 55


def test_a_value_of_56_bytes_is_refused_with_the_reason():
    with pytest.raises(ValidationError, match="too long for its reporting tables"):
        _create(value="V" * 56)


def test_the_value_is_measured_in_bytes():
    # 28 two-byte characters: 56 bytes in doc_<value> terms, though 28 characters.
    with pytest.raises(ValidationError, match="at most 59 bytes"):
        _create(value="é" * 28)


def test_reporting_settings_do_not_matter():
    with pytest.raises(ValidationError, match="too long"):
        _create(value="V" * 56, reporting={"sync_enabled": False})


def test_a_short_table_name_lets_a_long_value_through():
    req = _create(value="V" * 80, reporting={"table_name": "short_name"})
    assert req.reporting is not None and req.reporting.table_name == "short_name"


def test_a_table_name_over_59_bytes_is_refused():
    with pytest.raises(ValidationError, match=r"reporting\.table_name"):
        _create(reporting={"table_name": "t" * 60})
    assert _create(reporting={"table_name": "t" * 59}).reporting is not None


def test_an_update_refuses_a_long_table_name():
    with pytest.raises(ValidationError, match="too long"):
        UpdateTemplateRequest(reporting={"table_name": "t" * 60})


@pytest.mark.asyncio
async def test_the_create_route_answers_422(client, auth_headers):
    r = await client.post(
        "/api/template-store/templates",
        headers=auth_headers,
        json=[{"value": "V" * 56, "label": "Long", "namespace": "wip", "fields": []}],
    )
    assert r.status_code == 422, r.text
    assert "too long for its reporting tables" in r.text


# A version past the limit is refused when it would be created.


def test_a_59_byte_base_fits_version_9_and_not_10():
    value = "V" * 55  # base doc_<value> is 59 bytes
    assert reporting_version_table_overflow(value, None, 9) is None
    reason = reporting_version_table_overflow(value, None, 10)
    assert reason is not None and "64 bytes" in reason


def test_the_table_name_override_is_the_base():
    assert reporting_version_table_overflow("V" * 80, "t" * 58, 10) is None
    assert reporting_version_table_overflow("V" * 80, "t" * 58, 100) is not None


@pytest.mark.asyncio
async def test_version_10_of_a_59_byte_base_is_refused(client, auth_headers):
    value = "W" * 55
    for n in range(1, 11):
        r = await client.post(
            "/api/template-store/templates",
            headers=auth_headers,
            json=[{"value": value, "label": f"L{n}", "namespace": "wip", "fields": []}],
        )
        assert r.status_code == 200, r.text
        item = r.json()["results"][0]
        if n < 10:
            assert item["status"] in ("created", "updated"), item
            assert item["version"] == n
    assert item["status"] == "error", item
    assert item["error_code"] == "validation_failed"
    assert item["details"]["rule"] == "reporting_name_too_long"
    assert "Version 10" in item["error"]
