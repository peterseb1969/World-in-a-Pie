"""Pytest configuration and fixtures for Document Store tests.

Uses transport injection to mount the real Registry in-process.
No mock registry, no mock resolution — all ID generation and synonym
resolution goes through the real Registry code via ASGITransport.

Template-Store and Def-Store clients are still mocked (separate services
not mounted in-process).
"""

import json
import os
import sys
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from beanie import init_beanie
from httpx import ASGITransport, AsyncClient
from motor.motor_asyncio import AsyncIOMotorClient

# Add registry src to path for in-process mounting
_registry_src = str(Path(__file__).resolve().parents[2] / "registry" / "src")
if _registry_src not in sys.path:
    sys.path.insert(0, _registry_src)
# def-store too: term values resolve in def-store, and the contract tests
# (test_term_resolution_contract.py) run document writes against the real app
_def_store_src = str(Path(__file__).resolve().parents[2] / "def-store" / "src")
if _def_store_src not in sys.path:
    sys.path.insert(0, _def_store_src)

# Use existing env vars if set, otherwise defaults for local testing
os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017/")
os.environ.setdefault("DATABASE_NAME", "wip_document_store_test")

# Per-worker database isolation: under pytest-xdist every worker is its own
# process running a full session against the shared test-mongo, so all five
# database names this suite touches get the worker id as a suffix — without
# it, workers wipe each other's fixtures mid-flight (the same corruption
# class the machine-wide wip-test.sh lock exists for, one level down).
# ORDER MATTERS: backup_engine reads its four names into module-level
# constants at import, so this block must run before any document_store
# import. The suffixed databases are dropped at session end (per worker).
_XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "")
_DB_ENV_DEFAULTS = {
    "REGISTRY_DATABASE_NAME": "wip_registry",
    "DEF_STORE_DATABASE_NAME": "wip_def_store",
    "TEMPLATE_STORE_DATABASE_NAME": "wip_template_store",
    "DOCUMENT_STORE_DATABASE_NAME": "wip_document_store",
}
for _var, _default in _DB_ENV_DEFAULTS.items():
    os.environ.setdefault(_var, _default)
if _XDIST_WORKER:
    for _var in ("DATABASE_NAME", *_DB_ENV_DEFAULTS):
        os.environ[_var] = f"{os.environ[_var]}_{_XDIST_WORKER}"
os.environ.setdefault("API_KEY", "test_api_key")
os.environ.setdefault("REGISTRY_URL", "http://registry")
os.environ.setdefault("REGISTRY_API_KEY", "test_api_key")
os.environ.setdefault("MASTER_API_KEY", "test_api_key")
os.environ.setdefault("TEMPLATE_STORE_URL", "http://localhost:8003")
os.environ.setdefault("TEMPLATE_STORE_API_KEY", "test_template_store_key")
os.environ.setdefault("DEF_STORE_URL", "http://localhost:8002")
os.environ.setdefault("DEF_STORE_API_KEY", "test_def_store_key")

# Configure namespace-scoped API key for the middleware created at import time.
# This must happen BEFORE importing document_store.main (which calls setup_auth).
# The legacy key (from API_KEY env var) has namespaces=None, which breaks
# namespace derivation in resolve_or_404. Using api_keys_json with an explicit
# namespace ensures resolution works for list/GET endpoints.
os.environ["WIP_AUTH_LEGACY_API_KEY"] = ""  # Suppress legacy key (namespaces=None)
os.environ.setdefault("WIP_AUTH_API_KEYS_JSON", json.dumps([{
    "name": "test",
    "key": os.environ["API_KEY"],
    "owner": "test",
    "groups": ["wip-admins"],
    "namespaces": ["wip"],
}, {
    # Non-admin key scoped to a namespace no test data lives in — exists to
    # exercise permission gates (a wip-admins key bypasses every check, so
    # gate enforcement is untestable with the primary key alone).
    "name": "test-scoped",
    "key": "test_scoped_key",
    "owner": "test-scoped",
    "groups": [],
    "namespaces": ["scoped-test-ns"],
}, {
    # Writers into 'wip' that differ only in whether they can read the
    # closed namespace 'xns-closed' — the inbound-reference gate's two sides.
    "name": "test-xns-reader",
    "key": "test_xns_reader_key",
    "owner": "test-xns-reader",
    "groups": [],
    "namespaces": ["wip", "xns-closed"],
    "grants": {"wip": "write"},
}, {
    # Shaped like a deployer-derived app key: admin on its own namespace,
    # read on 'wip' (the scope's read), nothing else.
    "name": "test-app-shaped",
    "key": "test_app_shaped_key",
    "owner": "app:test",
    "groups": [],
    "namespaces": ["xns-closed", "wip"],
    "grants": {"xns-closed": "admin"},
}, {
    "name": "test-xns-writer",
    "key": "test_xns_writer_key",
    "owner": "test-xns-writer",
    "groups": [],
    "namespaces": ["wip"],
    "grants": {"wip": "write"},
}, {
    # Reads 'xns-closed' and nothing else — not 'wip', where the sample
    # templates live: a reader of documents on a template whose namespace it
    # cannot read.
    "name": "test-xns-only",
    "key": "test_xns_only_key",
    "owner": "test-xns-only",
    "groups": [],
    "namespaces": ["xns-closed"],
    "grants": {"xns-closed": "read"},
}, {
    # Admin on 'wip' alone: a backup or restore job that also covers another
    # namespace must stay out of its reach (deleting it needs admin on all).
    "name": "test-wip-admin",
    "key": "test_wip_admin_key",
    "owner": "test-wip-admin",
    "groups": [],
    "namespaces": ["wip"],
    "grants": {"wip": "admin"},
}, {
    # A platform service key (wip-services, never namespace-scoped): passes
    # the privileged gates, refused by the wip-admins-only ones.
    "name": "test-services",
    "key": "test_services_key",
    "owner": "test-services",
    "groups": ["wip-services"],
}]))


