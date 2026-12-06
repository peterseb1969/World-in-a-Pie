"""document-store's MongoDB user holds exactly what backup and restore use.

Its own database read-write; in def-store's, template-store's and the
Registry's databases only the collections backup and restore touch, with
find, insert and update as each needs, never remove. That list lives twice:
FOREIGN_PRIVILEGES next to the engine's collection constants, and the
manifest's collection_privileges, which the deployer turns into the user's
role. A collection or action in one and not the other fails at runtime with
"not authorized" (or grants access nothing uses), so these tests keep them
equal, and keep every other-database collection the engine names covered.

The manifest is read with a regex, as the Registry's role test reads its own.
"""

import re
from pathlib import Path

from document_store.services import backup_engine as engine
from document_store.services.backup_engine import (
    _DB_DOCUMENT_STORE,
    CLAIMS_COLLECTION,
    COLLECTION_MAP,
    FOREIGN_PRIVILEGES,
)

MANIFEST = Path(__file__).resolve().parents[1] / "wip-component.yaml"
_PRIVILEGE = re.compile(
    r"\{db: (?P<db>[\w-]+), collection: (?P<collection>[\w-]+), actions: \[(?P<actions>[^\]]*)\]\}"
)
_DATABASES = re.compile(r"^    databases: \[(?P<dbs>[^\]]*)\]$", re.M)

# The engine reads each database name from the environment (the test suite
# runs every worker against its own); the manifest names the deployed ones.
_DEPLOYED = {
    engine._DB_REGISTRY: "wip_registry",
    engine._DB_DEF_STORE: "wip_def_store",
    engine._DB_TEMPLATE_STORE: "wip_template_store",
    engine._DB_DOCUMENT_STORE: "wip_document_store",
}


def _engine_privileges() -> dict[tuple[str, str], tuple[str, ...]]:
    return {(_DEPLOYED[db], coll): actions for (db, coll), actions in FOREIGN_PRIVILEGES.items()}


def _manifest_privileges() -> dict[tuple[str, str], tuple[str, ...]]:
    return {
        (m["db"], m["collection"]): tuple(a.strip() for a in m["actions"].split(","))
        for m in _PRIVILEGE.finditer(MANIFEST.read_text())
    }


def test_the_manifest_grants_exactly_the_engine_privileges() -> None:
    assert _manifest_privileges() == _engine_privileges()


def test_read_write_is_on_its_own_database_only() -> None:
    [databases] = [m["dbs"] for m in _DATABASES.finditer(MANIFEST.read_text())]
    assert [d.strip() for d in databases.split(",")] == [_DEPLOYED[_DB_DOCUMENT_STORE]]


def test_every_other_database_collection_the_engine_names_is_covered() -> None:
    named = {loc for loc in COLLECTION_MAP.values() if loc[0] != _DB_DOCUMENT_STORE}
    named.add(CLAIMS_COLLECTION)
    assert named <= set(FOREIGN_PRIVILEGES)


def test_nothing_may_remove_or_drop_in_another_database() -> None:
    for location, actions in FOREIGN_PRIVILEGES.items():
        assert set(actions) <= {"find", "insert", "update"}, location
