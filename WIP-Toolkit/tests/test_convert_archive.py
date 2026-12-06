"""Archive conversion for archives written by v2.1.0 and earlier.

Lives with the toolkit — convert_archive is an operator utility; the
archive format itself (reader/writer/manifest) is wip-archive's and is
tested there. ``fixtures/v2.1.0-two-namespaces.zip`` is a backup a v2.1.0
stack (release images 20260727a) wrote of two namespaces seeded for this
converter: terms with aliases and translations, an inheriting template, a
dotted identity path into a nested template in each namespace, an edge type,
a versioned:false template and soft-deleted documents.
"""

import json
import zipfile
from pathlib import Path

import pytest
from wip_archive.archive import ArchiveReader
from wip_archive.identity import compute_composite_key_hash
from wip_archive.models import Manifest
from wip_toolkit.convert_archive import (
    convert_archive,
    convert_term_names,
    main,
    referent_identity_paths,
)

FIXTURE = Path(__file__).parent / "fixtures" / "v2.1.0-two-namespaces.zip"
NESTED_TERM_IDENTITY = {"PLACE", "SITE"}


def _without_templates(src, dst, values, namespaces=None):
    """A copy of ``src`` without the templates named ``values``, their
    documents and those documents' Registry entries; with ``namespaces``, only
    those namespaces."""
    with zipfile.ZipFile(src) as zin:
        manifest = json.loads(zin.read("manifest.json"))
        members = {n: [json.loads(x) for x in zin.read(n).decode().splitlines() if x.strip()]
                   for n in zin.namelist() if n != "manifest.json"}
    if namespaces is not None:
        manifest["namespaces"] = [e for e in manifest["namespaces"] if e["prefix"] in namespaces]
        members = {n: r for n, r in members.items() if n.split("/")[1] in namespaces}
    dropped = {r["document_id"] for n, rows in members.items() if n.endswith("documents.jsonl")
               for r in rows if r["template_value"] in values}
    keep = {
        "templates.jsonl": lambda r: r["value"] not in values,
        "documents.jsonl": lambda r: r["document_id"] not in dropped,
        "registry_entries.jsonl": lambda r: r["entry_id"] not in dropped,
    }
    with zipfile.ZipFile(dst, "w") as zout:
        zout.writestr("manifest.json", json.dumps(manifest))
        for name, rows in members.items():
            test = keep.get(name.rsplit("/", 1)[-1], lambda r: True)
            zout.writestr(name, _jsonl(*(r for r in rows if test(r))))
    return dst


@pytest.fixture
def archive(tmp_path):
    """The v2.1.0 fixture without its two nested-term-identity templates,
    which the converter refuses."""
    return _without_templates(FIXTURE, tmp_path / "v210.zip", NESTED_TERM_IDENTITY)


def _rows(path, namespace, entity_type):
    with ArchiveReader(path) as reader:
        return list(reader.read_entities(entity_type, namespace=namespace))


def _write(path, manifest, members):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        for name, data in members.items():
            zf.writestr(name, data)


