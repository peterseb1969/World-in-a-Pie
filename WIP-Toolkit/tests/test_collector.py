"""Tests for EntityCollector using mock WIPClient."""

from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from wip_toolkit.export.collector import EntityCollector


@pytest.fixture
def mock_client():
    """Create a mock WIPClient."""
    client = MagicMock()
    client.fetch_all_paginated = MagicMock()
    client.get = MagicMock()
    client.post = MagicMock()
    client.stream_to_file = MagicMock()
    return client


@pytest.fixture
def collector(mock_client):
    """Create an EntityCollector with mock client."""
    return EntityCollector(mock_client, namespace="wip", include_inactive=False)


@pytest.fixture
def collector_inactive(mock_client):
    """Create an EntityCollector that includes inactive entities."""
    return EntityCollector(mock_client, namespace="wip", include_inactive=True)


class TestFetchTermRelations:
    """Test term-relation fetching — the status param is load-bearing.

    /term-relations/all defaults an OMITTED status to 'active' (unlike the
    other def-store list routes), so include_inactive must send an explicit
    empty string, which that endpoint defines as "all statuses"."""

    def test_active_only_by_default(self, collector, mock_client):
        mock_client.get.return_value = {"items": []}

        collector.fetch_term_relations("0190a000-0000-7000-0000-000000000001")

        params = mock_client.get.call_args[1]["params"]
        assert params["status"] == "active"

    def test_include_inactive_sends_empty_status_for_all(
        self, collector_inactive, mock_client
    ):
        """The historical bug inverted: '' used to be a match-nothing literal
        filter on the server, so --include-inactive archived ZERO relations."""
        mock_client.get.return_value = {"items": []}

        collector_inactive.fetch_term_relations(
            "0190a000-0000-7000-0000-000000000001"
        )

        params = mock_client.get.call_args[1]["params"]
        assert params["status"] == ""