# Models and apps (must be after env var setup; sorted as one block for ruff I001)
from def_store.models.audit_log import TermAuditLog  # noqa: E402
from def_store.models.term import Term  # noqa: E402
from def_store.models.term_relation import TermRelation  # noqa: E402
from def_store.models.terminology import Terminology  # noqa: E402
from document_store.main import app  # noqa: E402
from document_store.models.backup_job import BackupJob  # noqa: E402
from document_store.models.document import Document  # noqa: E402
from document_store.models.file import File  # noqa: E402
from document_store.models.restore_provenance import RestoreProvenance  # noqa: E402
from document_store.services.def_store_client import DefStoreClient  # noqa: E402
from document_store.services.registry_client import RegistryClient  # noqa: E402
from document_store.services.template_store_client import TemplateStoreClient  # noqa: E402
from registry.main import app as registry_app  # noqa: E402
from registry.models.composite_key_claim import CompositeKeyClaim  # noqa: E402
from registry.models.deletion_journal import DeletionJournal  # noqa: E402
from registry.models.entry import RegistryEntry  # noqa: E402
from registry.models.grant import NamespaceGrant  # noqa: E402
from registry.models.id_counter import IdCounter  # noqa: E402
from registry.models.namespace import Namespace  # noqa: E402
from registry.models.reservation import RuntimeReservation  # noqa: E402
from registry.services.auth import AuthService  # noqa: E402
from wip_auth import AuthConfig, set_auth_config  # noqa: E402
from wip_auth.resolve import clear_resolution_cache, set_resolve_transport  # noqa: E402

# ---------------------------------------------------------------------------
# Template definitions (the template DATA — keys are assigned dynamically
# after registering in the real Registry)
# ---------------------------------------------------------------------------

