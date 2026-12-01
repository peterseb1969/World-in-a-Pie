"""schemas/document-store.json is the spec Document Store serves now.

The committed spec is the source the MCP tool schemas are generated
from, and the contract `@wip/client`'s hand-written types are meant to
mirror; it is refreshed by hand from a running container. Nothing
compared it with the code, so a route, a field or a description could
change here while every surface built from it went on describing the old
contract. The app builds its OpenAPI
document in process, so this needs no container and no database.
"""

import json
from pathlib import Path

from document_store.main import app
from wip_auth.testing import assert_openapi_spec_current

# components/document-store/tests -> the repository root, where schemas/ lives.
SPEC_PATH = Path(__file__).resolve().parents[3] / "schemas" / "document-store.json"


def test_committed_openapi_spec_is_current():
    assert_openapi_spec_current(app, SPEC_PATH)


def test_the_committed_spec_is_an_openapi_document():
    """A truncated or non-JSON file is drift too, and the message above
    would be a parse error rather than a named difference."""
    document = json.loads(SPEC_PATH.read_text())
    assert document.get("openapi"), f"{SPEC_PATH} declares no openapi version"
    assert document.get("paths"), f"{SPEC_PATH} declares no paths"