class TestFetchTerminologies:
    """Test terminology fetching."""

    def test_returns_paginated_results(self, collector, mock_client, sample_terminologies):
        mock_client.fetch_all_paginated.return_value = sample_terminologies

        result = collector.fetch_terminologies()

        assert len(result) == 2
        assert result[0]["terminology_id"] == "0190a000-0000-7000-0000-000000000001"
        assert result[1]["terminology_id"] == "0190a000-0000-7000-0000-000000000002"

    def test_passes_namespace_param(self, collector, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        collector.fetch_terminologies()

        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[1]["params"]["namespace"] == "wip"

    def test_filters_active_by_default(self, collector, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        collector.fetch_terminologies()

        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[1]["params"]["status"] == "active"

    def test_include_inactive_skips_status_filter(self, collector_inactive, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        collector_inactive.fetch_terminologies()

        call_args = mock_client.fetch_all_paginated.call_args
        assert "status" not in call_args[1]["params"]

    def test_uses_def_store_service(self, collector, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        collector.fetch_terminologies()

        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[0][0] == "def-store"
        assert call_args[0][1] == "/terminologies"

    def test_empty_result(self, collector, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        result = collector.fetch_terminologies()
        assert result == []


class TestFetchTerms:
    """Test term fetching per terminology."""

    def test_fetch_terms_for_terminology(self, collector, mock_client, sample_terms):
        mock_client.fetch_all_paginated.return_value = sample_terms[:2]

        result = collector.fetch_terms("0190a000-0000-7000-0000-000000000001")

        assert len(result) == 2
        call_args = mock_client.fetch_all_paginated.call_args
        assert "/terminologies/0190a000-0000-7000-0000-000000000001/terms" in call_args[0][1]

    def test_fetch_all_terms(self, collector, mock_client, sample_terminologies, sample_terms):
        # First call for 0190a000-0000-7000-0000-000000000001 returns 2 terms, second for 0190a000-0000-7000-0000-000000000002 returns 1
        mock_client.fetch_all_paginated.side_effect = [
            sample_terms[:2],  # UK, France
            sample_terms[2:],  # active
        ]

        result = collector.fetch_all_terms(sample_terminologies)

        assert len(result) == 3
        assert mock_client.fetch_all_paginated.call_count == 2


class TestFetchTemplates:
    """Test template fetching."""

    def test_returns_all_versions(self, collector, mock_client, sample_templates):
        mock_client.fetch_all_paginated.return_value = sample_templates

        result = collector.fetch_templates()

        assert len(result) == 3
        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[1]["params"]["latest_only"] == "false"

    def test_passes_namespace(self, collector, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        collector.fetch_templates()

        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[1]["params"]["namespace"] == "wip"

    def test_filters_active_by_default(self, collector, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        collector.fetch_templates()

        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[1]["params"]["status"] == "active"

    def test_uses_template_store(self, collector, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        collector.fetch_templates()

        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[0][0] == "template-store"
        assert call_args[0][1] == "/templates"


class TestFetchDocuments:
    """Test document fetching with deduplication."""

    def test_returns_documents(self, collector, mock_client, sample_documents):
        mock_client.fetch_all_paginated.return_value = sample_documents

        result = collector.fetch_documents()

        assert len(result) == 2

    def test_deduplicates_by_id_and_version(self, collector, mock_client):
        """Duplicate documents across page boundaries are removed."""
        docs = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {"a": 1}},
            {"document_id": "0190d000-0000-7000-0000-000000000002", "version": 1, "data": {"b": 2}},
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {"a": 1}},  # duplicate
            {"document_id": "0190d000-0000-7000-0000-000000000002", "version": 1, "data": {"b": 2}},  # duplicate
        ]
        mock_client.fetch_all_paginated.return_value = docs

        result = collector.fetch_documents()

        assert len(result) == 2
        doc_ids = [d["document_id"] for d in result]
        assert "0190d000-0000-7000-0000-000000000001" in doc_ids
        assert "0190d000-0000-7000-0000-000000000002" in doc_ids

    def test_different_versions_kept_when_all_versions(self, collector, mock_client):
        """Same document_id with different versions are kept in all-versions mode."""
        docs = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 2, "data": {}},
        ]
        mock_client.fetch_all_paginated.return_value = docs

        result = collector.fetch_documents(latest_only=False)

        assert len(result) == 2

    def test_default_version_1(self, collector, mock_client):
        """Documents without version field default to version 1 for dedup."""
        docs = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000001", "data": {}},  # duplicate (both default v1)
        ]
        mock_client.fetch_all_paginated.return_value = docs

        result = collector.fetch_documents()

        assert len(result) == 1

    def test_filters_active_by_default(self, collector, mock_client):
        mock_client.fetch_all_paginated.return_value = []

        collector.fetch_documents()

        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[1]["params"]["status"] == "active"

    def test_latest_only_deduplicates_to_highest_version(self, collector, mock_client):
        """latest_only keeps only the highest version per document_id."""
        docs = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 2, "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000002", "version": 1, "data": {}},
        ]
        mock_client.fetch_all_paginated.return_value = docs

        result = collector.fetch_documents(latest_only=True)

        assert len(result) == 2
        by_id = {d["document_id"]: d for d in result}
        assert by_id["0190d000-0000-7000-0000-000000000001"]["version"] == 2
        assert by_id["0190d000-0000-7000-0000-000000000002"]["version"] == 1

    def test_all_versions_returns_everything(self, collector, mock_client):
        """latest_only=False returns all versions."""
        docs = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 2, "data": {}},
        ]
        mock_client.fetch_all_paginated.return_value = docs

        result = collector.fetch_documents(latest_only=False)

        assert len(result) == 2

    def test_never_passes_latest_only_to_api(self, collector, mock_client):
        """Dedup is always client-side, never server-side aggregation."""
        mock_client.fetch_all_paginated.return_value = []

        collector.fetch_documents(latest_only=True)

        call_args = mock_client.fetch_all_paginated.call_args
        assert "latest_only" not in call_args[1]["params"]


