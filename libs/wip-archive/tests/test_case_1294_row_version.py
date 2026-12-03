"""A row whose version is not a number is refused with a typed error that
names the row, by every reader that counts versions: the model's loading,
the definition index, latest-only's pinned references, migrate and
export-csv all go through row_version. A bare ValueError from int() used to
escape instead, and latest-only's pinned-reference pass crashed on it."""

import pytest
from test_latest_only import A, B, _doc, _ref, _write
from wip_archive.archive import ArchiveReader
from wip_archive.definitions import DefinitionIndex
from wip_archive.exceptions import ArchiveError, RowVersionError
from wip_archive.latest_only import plan_latest_only
from wip_archive.model import ArchiveModel, row_version


@pytest.mark.parametrize("value", [None, "", 0, "3", 2.0])
def test_a_usable_version_still_counts(value):
    assert row_version({"version": value}) == (int(value) if value else 1)


def test_a_non_numeric_version_names_the_row():
    with pytest.raises(RowVersionError, match="document D1 has version 'latest'"):
        row_version({"document_id": "D1", "version": "latest"})
    with pytest.raises(RowVersionError, match="template T1 has version"):
        row_version({"template_id": "T1", "version": [1]})
    assert issubclass(RowVersionError, ArchiveError)


@pytest.mark.parametrize("value", [None, "", 0, "3", 2.0])
def test_a_pinned_template_version_counts_like_a_row_version(value):
    assert row_version({"template_version": value}, key="template_version") == (
        int(value) if value else 1
    )


def test_a_pinned_template_version_that_is_not_a_number_names_the_row_and_slot():
    """The model read a document row's pinned template_version through a bare
    int(), so `"latest"` escaped as a ValueError traceback instead of the typed
    error, and that error named no slot."""
    with pytest.raises(
        RowVersionError,
        match=r"document D1 has template_version 'latest', which is not a number",
    ):
        row_version({"document_id": "D1", "template_version": "latest"},
                    key="template_version")


def test_loading_an_archive_with_a_non_numeric_pinned_template_version_is_refused(tmp_path):
    path = _write(tmp_path / "in.zip",
                  [{**_doc(A, 1, status="active"), "template_version": "latest"}])
    with ArchiveReader(path) as reader, pytest.raises(RowVersionError, match=f"document {A}"):
        ArchiveModel.load(reader)


@pytest.mark.parametrize("value", [True, False])
def test_a_bool_version_is_refused_rather_than_counted_as_one(value):
    """int(True) is 1, so a slot holding true used to read as version 1, and a
    document was counted as pinned to template version 1 though its pin named
    no version. A bool is not a number, as document-store's number validation
    and backup_engine's slot checks already treat it."""
    with pytest.raises(RowVersionError, match=f"document D1 has version {value!r}"):
        row_version({"document_id": "D1", "version": value})
    with pytest.raises(RowVersionError, match=f"document D1 has template_version {value!r}"):
        row_version({"document_id": "D1", "template_version": value},
                    key="template_version")


@pytest.mark.parametrize("value", [True, False])
def test_loading_an_archive_with_a_bool_pinned_template_version_is_refused(tmp_path, value):
    path = _write(tmp_path / "in.zip",
                  [{**_doc(A, 1, status="active"), "template_version": value}])
    with ArchiveReader(path) as reader, pytest.raises(
        RowVersionError, match=f"document {A} has template_version {value!r}"
    ):
        ArchiveModel.load(reader)


def test_the_definition_index_counts_a_template_version_the_same_way():
    index = DefinitionIndex()
    index.add_template({"template_id": "T1", "version": "2"})
    assert ("T1", 2) in index.templates
    with pytest.raises(RowVersionError, match="template T2"):
        index.add_template({"template_id": "T2", "version": "v2"})


def test_a_pin_whose_version_is_not_a_number_names_the_pinning_row(tmp_path):
    documents = [_doc(A, 1), _doc(A, 2, status="active"),
                 _doc(B, 1, status="active", refs=[_ref(A, "latest", "pinned")])]
    path = _write(tmp_path / "in.zip", documents)
    with ArchiveReader(path) as reader:
        model = ArchiveModel.load(reader)
        with pytest.raises(RowVersionError, match=f"document {B} v1's pinned reference "
                                                  f"to document {A} has version 'latest'"):
            plan_latest_only(reader, model)


def test_loading_an_archive_with_a_non_numeric_document_version_is_refused(tmp_path):
    path = _write(tmp_path / "in.zip", [_doc(A, "one", status="active")])
    with ArchiveReader(path) as reader, pytest.raises(RowVersionError, match=f"document {A}"):
        ArchiveModel.load(reader)


def test_an_infinite_version_is_refused_like_any_non_number():
    """int(float("inf")) raises OverflowError, which used to escape past the
    CLI's guard as a bare traceback."""
    with pytest.raises(RowVersionError, match="document D1 has version inf"):
        row_version({"document_id": "D1", "version": float("inf")})


def test_a_pinning_row_without_a_version_is_named_as_version_1(tmp_path):
    """The pinning row is named by the version the model counted it under,
    not by its raw (absent) value."""
    documents = [_doc(A, 1), _doc(A, 2, status="active"),
                 _doc(B, None, status="active", refs=[_ref(A, "latest", "pinned")])]
    path = _write(tmp_path / "in.zip", documents)
    with ArchiveReader(path) as reader:
        model = ArchiveModel.load(reader)
        with pytest.raises(RowVersionError, match=f"document {B} v1's pinned reference"):
            plan_latest_only(reader, model)