_TEMPLATE_DEFS = [
    {
        "legacy_key": "0190c000-0000-7000-0000-000000000001",
        "value": "PERSON",
        "label": "Person Template",
        "version": 1,
        "status": "active",
        "identity_fields": ["national_id"],
        "fields": [
            {
                "name": "national_id",
                "label": "National ID",
                "type": "string",
                "mandatory": True,
                "validation": {"pattern": r"^\d{9}$"},
            },
            {
                "name": "first_name",
                "label": "First Name",
                "type": "string",
                "mandatory": True,
                "validation": {"min_length": 1, "max_length": 100},
            },
            {
                "name": "last_name",
                "label": "Last Name",
                "type": "string",
                "mandatory": True,
            },
            {
                "name": "birth_date",
                "label": "Birth Date",
                "type": "date",
                "mandatory": False,
            },
            {
                "name": "gender",
                "label": "Gender",
                "type": "term",
                "terminology_ref": "GENDER",
                "mandatory": False,
            },
            {
                "name": "age",
                "label": "Age",
                "type": "integer",
                "mandatory": False,
                "validation": {"minimum": 0, "maximum": 150},
            },
            {
                "name": "email",
                "label": "Email",
                "type": "string",
                "mandatory": False,
                "validation": {"pattern": r"^[\w\.-]+@[\w\.-]+\.\w+$"},
            },
        ],
        "rules": [],
    },
    {
        # Nested template for NESTED_TERM_IDENTITY (CASE-1090).
        "legacy_key": "TPL-NESTED-ADDRESS",
        "value": "NESTED_ADDRESS",
        "label": "Nested Address",
        "version": 1,
        "status": "active",
        "identity_fields": [],
        "fields": [
            {"name": "street", "label": "Street", "type": "string", "mandatory": False},
            {"name": "country", "label": "Country", "type": "term",
             "terminology_ref": "COUNTRY", "mandatory": True},
        ],
        "rules": [],
    },
    {
        # A term at a dotted identity path (address.country) feeds its
        # resolved term_id like a top-level one: aliases are one identity.
        "legacy_key": "TPL-NESTED-TERM-IDENTITY",
        "value": "NESTED_TERM_IDENTITY",
        "label": "Nested Term Identity",
        "version": 1,
        "status": "active",
        "identity_fields": ["name", "address.country"],
        "referent_identity_paths": ["address.country"],
        "fields": [
            {"name": "name", "label": "Name", "type": "string", "mandatory": True},
            {"name": "address", "label": "Address", "type": "object",
             "template_ref": "TPL-NESTED-ADDRESS", "template_ref_version": 1,
             "mandatory": True},
        ],
        "rules": [],
    },
    {
        # Term-typed identity field: the CASE-847 resolved-referent feed —
        # aliases of one term converge on one document; resolution outage on
        # the identity field fails the write (fail-closed).
        "legacy_key": "0190c000-0000-7000-0000-00000000084a",
        "value": "TERM_IDENTITY",
        "label": "Term-Identity Template",
        "version": 1,
        "status": "active",
        "identity_fields": ["category"],
        "fields": [
            {
                "name": "category",
                "label": "Category",
                "type": "term",
                "terminology_ref": "GENDER",
                "mandatory": True,
            },
            {"name": "note", "label": "Note", "type": "string", "mandatory": False},
        ],
        "rules": [],
    },
    {
        "legacy_key": "0190c000-0000-7000-0000-000000000002",
        "value": "EMPLOYEE",
        "label": "Employee Template",
        "version": 1,
        "status": "active",
        "identity_fields": ["employee_id", "company_id"],
        "fields": [
            {"name": "employee_id", "label": "Employee ID", "type": "string", "mandatory": True},
            {"name": "company_id", "label": "Company ID", "type": "string", "mandatory": True},
            {"name": "name", "label": "Name", "type": "string", "mandatory": True},
            {"name": "department", "label": "Department", "type": "string", "mandatory": False},
            {"name": "manager_id", "label": "Manager ID", "type": "string", "mandatory": False},
        ],
        "rules": [
            {
                "type": "conditional_required",
                "conditions": [{"field": "department", "operator": "exists", "value": True}],
                "target_field": "manager_id",
                "required": True,
                "error_message": "Manager ID is required when department is specified",
            }
        ],
    },
    {
        "legacy_key": "TPL-INACTIVE",
        "value": "INACTIVE",
        "label": "Inactive Template",
        "version": 1,
        "status": "inactive",
        "identity_fields": [],
        "fields": [],
        "rules": [],
    },
    {
        "legacy_key": "TPL-NO-IDENTITY",
        "value": "NO_IDENTITY",
        "label": "Template Without Identity Fields",
        "version": 1,
        "status": "active",
        "identity_fields": [],
        "fields": [
            {"name": "title", "label": "Title", "type": "string", "mandatory": True},
            {"name": "notes", "label": "Notes", "type": "string", "mandatory": False},
        ],
        "rules": [],
    },
    # --- Phase-2 relationship-template fixtures ---
    {
        "legacy_key": "TPL-EXPERIMENT",
        "value": "EXPERIMENT",
        "label": "Experiment",
        "version": 1,
        "status": "active",
        "identity_fields": ["experiment_id"],
        "fields": [
            {"name": "experiment_id", "label": "Experiment ID", "type": "string", "mandatory": True},
            {"name": "name", "label": "Name", "type": "string", "mandatory": False},
        ],
        "rules": [],
    },
    {
        "legacy_key": "TPL-MOLECULE",
        "value": "MOLECULE",
        "label": "Molecule",
        "version": 1,
        "status": "active",
        "identity_fields": ["molecule_id"],
        "fields": [
            {"name": "molecule_id", "label": "Molecule ID", "type": "string", "mandatory": True},
            {"name": "name", "label": "Name", "type": "string", "mandatory": False},
        ],
        "rules": [],
    },
    {
        "legacy_key": "TPL-EXPERIMENT-INPUT",
        "value": "EXPERIMENT_INPUT",
        "label": "Experiment Input",
        "version": 1,
        "status": "active",
        "identity_fields": ["source_ref", "target_ref"],
        "usage": "relationship",
        "source_templates": ["EXPERIMENT"],
        "target_templates": ["MOLECULE"],
        "fields": [
            {
                "name": "source_ref", "label": "Source", "type": "reference",
                "reference_type": "document",
                "target_templates": ["EXPERIMENT"],
                "mandatory": True,
            },
            {
                "name": "target_ref", "label": "Target", "type": "reference",
                "reference_type": "document",
                "target_templates": ["MOLECULE"],
                "mandatory": True,
            },
            {"name": "role", "label": "Role", "type": "string", "mandatory": False},
        ],
        "rules": [],
    },
    # --- Phase-3 versioned=false fixture ---
    # An entity template with versioned=False to exercise the
    # overwrite-in-place lifecycle without the extra relationship-template
    # plumbing. Same machinery — the branch is on template.versioned alone.
    {
        "legacy_key": "TPL-LATEST-ONLY-NOTE",
        "value": "LATEST_ONLY_NOTE",
        "label": "Latest-only Note",
        "version": 1,
        "status": "active",
        "identity_fields": ["note_id"],
        "versioned": False,
        "fields": [
            {"name": "note_id", "label": "Note ID", "type": "string", "mandatory": True},
            {"name": "body", "label": "Body", "type": "string", "mandatory": False},
        ],
        "rules": [],
    },
    # --- CASE-343 header_fields fixture ---
    # Template with explicit header_fields covering both data.* and
    # metadata.custom.* paths. CASE_RECORD-shaped to mirror APP-KB's
    # real schema (`case_number` in data, `case_status` in metadata.custom).
    # Exercises the peer-projection's template-aware path including the
    # metadata.custom.<name> branch.
    {
        "legacy_key": "TPL-CASE-RECORD",
        "value": "CASE_RECORD",
        "label": "Case Record",
        "version": 1,
        "status": "active",
        "identity_fields": ["case_number"],
        "header_fields": ["case_number", "metadata.custom.case_status"],
        "fields": [
            {"name": "case_number", "label": "Case number", "type": "integer", "mandatory": True},
            {"name": "title", "label": "Title", "type": "string", "mandatory": False},
            {"name": "doc_status", "label": "Doc status", "type": "string", "mandatory": False},
        ],
        "rules": [],
    },
    # Two templates whose identity field shares a name: the same title under
    # each must be two documents, and their identity-values synonyms must not
    # collide (they are qualified by template).
    {
        "legacy_key": "TPL-CHAPTER-Q",
        "value": "CHAPTER_Q",
        "label": "Chapter (qualifier tests)",
        "version": 1,
        "status": "active",
        "identity_fields": ["title"],
        "fields": [{"name": "title", "label": "Title", "type": "string", "mandatory": True}],
        "rules": [],
    },
    {
        "legacy_key": "TPL-SCENE-Q",
        "value": "SCENE_Q",
        "label": "Scene (qualifier tests)",
        "version": 1,
        "status": "active",
        "identity_fields": ["title"],
        "fields": [{"name": "title", "label": "Title", "type": "string", "mandatory": True}],
        "rules": [],
    },
    # A plain (non-edge) document reference, for namespace-isolation tests.
    {
        "legacy_key": "TPL-HOLDER-Q",
        "value": "HOLDER_Q",
        "label": "Holder (isolation tests)",
        "version": 1,
        "status": "active",
        "identity_fields": ["name"],
        "fields": [
            {"name": "name", "label": "Name", "type": "string", "mandatory": True},
            {"name": "ref", "label": "Ref", "type": "reference",
             "reference_type": "document", "target_templates": ["TPL-CHAPTER-Q"]},
        ],
        "rules": [],
    },
    # Business-key (dict) references: one field whose two target templates
    # share an identity field, and one whose target's identity is a term.
    {
        "legacy_key": "TPL-HOLDER-TWO-Q",
        "value": "HOLDER_TWO_Q",
        "label": "Holder of chapter or scene",
        "version": 1,
        "status": "active",
        "identity_fields": ["name"],
        "fields": [
            {"name": "name", "label": "Name", "type": "string", "mandatory": True},
            {"name": "ref", "label": "Ref", "type": "reference", "reference_type": "document",
             "target_templates": ["TPL-CHAPTER-Q", "TPL-SCENE-Q"]},
        ],
        "rules": [],
    },
    {
        "legacy_key": "TPL-HOLDER-TERM-Q",
        "value": "HOLDER_TERM_Q",
        "label": "Holder of a term-identity document",
        "version": 1,
        "status": "active",
        "identity_fields": ["name"],
        "fields": [
            {"name": "name", "label": "Name", "type": "string", "mandatory": True},
            {"name": "ref", "label": "Ref", "type": "reference", "reference_type": "document",
             "target_templates": ["0190c000-0000-7000-0000-00000000084a"]},
        ],
        "rules": [],
    },
    # A one-template hierarchy whose identity includes the parent reference
    # (CASE-1638): a node's identity synonym must not make it a bearer of its
    # parent's name.
    {
        "legacy_key": "TPL-ROOT-Q",
        "value": "ROOT_Q",
        "label": "Tree root",
        "version": 1,
        "status": "active",
        "identity_fields": ["name"],
        "fields": [{"name": "name", "label": "Name", "type": "string", "mandatory": True}],
        "rules": [],
    },
    {
        "legacy_key": "TPL-NODE-Q",
        "value": "NODE_Q",
        "label": "Tree node",
        "version": 1,
        "status": "active",
        "identity_fields": ["name", "parent"],
        "fields": [
            {"name": "name", "label": "Name", "type": "string", "mandatory": True},
            {"name": "parent", "label": "Parent", "type": "reference", "mandatory": True,
             "reference_type": "document", "target_templates": ["TPL-ROOT-Q", "TPL-NODE-Q"]},
        ],
        "rules": [],
    },
    # --- CASE-343 relationship-edge fixture for CASE_RECORD ---
    # An edge connecting two CASE_RECORD docs so the peer-projection path
    # is exercised against the CASE-343 fixture.
    {
        "legacy_key": "TPL-REFERENCES",
        "value": "REFERENCES",
        "label": "References",
        "version": 1,
        "status": "active",
        "identity_fields": ["source_ref", "target_ref"],
        "usage": "relationship",
        "source_templates": ["CASE_RECORD"],
        "target_templates": ["CASE_RECORD"],
        "fields": [
            {
                "name": "source_ref", "label": "Source", "type": "reference",
                "reference_type": "document",
                "target_templates": ["CASE_RECORD"],
                "mandatory": True,
            },
            {
                "name": "target_ref", "label": "Target", "type": "reference",
                "reference_type": "document",
                "target_templates": ["CASE_RECORD"],
                "mandatory": True,
            },
        ],
        "rules": [],
    },
    # --- CASE-354 tier-2 auto-include fixtures ---
    # Entity templates with identity != title that DO declare title +
    # doc_status. Exercises the CASE-354 refinement: tier-2 projection
    # should auto-include title and doc_status when the template
    # declares those fields, alongside identity_fields.
    {
        "legacy_key": "TPL-LESSON",
        "value": "LESSON",
        "label": "Lesson",
        "version": 1,
        "status": "active",
        "identity_fields": ["lesson_id"],
        # NO header_fields — falls through to tier 2.
        "fields": [
            {"name": "lesson_id", "label": "Lesson ID", "type": "string", "mandatory": True},
            {"name": "title", "label": "Title", "type": "string", "mandatory": False},
            {"name": "doc_status", "label": "Doc status", "type": "string", "mandatory": False},
            {"name": "body", "label": "Body", "type": "string", "mandatory": False},
        ],
        "rules": [],
    },
    # Identity != title, title declared but doc_status NOT declared.
    # Verifies the "if field declared" guard fires per-field.
    {
        "legacy_key": "TPL-LESSON-NO-STATUS",
        "value": "LESSON_NO_STATUS",
        "label": "Lesson (no status)",
        "version": 1,
        "status": "active",
        "identity_fields": ["lesson_id"],
        "fields": [
            {"name": "lesson_id", "label": "Lesson ID", "type": "string", "mandatory": True},
            {"name": "title", "label": "Title", "type": "string", "mandatory": False},
            # NO doc_status field.
        ],
        "rules": [],
    },
    # Edge connecting LESSON ↔ LESSON_NO_STATUS so the CASE-354 tests can
    # render either as the peer.
    {
        "legacy_key": "TPL-MENTIONS",
        "value": "MENTIONS",
        "label": "Mentions",
        "version": 1,
        "status": "active",
        "identity_fields": ["source_ref", "target_ref"],
        "usage": "relationship",
        "source_templates": ["LESSON", "LESSON_NO_STATUS"],
        "target_templates": ["LESSON", "LESSON_NO_STATUS"],
        "fields": [
            {
                "name": "source_ref", "label": "Source", "type": "reference",
                "reference_type": "document",
                "target_templates": ["LESSON", "LESSON_NO_STATUS"],
                "mandatory": True,
            },
            {
                "name": "target_ref", "label": "Target", "type": "reference",
                "reference_type": "document",
                "target_templates": ["LESSON", "LESSON_NO_STATUS"],
                "mandatory": True,
            },
        ],
        "rules": [],
    },
]