class TestFetchRegistryEntries:
    """Test bulk Registry entry fetching."""

    def test_returns_mapped_entries(self, collector, mock_client):
        mock_client.post.return_value = {
            "results": [
                {
                    "status": "found",
                    "entry_id": "0190a000-0000-7000-0000-000000000001",
                    "namespace": "wip",
                    "entity_type": "terminologies",
                    "matched_composite_key": {"value": "COUNTRY"},
                    "synonyms": [],
                    "source_info": None,
                },
            ],
        }

        result = collector.fetch_registry_entries(["0190a000-0000-7000-0000-000000000001"])

        assert "0190a000-0000-7000-0000-000000000001" in result
        assert result["0190a000-0000-7000-0000-000000000001"]["entry_id"] == "0190a000-0000-7000-0000-000000000001"
        assert result["0190a000-0000-7000-0000-000000000001"]["entity_type"] == "terminologies"
        assert result["0190a000-0000-7000-0000-000000000001"]["primary_composite_key"] == {"value": "COUNTRY"}

    def test_batch_processing(self, collector, mock_client):
        """IDs are batched in groups of 100."""
        ids = [f"0190b000-0000-7000-0000-{i:012d}" for i in range(250)]

        # Return empty results for all batches
        mock_client.post.return_value = {"results": []}

        collector.fetch_registry_entries(ids)

        # Should be 3 batches: 100 + 100 + 50
        assert mock_client.post.call_count == 3

    def test_skips_not_found_entries(self, collector, mock_client):
        mock_client.post.return_value = {
            "results": [
                {"status": "not_found", "entry_id": "TERM-MISSING"},
                {
                    "status": "found",
                    "entry_id": "0190a000-0000-7000-0000-000000000001",
                    "namespace": "wip",
                    "entity_type": "terminologies",
                    "matched_composite_key": {},
                    "synonyms": [],
                },
            ],
        }

        result = collector.fetch_registry_entries(["TERM-MISSING", "0190a000-0000-7000-0000-000000000001"])

        assert "TERM-MISSING" not in result
        assert "0190a000-0000-7000-0000-000000000001" in result

    def test_extracts_synonyms(self, collector, mock_client):
        mock_client.post.return_value = {
            "results": [
                {
                    "status": "found",
                    "entry_id": "0190a000-0000-7000-0000-000000000001",
                    "namespace": "wip",
                    "entity_type": "terminologies",
                    "matched_composite_key": {"value": "COUNTRY"},
                    "synonyms": [
                        {
                            "namespace": "wip",
                            "entity_type": "terminologies",
                            "composite_key": {"external_code": "ISO-3166"},
                        },
                        {
                            "namespace": "other",
                            "entity_type": "terminologies",
                            "composite_key": {"vendor_id": "V-001"},
                        },
                    ],
                },
            ],
        }

        result = collector.fetch_registry_entries(["0190a000-0000-7000-0000-000000000001"])

        synonyms = result["0190a000-0000-7000-0000-000000000001"]["synonyms"]
        assert len(synonyms) == 2
        assert synonyms[0]["composite_key"] == {"external_code": "ISO-3166"}
        assert synonyms[1]["namespace"] == "other"

    def test_empty_ids_returns_empty(self, collector, mock_client):
        result = collector.fetch_registry_entries([])
        assert result == {}
        mock_client.post.assert_not_called()

    def test_handles_api_error_gracefully(self, collector, mock_client):
        """API errors for a batch are caught and don't crash the whole operation."""
        mock_client.post.side_effect = Exception("Connection refused")

        result = collector.fetch_registry_entries(["0190a000-0000-7000-0000-000000000001"])

        # Should return empty dict, not raise
        assert result == {}


