"""The spec-currency gate: it names what changed, and never passes a
missing or stale document.

The committed schemas are hand-refreshed; this gate is what turns "someone
forgot to re-run the script" into a red build that says which field moved.
"""

import json
import re

import pytest

from wip_auth.testing import assert_openapi_spec_current, collect_spec_drift


class _FakeApp:
    def __init__(self, document):
        self._document = document

    def openapi(self):
        return self._document


@pytest.fixture
def write_spec(tmp_path):
    def write(document):
        path = tmp_path / "schemas" / "svc.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document))
        return path

    return write


def test_identical_documents_pass(write_spec):
    document = {"openapi": "3.1.0", "paths": {"/x": {"get": {"summary": "S"}}}}
    assert_openapi_spec_current(_FakeApp(document), write_spec(document))


def test_a_changed_leaf_names_its_pointer(write_spec):
    served = {"paths": {"/x": {"get": {"summary": "new"}}}}
    committed = {"paths": {"/x": {"get": {"summary": "old"}}}}
    with pytest.raises(AssertionError, match=re.escape(r"$/paths/~1x/get/summary")):
        assert_openapi_spec_current(_FakeApp(served), write_spec(committed))


def test_an_added_and_a_removed_path_are_both_named():
    served = {"paths": {"/new": {}}}
    committed = {"paths": {"/old": {}}}
    assert collect_spec_drift(served, committed) == [r"$/paths/~1new", r"$/paths/~1old"]


def test_a_list_of_a_different_length_reports_the_container():
    served = {"tags": [{"name": "a"}, {"name": "b"}]}
    committed = {"tags": [{"name": "a"}]}
    assert collect_spec_drift(served, committed) == ["$/tags"]


def test_a_leaf_against_a_container_reports_one_pointer():
    assert collect_spec_drift({"a": {"b": 1}}, {"a": 1}) == ["$/a"]


def test_a_missing_file_is_a_failure_naming_the_script(tmp_path):
    missing = tmp_path / "schemas" / "svc.json"
    with pytest.raises(AssertionError, match=r"update-schemas\.sh"):
        assert_openapi_spec_current(_FakeApp({"openapi": "3.1.0"}), missing)


def test_the_reported_name_is_the_spec_under_schemas(tmp_path):
    path = tmp_path / "schemas" / "svc.json"
    with pytest.raises(AssertionError, match=r"schemas/svc\.json"):
        assert_openapi_spec_current(_FakeApp({"a": 1}), path)


def test_the_report_names_every_difference_but_lists_ten(write_spec):
    served = {"paths": {f"/{index}": {"get": {"summary": "new"}} for index in range(12)}}
    committed = {"paths": {f"/{index}": {"get": {"summary": "old"}} for index in range(12)}}
    committed["paths"]["/extra"] = {}
    with pytest.raises(AssertionError, match=re.escape("at 13 place(s)")) as excinfo:
        assert_openapi_spec_current(_FakeApp(served), write_spec(committed))
    message = str(excinfo.value)
    assert message.count("$/paths/") == 10
    assert "  ..." in message


def test_pointer_escaping_covers_a_tilde():
    assert collect_spec_drift({"a~b": 1}, {}) == [r"$/a~0b"]


def test_an_empty_document_reports_no_drift():
    assert collect_spec_drift({}, {}) == []