# Populated per-test by the client fixture after registering in real Registry.
# Keyed by BOTH UUID7 (canonical) and legacy key (0190c000-0000-7000-0000-000000000001 etc.) for
# backward compatibility with mock template_store_client lookups.
SAMPLE_TEMPLATES: dict[str, dict] = {}

# Maps legacy key → real UUID7 template_id (populated per-test)
_TEMPLATE_ID_MAP: dict[str, str] = {}


async def _register_templates_in_registry(registry_transport):
    """Register template entries in Registry and return legacy→UUID7 mapping.

    Also registers synonyms so that both the legacy key (0190c000-0000-7000-0000-000000000001) and
    the value name (PERSON) resolve to the canonical UUID7 ID.
    """
    api_key = os.environ["MASTER_API_KEY"]
    headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
    mapping: dict[str, str] = {}

    # Batched, not per-template (CASE-770): the register and synonyms/add
    # endpoints are both bulk (list bodies), so all templates register in
    # ONE round-trip and all their synonyms in ONE more — 2 in-process
    # calls instead of 2 per template. This fixture runs once per test
    # (function scope, motor is loop-bound), so per-test setup was the
    # suite's dominant cost; collapsing ~2N round-trips to 2 removes the
    # bulk of it without weakening isolation (same entries, same synonyms).
    async with AsyncClient(transport=registry_transport, base_url="http://registry") as client:
        resp = await client.post(
            "/api/registry/entries/register",
            headers=headers,
            json=[
                {
                    "namespace": "wip",
                    "entity_type": "templates",
                    "composite_key": {"value": tdef["value"], "label": tdef["label"]},
                }
                for tdef in _TEMPLATE_DEFS
            ],
        )
        assert resp.status_code == 200, f"Register templates failed: {resp.text}"
        results = resp.json()["results"]
        assert len(results) == len(_TEMPLATE_DEFS), (
            f"register returned {len(results)} results for {len(_TEMPLATE_DEFS)} templates"
        )

        synonyms = []
        for tdef, result in zip(_TEMPLATE_DEFS, results, strict=True):
            entry_id = result["registry_id"]
            mapping[tdef["legacy_key"]] = entry_id
            # Value-based + legacy-key synonyms so both resolve to the ID.
            for syn_value in (tdef["value"], tdef["legacy_key"]):
                synonyms.append({
                    "target_id": entry_id,
                    "synonym_namespace": "wip",
                    "synonym_entity_type": "templates",
                    "synonym_composite_key": {
                        "ns": "wip", "type": "template", "value": syn_value,
                    },
                })

        await client.post(
            "/api/registry/synonyms/add", headers=headers, json=synonyms,
        )

    return mapping