class TestExportRegistryEntries:
    """The raw identity surface behind the archive's registry_entries file.

    A not_found id is a missing identity row, and the Registry answers
    not_found for a namespace the key cannot read too — so the ids have to be
    counted out loud: an archive that restores without them leaves those
    entities unresolvable."""

    def test_not_found_ids_do_not_raise_and_the_found_rows_travel(
        self, collector, mock_client
    ):
        mock_client.post.return_value = {
            "results": [
                {"status": "not_found", "entry_id": "DOC-GONE"},
                {"status": "found", "entry_id": "TPL-1", "entry": {"entry_id": "TPL-1"}},
            ],
        }

        rows = collector.export_registry_entries(["DOC-GONE", "TPL-1"])

        assert [r["entry_id"] for r in rows] == ["TPL-1"]

    @patch("wip_toolkit.export.collector.console")
    def test_missing_identity_rows_are_warned_with_their_count_and_an_id(
        self, mock_console, collector, mock_client
    ):
        mock_client.post.return_value = {
            "results": [
                {"status": "not_found", "entry_id": "DOC-GONE"},
                {"status": "found", "entry_id": "TPL-1", "entry": {"entry_id": "TPL-1"}},
                {"status": "not_found", "entry_id": "DOC-GONE-2"},
            ],
        }

        collector.export_registry_entries(["DOC-GONE", "TPL-1", "DOC-GONE-2"])

        printed = [str(c.args[0]) for c in mock_console.print.call_args_list if c.args]
        [warning] = [p for p in printed if "[yellow]" in p]
        assert "2" in warning
        assert "DOC-GONE" in warning

    @patch("wip_toolkit.export.collector.console")
    def test_an_export_that_lost_nothing_prints_no_warning(
        self, mock_console, collector, mock_client
    ):
        mock_client.post.return_value = {
            "results": [{"status": "found", "entry_id": "TPL-1", "entry": {"entry_id": "TPL-1"}}],
        }

        collector.export_registry_entries(["TPL-1"])

        mock_console.print.assert_not_called()

    def test_forbidden_still_raises_rather_than_warns(self, collector, mock_client):
        """Short of admin the whole namespace's identity rows are gone, which
        is not a thing to shrug at."""
        from wip_toolkit.client import WIPClientError

        mock_client.post.return_value = {
            "results": [{"status": "forbidden", "entry_id": "TPL-1"}],
        }

        with pytest.raises(WIPClientError):
            collector.export_registry_entries(["TPL-1"])


class TestTemplateCaching:
    """Test template cache across multiple calls."""

    def test_cache_populated_on_first_call(self, collector, mock_client, sample_templates):
        mock_client.fetch_all_paginated.return_value = sample_templates

        # First call populates cache
        result = collector.fetch_template_by_id("0190c000-0000-7000-0000-000000000001")

        assert len(result) == 1
        assert result[0]["template_id"] == "0190c000-0000-7000-0000-000000000001"

    def test_cache_reused_on_second_call(self, collector, mock_client, sample_templates):
        mock_client.fetch_all_paginated.return_value = sample_templates

        # First call
        collector.fetch_template_by_id("0190c000-0000-7000-0000-000000000001")
        # Second call should reuse cache
        collector.fetch_template_by_id("0190c000-0000-7000-0000-000000000002")

        # fetch_all_paginated should only be called once for the cache
        assert mock_client.fetch_all_paginated.call_count == 1

    def test_fetch_template_by_id_returns_matches(self, collector, mock_client, sample_templates):
        mock_client.fetch_all_paginated.return_value = sample_templates

        result = collector.fetch_template_by_id("0190c000-0000-7000-0000-000000000002")

        assert len(result) == 1
        assert result[0]["value"] == "EMPLOYEE"

    def test_fetch_template_by_id_not_found(self, collector, mock_client, sample_templates):
        mock_client.fetch_all_paginated.return_value = sample_templates

        result = collector.fetch_template_by_id("TPL-NONEXISTENT")

        assert result == []

    def test_fetch_template_versions_by_id(self, collector, mock_client):
        """Multiple versions of same template_id are returned."""
        templates = [
            {"template_id": "0190c000-0000-7000-0000-000000000001", "version": 1, "value": "A"},
            {"template_id": "0190c000-0000-7000-0000-000000000001", "version": 2, "value": "A"},
            {"template_id": "0190c000-0000-7000-0000-000000000002", "version": 1, "value": "B"},
        ]
        mock_client.fetch_all_paginated.return_value = templates

        result = collector.fetch_template_versions_by_id("0190c000-0000-7000-0000-000000000001")

        assert len(result) == 2
        assert all(t["template_id"] == "0190c000-0000-7000-0000-000000000001" for t in result)

    def test_cache_handles_api_error(self, collector, mock_client):
        """If API fails, cache is set to empty list."""
        mock_client.fetch_all_paginated.side_effect = Exception("timeout")

        result = collector.fetch_template_by_id("0190c000-0000-7000-0000-000000000001")

        assert result == []
        # Cache should be set (empty list), not None
        assert collector._template_cache == []


