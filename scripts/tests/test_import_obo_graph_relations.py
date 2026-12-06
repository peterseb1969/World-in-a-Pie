"""scripts/import_obo_graph.py imports its relations as the endpoint does.

- It adds the relation types its edges use that _ONTOLOGY_RELATIONSHIP_TYPES
  lacks before creating relations (the endpoint's _ensure_relation_types),
  with the endpoint's label rule, and reports the types it could not add.
- Its summary counts the relations the server accepted, and it exits 1 when
  one was refused or an edge was dropped for a missing term.
- --api-url addresses an install on any host, port and scheme.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

OBO = "http://purl.obolibrary.org/obo"
_SCRIPT = Path(__file__).resolve().parent.parent / "import_obo_graph.py"


@pytest.fixture(scope="module")
def script():
    """The script as a module, its HTTP libraries stood in when missing (as
    in test_import_obo_graph_prefix.py); these tests reach no install."""
    stand_ins = {}
    if importlib.util.find_spec("requests") is None:
        stand_ins["requests"] = SimpleNamespace()
    if importlib.util.find_spec("urllib3") is None:
        stand_ins["urllib3"] = SimpleNamespace(
            disable_warnings=lambda *a: None,
            exceptions=SimpleNamespace(InsecureRequestWarning=Warning),
        )
    sys.modules.update(stand_ins)
    spec = importlib.util.spec_from_file_location("import_obo_graph", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        for name in stand_ins:
            sys.modules.pop(name, None)
    return module


class _Response:
    def __init__(self, body: dict):
        self.body = body

    def json(self) -> dict:
        return self.body


class _Client:
    """def-store as the script reaches it: a relation-type terminology with
    the given types, and relation creation refusing a type it lacks."""

    namespace = "imp"

    def __init__(self, types: set[str], *, refuse_writes_to_wip: Exception | None = None):
        self.types = set(types)
        self.refuse = refuse_writes_to_wip
        self.added: list[dict] = []

    def get(self, path, *, params=None, **_):
        if path.startswith("/terminologies/by-value/"):
            return _Response({"terminology_id": "T-RELTYPES"})
        return _Response({"items": [{"value": t} for t in sorted(self.types)], "pages": 1})

    def post(self, path, *, json=None, params=None, **_):
        if path == "/terminologies/T-RELTYPES/terms":
            if self.refuse:
                raise self.refuse
            self.added += json
            self.types |= {i["value"] for i in json}
            return _Response({"results": [{"status": "created"} for _ in json]})
        return _Response({"results": [
            {"status": "created"} if r["relation_type"] in self.types
            else {"status": "error", "error_code": "unknown_relation_type", "error": "no such type"}
            for r in json
        ]})


def test_a_missing_relation_type_is_added_with_the_endpoints_label(script):
    client = _Client({"is_a", "part_of"})

    still_missing = script.ensure_relation_types(client, {"is_a", "BFO:0000066"})

    assert still_missing == set()
    assert [(i["value"], i["label"]) for i in client.added] == [("BFO:0000066", "Bfo 0000066")]


def test_a_key_that_cannot_write_wip_reports_the_missing_types(script, monkeypatch):
    class HTTPError(Exception):
        pass

    monkeypatch.setattr(script, "requests", SimpleNamespace(HTTPError=HTTPError))
    client = _Client({"is_a"}, refuse_writes_to_wip=HTTPError("403 Forbidden"))

    assert script.ensure_relation_types(client, {"is_a", "BFO:0000066"}) == {"BFO:0000066"}


def _two_node_file(tmp_path, predicates: list[str]):
    nodes = [{"id": f"{OBO}/GO_000000{i}", "type": "CLASS", "lbl": f"t{i}"} for i in (1, 2)]
    edges = [{"sub": f"{OBO}/GO_0000001", "pred": p, "obj": f"{OBO}/GO_0000002"} for p in predicates]
    path = tmp_path / "goslim_generic.json"
    path.write_text(json.dumps({"graphs": [{"id": f"{OBO}/go/subsets/goslim_generic.json",
                                            "nodes": nodes, "edges": edges}]}))
    return path


def _run(script, monkeypatch, path, client) -> int:
    monkeypatch.setattr(script, "WipClient", lambda *a, **k: client)
    monkeypatch.setattr(script, "create_or_get_terminology", lambda *a, **k: "T-GO")
    monkeypatch.setattr(script, "import_terms", lambda *a, **k: {"GO:0000001": "id1", "GO:0000002": "id2"})
    monkeypatch.setattr(sys, "argv", ["import_obo_graph.py", str(path)])
    with pytest.raises(SystemExit) as stopped:
        script.main()
        raise SystemExit(0)
    return stopped.value.code


def test_every_relation_lands_once_its_type_is_added(script, monkeypatch, tmp_path, capsys):
    path = _two_node_file(tmp_path, ["is_a", f"{OBO}/BFO_0000066"])

    code = _run(script, monkeypatch, path, _Client({"is_a"}))

    assert code == 0
    assert "Relations:     2 of 2 (0 refused" in capsys.readouterr().out


def test_a_refused_relation_is_not_counted_and_fails_the_run(script, monkeypatch, tmp_path, capsys):
    class HTTPError(Exception):
        pass

    monkeypatch.setattr(script, "requests", SimpleNamespace(HTTPError=HTTPError))
    path = _two_node_file(tmp_path, ["is_a", f"{OBO}/BFO_0000066"])

    code = _run(script, monkeypatch, path, _Client({"is_a"}, refuse_writes_to_wip=HTTPError("403")))

    out = capsys.readouterr().out
    assert code == 1
    assert "Relations:     1 of 2 (1 refused" in out
    assert "missing from _ONTOLOGY_RELATIONSHIP_TYPES: ['BFO:0000066']" in out


@pytest.mark.parametrize(("argv", "expected"), [
    (["--api-url", "https://localhost:8444/", "--via-proxy"], "https://localhost:8444/"),
    (["--host", "wip-pi.local", "--via-proxy"], "https://wip-pi.local:8443"),
    (["--host", "wip-pi.local"], "http://wip-pi.local:8002"),
])
def test_the_install_is_addressed_by_its_url(script, argv, expected):
    args = argparse.Namespace(api_url=None, host="localhost", via_proxy=False)
    for flag, value in zip(argv, [*argv[1:], None], strict=False):
        if flag == "--api-url":
            args.api_url = value
        elif flag == "--host":
            args.host = value
        elif flag == "--via-proxy":
            args.via_proxy = True
    assert script._base_url(args) == expected
    assert script.WipClient(expected, "k", "ns").def_store == expected.rstrip("/") + "/api/def-store"