def _build_sample_templates(id_map: dict[str, str]) -> dict[str, dict]:
    """Build SAMPLE_TEMPLATES dict keyed by both UUID7 and legacy keys."""
    templates: dict[str, dict] = {}

    for tdef in _TEMPLATE_DEFS:
        real_id = id_map[tdef["legacy_key"]]
        template_data = {
            "template_id": real_id,
            "value": tdef["value"],
            "label": tdef["label"],
            "version": tdef["version"],
            "status": tdef["status"],
            "namespace": "wip",
            "identity_fields": tdef["identity_fields"],
            # CASE-343 — pass through header_fields so peer-projection
            # template-aware path resolves correctly. Defaults to [] when
            # omitted so legacy fixtures (which don't declare it) fall
            # through to the identity_fields fallback in projection logic.
            "header_fields": tdef.get("header_fields", []),
            # A target_templates entry naming a fixture's legacy key becomes
            # that template's canonical id: a bare value resolves only in the
            # document's own namespace, so a document outside "wip" must name
            # a "wip" template by id. Copied, never mutated in place — the
            # defs are rebuilt per test with fresh ids.
            "fields": [
                {**f, "target_templates": [id_map.get(t, t) for t in f["target_templates"]]}
                if f.get("target_templates")
                # A nested template_ref naming a fixture's legacy key likewise.
                else {**f, "template_ref": id_map.get(f["template_ref"], f["template_ref"])}
                if f.get("template_ref") else f
                for f in tdef["fields"]
            ],
            # What the template store records on a written version (None:
            # stored before it existed, which the hasher must handle too).
            "referent_identity_paths": tdef.get("referent_identity_paths"),
            "rules": tdef["rules"],
            # Phase-1 fields — pass through with sensible defaults so legacy
            # template defs (which omit them) still produce valid mock data.
            "usage": tdef.get("usage", "entity"),
            "source_templates": tdef.get("source_templates", []),
            "target_templates": tdef.get("target_templates", []),
            "versioned": tdef.get("versioned", True),
        }
        # Key by canonical UUID7 (for lookups after resolution)
        templates[real_id] = template_data
        # Key by legacy key (for backward compat with test code)
        templates[tdef["legacy_key"]] = template_data
        # Key by value code (for table_view and other endpoints that pass
        # the value code directly to the mock template client). The real
        # client sends a bare value unchanged to GET /templates/{value},
        # where template-store resolves it; tests of hidden-vs-missing
        # answers address templates by canonical id, so this key does not
        # stand in for a resolution those tests depend on.
        templates[tdef["value"]] = template_data

    return templates