class TestStreamDocuments:
    """Test cursor-based document streaming."""

    def test_yields_pages(self, mock_client):
        """stream_documents yields one list per page."""
        collector = EntityCollector(mock_client, namespace="wip")
        page1_items = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000002", "version": 1, "data": {}},
        ]
        page2_items = [
            {"document_id": "0190d000-0000-7000-0000-000000000003", "version": 1, "data": {}},
        ]
        # stream_documents uses client.get() with manual pagination
        mock_client.get.side_effect = [
            {"items": page1_items},  # page 1: full page (size=2)
            {"items": page2_items},  # page 2: partial page (< size, stops)
        ]

        pages = list(collector.stream_documents(latest_only=False, page_size=2))

        assert len(pages) == 2
        assert len(pages[0]) == 2
        assert len(pages[1]) == 1

    def test_latest_only_deduplicates_within_page(self, mock_client):
        """latest_only keeps highest version per document_id within a page."""
        collector = EntityCollector(mock_client, namespace="wip")
        page_items = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 2, "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000002", "version": 1, "data": {}},
        ]
        mock_client.get.side_effect = [
            {"items": page_items},  # partial page (< default page_size, stops)
        ]

        pages = list(collector.stream_documents(latest_only=True))

        assert len(pages) == 1
        by_id = {d["document_id"]: d for d in pages[0]}
        assert by_id["0190d000-0000-7000-0000-000000000001"]["version"] == 2
        assert "0190d000-0000-7000-0000-000000000002" in by_id

    def test_empty_stream(self, mock_client):
        """Empty result yields nothing."""
        collector = EntityCollector(mock_client, namespace="wip")
        mock_client.get.return_value = {"items": []}

        pages = list(collector.stream_documents())

        assert pages == []

    def test_passes_namespace_and_status(self, mock_client):
        """Correct params passed to client."""
        collector = EntityCollector(mock_client, namespace="wip", include_inactive=False)
        mock_client.get.return_value = {"items": []}

        list(collector.stream_documents(page_size=500))

        call_args = mock_client.get.call_args
        assert call_args[1]["params"]["namespace"] == "wip"
        assert call_args[1]["params"]["status"] == "active"
        assert call_args[1]["params"]["page_size"] == 500


class TestFetchDocumentVersions:
    """Test document version fetching."""

    def test_returns_version_list(self, collector, mock_client):
        mock_client.get.return_value = {
            "versions": [
                {"version": 1, "created_at": "2024-01-01"},
                {"version": 2, "created_at": "2024-06-01"},
            ],
        }

        result = collector.fetch_document_versions("0190d000-0000-7000-0000-000000000001")

        assert len(result) == 2
        mock_client.get.assert_called_once_with(
            "document-store", "/documents/0190d000-0000-7000-0000-000000000001/versions",
        )

    def test_fetch_document_version(self, collector, mock_client):
        expected_doc = {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 2, "data": {"x": 1}}
        mock_client.get.return_value = expected_doc

        result = collector.fetch_document_version("0190d000-0000-7000-0000-000000000001", 2)

        assert result == expected_doc
        mock_client.get.assert_called_once_with(
            "document-store", "/documents/0190d000-0000-7000-0000-000000000001/versions/2",
        )