def _jsonl(*rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


class TestRealV210Archive:

    def test_converted_manifest_is_accepted(self, tmp_path, archive):
        out = tmp_path / "out.zip"
        report = convert_archive(archive, out)

        with ArchiveReader(out) as reader:
            manifest = reader.read_manifest()
        assert manifest.format_version == "3.0"
        assert {e.prefix for e in manifest.namespaces} == {"oldapp", "oldref"}
        ids = {e.prefix: e.namespace_config.namespace_id for e in manifest.namespaces}
        assert ids == report.namespace_ids
        assert len(set(ids.values())) == 2

    def test_terms_get_names(self, tmp_path, archive):
        out = tmp_path / "out.zip"
        report = convert_archive(archive, out)

        terms = {t["value"]: t for t in _rows(out, "oldref", "terms")}
        assert report.terms_converted == 6
        de = terms["DE"]
        assert "aliases" not in de and "translations" not in de
        # The own value and the repeated alias are dropped; the translation
        # that repeats an alias's spelling keeps its language.
        assert [(n["value"], n["language"]) for n in de["names"]] == [
            ("GER", None), ("Deutschland", None), ("Deutschland", "de"), ("Allemagne", "fr"),
        ]
        assert terms["CH"]["names"] == []

    def test_terminologies_lose_the_retired_extensible_field(self, tmp_path, archive):
        assert all("extensible" in t for ns in ("oldapp", "oldref")
                   for t in _rows(archive, ns, "terminologies"))
        out = tmp_path / "out.zip"
        convert_archive(archive, out)

        converted = [t for ns in ("oldapp", "oldref") for t in _rows(out, ns, "terminologies")]
        assert len(converted) == 2
        assert not any("extensible" in t for t in converted)

    def test_templates_get_referent_identity_paths(self, tmp_path, archive):
        out = tmp_path / "out.zip"
        report = convert_archive(archive, out)

        paths = {t["value"]: t["referent_identity_paths"] for t in _rows(out, "oldapp", "templates")}
        assert paths["PAINT"] == ["color"]
        assert paths["NOTE"] == ["about"]
        assert paths["KNOWS"] == ["source_ref", "target_ref"]
        assert paths["PERSON"] == [] and paths["EMPLOYEE"] == []
        assert report.templates_unclassified == []

    def test_identity_synonyms_are_qualified(self, tmp_path, archive):
        out = tmp_path / "out.zip"
        report = convert_archive(archive, out)

        entries = [e for e in _rows(out, "oldapp", "registry_entries") if e["entity_type"] == "documents"]
        keys = [s["composite_key"] for e in entries for s in e["synonyms"]]
        assert {"@template": "PERSON", "email": "a@x"} in keys
        assert {"email": "a@x"} not in keys
        assert {"crm_id": "CRM-1"} in keys  # a caller's own synonym is left alone
        for e in entries:
            for s in e["synonyms"]:
                assert s["composite_key_hash"] == compute_composite_key_hash(s["composite_key"])
        assert report.synonyms_qualified == 7
        assert report.entries_identity_unknown == []

    def test_other_members_are_copied(self, tmp_path, archive):
        out = tmp_path / "out.zip"
        convert_archive(archive, out)
        with zipfile.ZipFile(archive) as a, zipfile.ZipFile(out) as b:
            assert set(a.namelist()) == set(b.namelist())
            docs = "namespaces/oldapp/documents.jsonl"
            assert [json.loads(x) for x in a.read(docs).decode().splitlines()] == [
                json.loads(x) for x in b.read(docs).decode().splitlines()
            ]

    def test_nested_template_outside_the_archive_is_listed(self, tmp_path):
        """One namespace without the other: SITE's nested template is missing,
        so the converter cannot tell what its identity path ends at. SITE is
        left without the field and named, and the rest converts."""
        src = _without_templates(FIXTURE, tmp_path / "oldapp-only.zip", {"PLACE"}, {"oldapp"})
        out = tmp_path / "out.zip"

        report = convert_archive(src, out)

        assert len(report.templates_unclassified) == 1
        assert report.templates_unclassified[0].startswith("oldapp:SITE v1: nested template ")
        site = next(t for t in _rows(out, "oldapp", "templates") if t["value"] == "SITE")
        assert "referent_identity_paths" not in site

    def test_nested_term_identity_is_refused(self, tmp_path):
        """PLACE and SITE base their identity on a term field inside a nested
        template; v2.1.0 never resolved those, so the archive is refused."""
        out = tmp_path / "out.zip"
        with pytest.raises(ValueError, match="cannot be converted") as exc:
            convert_archive(FIXTURE, out)
        assert "oldapp:PLACE v1: where.color" in str(exc.value)
        assert "oldapp:SITE v1: loc.country" in str(exc.value)
        assert not out.exists()

    def test_converted_archive_is_refused_as_current(self, tmp_path, archive):
        once = tmp_path / "once.zip"
        convert_archive(archive, once)
        with pytest.raises(ValueError, match="already carries namespace ids"):
            convert_archive(once, tmp_path / "twice.zip")


class TestTermNames:

    def test_rule(self):
        row = {"value": "red", "aliases": ["Red", "red", "rot", "rot", ""],
               "translations": [{"language": "de", "label": "rot"},
                                {"language": "de", "label": "rot"},
                                {"language": "fr", "label": "rouge", "description": "couleur"}]}
        assert convert_term_names(row)
        assert [(n["value"], n["language"], n["description"]) for n in row["names"]] == [
            ("Red", None, None), ("rot", None, None), ("rot", "de", None), ("rouge", "fr", "couleur"),
        ]
        assert "aliases" not in row and "translations" not in row

    def test_row_with_names_is_left_alone(self):
        row = {"value": "x", "names": [{"value": "y"}], "aliases": ["z"]}
        assert not convert_term_names(row)
        assert row == {"value": "x", "names": [{"value": "y"}], "aliases": ["z"]}


class TestReferentPaths:

    def _t(self, tid, version, fields, identity=(), extends=None, extends_version=None):
        return {"template_id": tid, "version": version, "fields": fields,
                "identity_fields": list(identity), "extends": extends,
                "extends_version": extends_version}

    def test_identity_inherited_from_pinned_parent(self):
        parent = self._t("P", 2, [{"name": "c", "type": "term", "terminology_ref": "T"}], ["c"])
        child = self._t("C", 1, [{"name": "x", "type": "string"}], extends="P", extends_version=2)
        assert referent_identity_paths(child, {("P", 2): parent}) == ["c"]

    def test_unreadable_answers_raise(self):
        child = self._t("C", 1, [], extends="P", extends_version=None)
        with pytest.raises(Exception, match="not pinned"):
            referent_identity_paths(child, {})
        nested = self._t("N", 1, [{"name": "o", "type": "object", "template_ref": "X"}], ["o.v"])
        with pytest.raises(Exception, match="not pinned"):
            referent_identity_paths(nested, {})

    def test_draft_versions_are_not_stamped(self, tmp_path):
        src = tmp_path / "in.zip"
        draft = self._t("D", 1, [{"name": "a", "type": "string"}], ["a"]) | {
            "status": "draft", "namespace": "n", "value": "D"}
        _write(src, {"format_version": "3.0", "namespaces": [{"prefix": "n"}]},
               {"namespaces/n/templates.jsonl": _jsonl(draft)})
        out = tmp_path / "out.zip"
        report = convert_archive(src, out)
        assert "referent_identity_paths" not in _rows(out, "n", "templates")[0]
        assert report.namespaces_without_config == ["n"]


SMALL_MANIFEST = {"format_version": "3.0", "namespaces": [
    {"prefix": "n", "namespace_config": {"prefix": "n"}}]}


class TestRefusals:
    """Synthetic v2.1.0-shaped archives for the two refusals the fixture does
    not reach."""

    def _template(self, tid, value, fields, identity=(), extends=None, extends_version=None):
        return {"namespace": "n", "template_id": tid, "value": value, "version": 1,
                "status": "active", "fields": fields, "identity_fields": list(identity),
                "extends": extends, "extends_version": extends_version}

    @pytest.mark.parametrize("leaf", [
        {"name": "r", "type": "reference", "reference_type": "term", "target_terminologies": ["T"]},
        {"name": "r", "type": "reference", "reference_type": "document", "target_templates": ["X"]},
    ])
    def test_nested_reference_identity_is_refused(self, tmp_path, leaf):
        """v2.1.0 resolved reference fields only at the top level, like term
        fields, so a nested reference identity is refused too."""
        nested = self._template("N", "NESTED", [leaf])
        outer = self._template("O", "OUTER", [
            {"name": "o", "type": "object", "template_ref": "N", "template_ref_version": 1},
        ], identity=["o.r"])
        src = tmp_path / "in.zip"
        _write(src, SMALL_MANIFEST, {"namespaces/n/templates.jsonl": _jsonl(nested, outer)})

        with pytest.raises(ValueError, match="term or reference field inside a nested template") as exc:
            convert_archive(src, tmp_path / "out.zip")
        assert "n:OUTER v1: o.r" in str(exc.value)

    def test_identity_from_a_template_outside_the_archive_is_refused(self, tmp_path):
        """C takes its identity from P, which the archive does not carry, and
        one entry's own template is missing: neither synonym can be judged."""
        child = self._template("C", "CHILD", [{"name": "k", "type": "string"}],
                               extends="P", extends_version=1)
        entries = [
            {"entry_id": "D1", "entity_type": "documents", "namespace": "n",
             "primary_composite_key": {"ns": "n", "template_id": "C", "identity_hash": "h"},
             "synonyms": [{"composite_key": {"k": "v"}, "composite_key_hash": "x"}]},
            {"entry_id": "D2", "entity_type": "documents", "namespace": "n",
             "primary_composite_key": {"ns": "n", "template_id": "GONE", "identity_hash": "h"},
             "synonyms": [{"composite_key": {"k": "w"}, "composite_key_hash": "y"}]},
        ]
        src = tmp_path / "in.zip"
        _write(src, SMALL_MANIFEST, {
            "namespaces/n/templates.jsonl": _jsonl(child),
            "namespaces/n/registry_entries.jsonl": _jsonl(*entries),
        })

        with pytest.raises(ValueError, match="back up the namespaces those templates live in") as exc:
            convert_archive(src, tmp_path / "out.zip")
        assert "D1 (template C)" in str(exc.value)
        assert "D2 (template GONE)" in str(exc.value)

    def test_inherited_identity_in_the_archive_is_qualified(self, tmp_path):
        parent = self._template("P", "PARENT", [{"name": "k", "type": "string"}], identity=["k"])
        child = self._template("C", "CHILD", [], extends="P", extends_version=1)
        entry = {"entry_id": "D1", "entity_type": "documents", "namespace": "n",
                 "primary_composite_key": {"ns": "n", "template_id": "C", "identity_hash": "h"},
                 "synonyms": [{"composite_key": {"k": "v"}, "composite_key_hash": "x"}]}
        src = tmp_path / "in.zip"
        _write(src, SMALL_MANIFEST, {
            "namespaces/n/templates.jsonl": _jsonl(parent, child),
            "namespaces/n/registry_entries.jsonl": _jsonl(entry),
        })
        out = tmp_path / "out.zip"

        convert_archive(src, out)

        [row] = _rows(out, "n", "registry_entries")
        assert row["synonyms"][0]["composite_key"] == {"@template": "CHILD", "k": "v"}


class TestInputs:

    def test_flat_v2_with_namespace_config(self, tmp_path):
        """A real v2.0 manifest carries a namespace_config without an id; the
        converter reads it as JSON, not through today's model."""
        old = tmp_path / "old.zip"
        _write(old, {
            "format_version": "2.0", "namespace": "legacy",
            "namespace_config": {"prefix": "legacy", "isolation_mode": "open"},
            "counts": {"terms": 2, "documents": 1},
        }, {
            "terms.jsonl": _jsonl({"term_id": "T1", "value": "a", "aliases": ["A"]},
                                  {"term_id": "T2", "value": "b"}),
            "documents.jsonl": _jsonl({"document_id": "D1"}),
            "blobs/FILE-1": b"blobdata",
        })
        new = tmp_path / "new.zip"

        report = convert_archive(old, new)

        assert report.source_format == "2.0"
        with ArchiveReader(new) as reader:
            m = reader.read_manifest()
            assert m.format_version == "3.0"
            assert reader.list_namespaces() == ["legacy"]
            assert m.namespaces[0].namespace_config.namespace_id == report.namespace_ids["legacy"]
            assert m.namespace_config.namespace_id == report.namespace_ids["legacy"]
            terms = {t["term_id"]: t for t in reader.read_entities("terms", namespace="legacy")}
            assert terms["T1"]["names"][0]["value"] == "A"
            docs = list(reader.read_entities("documents", namespace="legacy"))
            assert docs[0]["document_id"] == "D1"
            assert reader.read_blob("FILE-1") == b"blobdata"  # blobs stay flat

    @pytest.mark.parametrize("fmt", ["3.1", "3.2"])
    def test_refuses_current_format(self, tmp_path, fmt):
        src = tmp_path / "in.zip"
        _write(src, {"format_version": fmt, "namespaces": [{"prefix": "x"}]}, {})
        with pytest.raises(ValueError, match="already current"):
            convert_archive(src, tmp_path / "out.zip")

    def test_refuses_unknown_format(self, tmp_path):
        src = tmp_path / "in.zip"
        _write(src, {"format_version": "1.0", "namespace": "x"}, {})
        with pytest.raises(ValueError, match="does not read"):
            convert_archive(src, tmp_path / "out.zip")

    def test_refuses_namespaces_tree_without_v3_format(self, tmp_path):
        src = tmp_path / "in.zip"
        _write(src, {"namespace": "x"}, {"namespaces/x/terms.jsonl": ""})
        with pytest.raises(ValueError, match="cannot tell"):
            convert_archive(src, tmp_path / "out.zip")

    def test_cli_reports_and_refuses(self, tmp_path, capsys):
        src = _without_templates(FIXTURE, tmp_path / "in.zip", NESTED_TERM_IDENTITY)
        out = tmp_path / "out.zip"
        assert main([str(FIXTURE), str(out)]) == 1
        assert main([str(src), str(out)]) == 0
        assert Manifest(**json.loads(zipfile.ZipFile(out).read("manifest.json"))).is_v3()
        assert main([str(out), str(tmp_path / "again.zip")]) == 1
        assert main([str(FIXTURE)]) == 2