# Per-(key, version) template overrides for tests that need MULTIPLE active
# versions of one template — e.g. the migrate primitive (CASE-491), which
# resolves a source and a target version that differ. Keyed by
# (template_key, version) where template_key is any SAMPLE_TEMPLATES key
# (canonical UUID, legacy key, or value) and version is the int passed to the
# client. Empty by default → zero effect on existing tests. Tests populate it
# and must clear it in teardown (see the `version_overrides` fixture).
VERSIONED_TEMPLATE_OVERRIDES: dict[tuple[str, int], dict] = {}


def create_mock_template_store_client():
    """Create a mock Template Store client for testing.

    Looks up templates in SAMPLE_TEMPLATES (keyed by both UUID7 and legacy),
    consulting VERSIONED_TEMPLATE_OVERRIDES first when a specific version is
    requested.
    """
    mock_client = AsyncMock(spec=TemplateStoreClient)

    async def mock_get_template(template_id=None, template_value=None, resolve_inheritance=True, version=None):
        # Version-specific override wins when a concrete version is requested
        # (multi-version tests). Falls through to the single-version
        # SAMPLE_TEMPLATES otherwise — preserving legacy behaviour, since
        # SAMPLE_TEMPLATES holds one version per template.
        if version is not None:
            key = template_id or template_value
            override = VERSIONED_TEMPLATE_OVERRIDES.get((key, version))
            if override is not None:
                return override
        if template_id and template_id in SAMPLE_TEMPLATES:
            return SAMPLE_TEMPLATES[template_id]
        # Also try looking up by value
        if template_value:
            for t in SAMPLE_TEMPLATES.values():
                if t["value"] == template_value:
                    return t
        return None

    async def mock_get_template_resolved(template_id, version=None):
        return await mock_get_template(template_id=template_id, version=version)

    async def mock_template_exists(template_ref):
        if template_ref in SAMPLE_TEMPLATES:
            return SAMPLE_TEMPLATES[template_ref]["status"] == "active"
        return False

    async def mock_health_check():
        return True

    mock_client.get_template = mock_get_template
    mock_client.get_template_resolved = mock_get_template_resolved
    mock_client.template_exists = mock_template_exists
    mock_client.health_check = mock_health_check

    return mock_client


def create_mock_def_store_client():
    """Create a mock Def-Store client for testing.

    Template-store validates terminology references via Def-Store.
    We mock this because Def-Store is a separate service not mounted
    in-process.
    """
    mock_client = AsyncMock(spec=DefStoreClient)

    VALID_TERMS = {
        "GENDER": ["M", "F", "O"],
        "COUNTRY": ["USA", "UK", "CA"],
    }

    async def mock_get_terminology(terminology_ref, namespace=None):
        # Any UUID-shaped ID (from the real Registry) or a known test name
        if len(terminology_ref) > 8 and "-" in terminology_ref:
            return {"terminology_id": terminology_ref, "status": "active"}
        if terminology_ref in VALID_TERMS:
            return {"terminology_id": f"TERM-{terminology_ref}", "status": "active"}
        return None

    def _mock_term_id(value: str) -> str:
        # One stable term_id per term, case-insensitively: "M" and "m" model
        # aliases of one term (one id), "M" and "F" model two distinct terms.
        # Mirrors real Def-Store alias resolution so resolved-referent
        # identity is testable against the mock.
        import hashlib as _hashlib
        suffix = _hashlib.sha256(value.lower().encode()).hexdigest()[:12]
        return f"0190b000-0000-7000-8000-{suffix}"

    async def mock_validate_value(terminology_ref, value, namespace=None):
        # Strip prefix for lookup
        code = terminology_ref
        for prefix in ("TERM-",):
            if terminology_ref.startswith(prefix):
                code = terminology_ref[len(prefix):]
                break
        if code in VALID_TERMS and value.upper() in VALID_TERMS[code]:
            return {"valid": True, "matched_term": {"term_id": _mock_term_id(value), "value": value}}
        return {"valid": False, "suggestion": None}

    async def mock_validate_values_bulk(items, namespace=None):
        results = []
        for item in items:
            terminology_ref = item["terminology_ref"]
            value = item["value"]
            code = terminology_ref
            for prefix in ("TERM-",):
                if terminology_ref.startswith(prefix):
                    code = terminology_ref[len(prefix):]
                    break
            if code in VALID_TERMS and value.upper() in VALID_TERMS[code]:
                results.append({"valid": True, "matched_term": {"term_id": _mock_term_id(value), "value": value}})
            else:
                results.append({"valid": False, "suggestion": None})
        return results

    async def mock_health_check():
        return True

    mock_client.get_terminology = mock_get_terminology
    mock_client.validate_value = mock_validate_value
    mock_client.validate_values_bulk = mock_validate_values_bulk
    mock_client.health_check = mock_health_check

    return mock_client