class TestFetchFiles:
    """Test file metadata and content fetching."""

    def test_fetch_files(self, collector, mock_client):
        files = [
            {"file_id": "FILE-001", "filename": "test.pdf"},
            {"file_id": "FILE-002", "filename": "image.png"},
        ]
        mock_client.fetch_all_paginated.return_value = files

        result = collector.fetch_files()

        assert len(result) == 2
        call_args = mock_client.fetch_all_paginated.call_args
        assert call_args[0][0] == "document-store"
        assert call_args[0][1] == "/files"

    def test_download_file_content(self, collector, mock_client):
        """download_file_content streams chunks straight into the dest handle."""
        def fake_stream(service, path, dest, chunk_size=64 * 1024):
            dest.write(b"\x89PNG binary data")

        mock_client.stream_to_file.side_effect = fake_stream

        sink = BytesIO()
        collector.download_file_content("FILE-001", sink)

        assert sink.getvalue() == b"\x89PNG binary data"
        # Service + path forwarded; dest is whatever the caller passed in.
        call = mock_client.stream_to_file.call_args
        assert call.args[0] == "document-store"
        assert call.args[1] == "/files/FILE-001/content"
        assert call.args[2] is sink


class TestFetchNamespaceConfig:
    """Test namespace config fetching."""

    def test_returns_config(self, collector, mock_client):
        ns_data = {
            "prefix": "wip",
            "description": "Main namespace",
            "isolation_mode": "open",
        }
        mock_client.get.return_value = ns_data

        result = collector.fetch_namespace_config("wip")

        assert result == ns_data
        mock_client.get.assert_called_once_with("registry", "/namespaces/wip")

    def test_returns_none_on_error(self, collector, mock_client):
        mock_client.get.side_effect = Exception("Not found")

        result = collector.fetch_namespace_config("nonexistent")

        assert result is None


class TestFetchTerminologyById:
    """Test single terminology lookup."""

    def test_returns_terminology(self, collector, mock_client):
        term_data = {"terminology_id": "0190a000-0000-7000-0000-000000000001", "value": "COUNTRY"}
        mock_client.get.return_value = term_data

        result = collector.fetch_terminology_by_id("0190a000-0000-7000-0000-000000000001")

        assert result == term_data

    def test_returns_none_on_error(self, collector, mock_client):
        mock_client.get.side_effect = Exception("Not found")

        result = collector.fetch_terminology_by_id("TERM-MISSING")

        assert result is None


class TestFetchAllDocumentVersions:
    """Test expansion from latest-only to all versions."""

    def test_expands_to_all_versions(self, collector, mock_client):
        """Expands a single latest-version doc to all its versions."""
        latest_docs = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 2, "data": {"v": 2}},
        ]

        mock_client.get.side_effect = [
            # fetch_document_versions returns version list
            {"versions": [{"version": 1}, {"version": 2}]},
            # fetch_document_version for v1
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {"v": 1}},
            # fetch_document_version for v2
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 2, "data": {"v": 2}},
        ]

        result = collector.fetch_all_document_versions(latest_docs)

        assert len(result) == 2
        versions = sorted([d["version"] for d in result])
        assert versions == [1, 2]

    def test_deduplicates_across_input_documents(self, collector, mock_client):
        """Same document_id appearing multiple times in input is deduplicated."""
        docs = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {}},
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {}},  # dup
        ]

        mock_client.get.side_effect = [
            {"versions": [{"version": 1}]},
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {}},
        ]

        result = collector.fetch_all_document_versions(docs)

        assert len(result) == 1

    def test_handles_version_fetch_error(self, collector, mock_client):
        """If version listing fails, original documents are preserved."""
        docs = [
            {"document_id": "0190d000-0000-7000-0000-000000000001", "version": 1, "data": {"original": True}},
        ]

        mock_client.get.side_effect = Exception("timeout")

        result = collector.fetch_all_document_versions(docs)

        # Should fall back to original doc
        assert len(result) == 1
        assert result[0]["data"]["original"] is True