# The one loop-bound beanie initialization per worker process. Under the
# session-scoped test loop the motor client stays valid for the whole
# session, so init_beanie runs ONCE over the union of every model any
# fixture needs — the per-test re-init existed only because function-scoped
# loops kept invalidating the loop-bound motor client. A single union init
# also removes the double-init database-binding drift the old per-call init
# warned about ("Namespace not found" when beanie rebinds Registry models).
_ALL_TEST_MODELS = [
    # Registry models
    Namespace, RegistryEntry, IdCounter, NamespaceGrant, DeletionJournal,
    CompositeKeyClaim,  # register_keys claims composite keys here
    RuntimeReservation,  # namespace upsert reads runtime reservations
    # Document-Store models — union of every fixture's needs
    Document, BackupJob, File, RestoreProvenance,
    # Def-Store models (the real def-store app in the term-resolution contract tests)
    Terminology, Term, TermAuditLog, TermRelation,
]
_beanie_initialized = False


async def _ensure_beanie(mongo_client) -> None:
    global _beanie_initialized
    if _beanie_initialized:
        return
    await init_beanie(
        database=mongo_client[os.environ["DATABASE_NAME"]],
        document_models=_ALL_TEST_MODELS,
    )
    _beanie_initialized = True


async def setup_registry_and_app(mongo_client, document_models=None):
    """Common setup: init real Registry, register templates, configure auth.

    Used by both the main `client` fixture and the `file_client` fixture
    in test_files.py. Returns (real_registry, registry_transport) so callers
    can wire them into their patch context.
    """
    if document_models is None:
        document_models = [Document, BackupJob]

    await _ensure_beanie(mongo_client)

    # Clean all collections
    await RegistryEntry.delete_all()
    await Namespace.delete_all()
    await IdCounter.delete_all()
    await NamespaceGrant.delete_all()
    await DeletionJournal.delete_all()
    await CompositeKeyClaim.delete_all()
    for model in document_models:
        await model.delete_all()
    # The startup-built install-wide document id index, as the service has it
    # (built after the clear, so leftovers of an earlier test cannot block it).
    from document_store.models.document import ensure_install_unique_document_id_index

    await ensure_install_unique_document_id_index()

    registry_app.state.mongodb_client = mongo_client
    AuthService.initialize(master_key=os.environ["MASTER_API_KEY"])

    # Create test namespaces. 'other-ns' exists so the cross-namespace
    # relationship-rejection tests actually run instead of skipping (CASE-788);
    # 'xns-closed' (closed to inbound references, the default) holds the
    # targets of the cross-namespace reference and edge tests.
    for prefix in ("wip", "test-ns", "other-ns", "xns-closed"):
        await Namespace(namespace_id=str(uuid.uuid4()), prefix=prefix, description=f"Test namespace: {prefix}").insert()

    # Mount Registry in-process
    registry_transport = ASGITransport(app=registry_app)

    # Register template entries in Registry and get UUID7 IDs
    _TEMPLATE_ID_MAP.clear()
    _TEMPLATE_ID_MAP.update(await _register_templates_in_registry(registry_transport))
    SAMPLE_TEMPLATES.clear()
    SAMPLE_TEMPLATES.update(_build_sample_templates(_TEMPLATE_ID_MAP))

    app.state.mongodb_client = mongo_client

    # Configure API key with namespace scope so resolution can derive
    # namespace from identity (needed for list/GET where namespace is optional)
    config = AuthConfig(
        mode="api_key_only",
        api_keys_json=json.dumps([{
            "name": "test",
            "key": os.environ["API_KEY"],
            "owner": "test",
            "groups": ["wip-admins"],
            "namespaces": ["wip"],
        }]),
    )
    set_auth_config(config)

    # Wire real RegistryClient with module-level transport injection
    # (CASE-398: per-instance transport= kwarg is gone).
    from document_store.services.registry_client import set_registry_transport
    set_registry_transport(registry_transport)
    real_registry = RegistryClient(
        base_url="http://registry",
        api_key=os.environ["MASTER_API_KEY"],
    )

    # Wire real resolution with transport injection
    set_resolve_transport(registry_transport)
    clear_resolution_cache()

    return real_registry, registry_transport


async def _ensure_mongo_reachable(mongo_client: AsyncIOMotorClient, uri: str) -> None:
    """Fail fast with a clear error if MongoDB isn't reachable.

    motor's default behavior is retry-forever-with-backoff; before this
    check, an unreachable mongo (CASE-320) caused tests to hang silently
    with no diagnostic. The 5s serverSelectionTimeoutMS bound + explicit
    ping turns that into a clear, actionable error inside 5 seconds —
    regardless of whether pytest was invoked via wip-test.sh, an IDE,
    or directly.
    """
    from pymongo.errors import ServerSelectionTimeoutError

    try:
        await mongo_client.admin.command("ping")
    except ServerSelectionTimeoutError:
        raise RuntimeError(
            f"MongoDB at {uri} is not reachable within 5s. "
            f"Run scripts/wip-test.sh (auto-provisions test-mongo), "
            f"or set MONGO_URI to your own instance, or start test-mongo manually: "
            f"podman run -d --name test-mongo -p 27017:27017 mongo:7"
        ) from None


@pytest_asyncio.fixture(scope="session")
async def session_mongo_client() -> AsyncGenerator[AsyncIOMotorClient, None]:
    """One motor client for the whole session (per xdist worker).

    Valid only because the test loop is session-scoped (pytest.ini): motor
    clients are event-loop-bound, and the per-test client rebuild this
    replaces existed to survive function-scoped loops. Teardown drops this
    worker's databases so suffixed per-worker DBs don't accumulate on the
    shared test-mongo.
    """
    mongo_uri = os.environ["MONGO_URI"]
    mongo_client = AsyncIOMotorClient(mongo_uri, serverSelectionTimeoutMS=5000)
    await _ensure_mongo_reachable(mongo_client, mongo_uri)
    yield mongo_client
    for var in ("DATABASE_NAME", *_DB_ENV_DEFAULTS):
        await mongo_client.drop_database(os.environ[var])
    mongo_client.close()


@pytest_asyncio.fixture(scope="function")
async def client(session_mongo_client) -> AsyncGenerator[AsyncClient, None]:
    """Create test client with real Registry mounted in-process."""
    mongo_client = session_mongo_client
    real_registry, _transport = await setup_registry_and_app(mongo_client)

    # Mock Template-Store and Def-Store clients (separate services)
    mock_template_store = create_mock_template_store_client()
    mock_def_store = create_mock_def_store_client()

    # Patch singleton getters — NO resolve_entity_id mock
    with (
        patch('document_store.services.document_service.get_registry_client', return_value=real_registry),
        patch('document_store.services.document_service.get_template_store_client', return_value=mock_template_store),
        patch('document_store.services.validation_service.get_template_store_client', return_value=mock_template_store),
        patch('document_store.services.validation_service.get_def_store_client', return_value=mock_def_store),
        patch('document_store.main.get_registry_client', return_value=real_registry),
        patch('document_store.main.get_template_store_client', return_value=mock_template_store),
        patch('document_store.main.get_def_store_client', return_value=mock_def_store),
        patch('document_store.api.table_view.get_template_store_client', return_value=mock_template_store),
        patch('document_store.api.import_api.get_template_store_client', return_value=mock_template_store),
        patch('document_store.services.identity_migration.get_template_store_client', return_value=mock_template_store),
        patch('document_store.services.identity_migration.get_registry_client', return_value=real_registry),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac

    # Cleanup
    set_resolve_transport(None)
    from document_store.services.registry_client import clear_registry_transport
    clear_registry_transport()
    clear_resolution_cache()


@pytest.fixture
def api_key() -> str:
    """Return the test API key."""
    return os.environ["API_KEY"]


@pytest.fixture
def auth_headers(api_key: str) -> dict:
    """Return headers with API key for authenticated requests."""
    return {"X-API-Key": api_key}


@pytest.fixture
def sample_person_data() -> dict:
    """Sample valid person document data."""
    return {
        "national_id": "123456789",
        "first_name": "John",
        "last_name": "Doe",
        "birth_date": "1990-01-15",
        "gender": "M",
        "age": 34,
    }


@pytest.fixture
def sample_employee_data() -> dict:
    """Sample valid employee document data."""
    return {
        "employee_id": "EMP001",
        "company_id": "COMP001",
        "name": "Jane Smith",
        "department": "Engineering",
        "manager_id": "MGR001",
    }


@pytest.fixture(autouse=True)
def _registry_permission_answers(monkeypatch):
    """The namespace-permission lookup answers as the Registry would.

    Registry calls in this suite go through an in-process transport, but the
    shared permission lookup (wip_auth.permissions) makes its own HTTP call,
    and the Registry it names does not exist here. The answer is stated
    instead: a key declaring grants (WIP_AUTH_API_KEYS_JSON above) gets the
    grants the Registry imports for it, every other non-admin caller gets
    no access. (An unreachable Registry would answer 503, not "no access".)
    """
    from wip_auth.testing import answer_permissions_from_declared_grants

    async def namespaces_with_data():
        from document_store.models.document import Document
        from document_store.models.file import File

        found: set[str] = set()
        for model in (Document, File):
            found.update(await model.get_motor_collection().distinct("namespace"))
        return found

    answer_permissions_from_declared_grants(
        monkeypatch, admin_namespaces=namespaces_with_data,
    )
