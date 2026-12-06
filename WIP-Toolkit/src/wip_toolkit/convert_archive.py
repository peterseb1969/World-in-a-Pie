"""Convert an archive written by WIP v2.1.0 or earlier into one today's
restore accepts.

Two inputs are accepted:

- a flat v2.0 archive (``manifest.json`` and ``<entity>.jsonl`` at the root,
  from before the multi-namespace layout), which is moved under
  ``namespaces/<ns>/``;
- a v3.0 archive as v2.1.0 writes it.

Both are then brought to what today's restore needs:

- each namespace config gets a new ``namespace_id`` (the restore refuses a
  config without one);
- a term row's ``aliases`` and ``translations`` become ``names``, by the rule
  def-store used to apply when it converted stored terms;
- a terminology row loses ``extensible``, a field today's terminologies do
  not have;
- every non-draft template version gets ``referent_identity_paths``, worked
  out from the archive's own templates. A version whose identity path runs
  into a parent or nested template the archive does not hold is left without
  it and listed in the report;
- a document's identity-values synonym, which v2.1.0 registered bare
  (``{<field>: <value>}``), is qualified by its template
  (``{"@template": <value>, <field>: <value>}``), as the restore requires.

The output keeps ``format_version`` "3.0": it still stores edge endpoints in
the 3.0 shape, which the restore upgrades.

Offline (file in, file out) and one-way. Refuses an archive that is already
current (format 3.1 or later, or a namespace config that has an id), an input
it cannot read as either shape, and two more:

- an archive with a template version whose identity path ends at a term or
  reference field inside a nested template: v2.1.0 resolved neither inside a
  nested template, so those documents' identity cannot be brought to today's
  rule;
- an archive with a document whose identity fields cannot be read from the
  archive (its template, or the ancestor its identity comes from, is not in
  it): whether its synonym is bare cannot be told, and a bare one left in
  place is either refused by the restore or written into the install.

CLI:  python -m wip_toolkit.convert_archive OLD.zip NEW.zip
"""

from __future__ import annotations

import json
import re
import secrets
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from wip_archive.archive import (
    BLOBS_DIR,
    ENTITY_FILES,
    MANIFEST_FILE,
    NAMESPACES_DIR,
    _entity_path,
)
from wip_archive.exceptions import ArchiveError
from wip_archive.identity import compute_composite_key_hash, is_referent_field
from wip_archive.models import Manifest
from wip_archive.paths import check_member_name, safe_segment

OUTPUT_FORMAT = "3.0"
_V3 = re.compile(r"3(\.\d+)?")
_MAX_INHERITANCE_DEPTH = 10


@dataclass
class ConversionReport:
    """What a conversion did, for the operator to read."""

    output: Path
    source_format: str
    namespace_ids: dict[str, str] = field(default_factory=dict)
    namespaces_without_config: list[str] = field(default_factory=list)
    terms_converted: int = 0
    templates_stamped: int = 0
    # "<ns>:<value> v<N>: <reason>" for each version left without
    # referent_identity_paths.
    templates_unclassified: list[str] = field(default_factory=list)
    synonyms_qualified: int = 0
    # "<ns>:<value> v<N>: <paths>" for each version whose identity runs into a
    # term or reference field inside a nested template; any one of them
    # refuses the conversion.
    templates_nested_referent_identity: list[str] = field(default_factory=list)
    # "<entry id> (template <id>)" for each document entry whose identity
    # fields the archive cannot tell; any one of them refuses the conversion.
    entries_identity_unknown: list[str] = field(default_factory=list)


def new_namespace_id() -> str:
    """A UUID7, laid out as the Registry mints namespace ids."""
    timestamp_ms = int(datetime.now(UTC).timestamp() * 1000)
    rand = secrets.token_bytes(10)
    b = bytearray(16)
    b[0:6] = timestamp_ms.to_bytes(6, byteorder="big")
    b[6] = 0x70 | (rand[0] & 0x0F)
    b[7] = rand[1]
    b[8] = 0x80 | (rand[2] & 0x3F)
    b[9:16] = rand[3:10]
    h = b.hex()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def convert_term_names(row: dict[str, Any]) -> bool:
    """Give a term row ``names`` built from its ``aliases`` / ``translations``.

    Plain aliases become untyped names, translations become names carrying
    their language and description. Exact duplicates and names equal to the
    term's own value are dropped, first occurrence wins; case variants are
    kept. Both old fields are removed. A row that already has ``names`` is
    left alone. Returns whether the row was converted.
    """
    if "names" in row:
        return False
    seen: set[tuple[str, str | None]] = {(row.get("value", ""), None)}
    names: list[dict[str, Any]] = []
    for alias in row.pop("aliases", None) or []:
        _add_name(names, seen, alias, None, None)
    for tr in row.pop("translations", None) or []:
        _add_name(names, seen, tr.get("label"), tr.get("language"), tr.get("description"))
    row["names"] = names
    return True


def _add_name(
    names: list[dict[str, Any]], seen: set[tuple[str, str | None]],
    value: str | None, language: str | None, description: str | None,
) -> None:
    """Append a name unless it is empty or (value, language) was seen."""
    if not value or (value, language) in seen:
        return
    seen.add((value, language))
    names.append({
        "value": value, "type": None, "language": language,
        "description": description, "source": None, "preferred": False,
    })


class _Unclassifiable(Exception):
    """An identity path whose answer depends on a template the archive does
    not hold, or on an unpinned one."""


Templates = dict[tuple[str, int], dict[str, Any]]


def _chain(row: dict[str, Any], templates: Templates) -> list[dict[str, Any]]:
    """The version and its pinned parents, child first."""
    chain = [row]
    seen = {row.get("template_id")}
    current = row
    while current.get("extends"):
        if len(chain) > _MAX_INHERITANCE_DEPTH:
            raise _Unclassifiable("its inheritance chain is deeper than 10")
        version = current.get("extends_version")
        if version is None:
            raise _Unclassifiable(f"parent {current['extends']} is not pinned to a version")
        parent = templates.get((current["extends"], version))
        if parent is None:
            raise _Unclassifiable(
                f"parent {current['extends']} v{version} is not in the archive")
        if parent.get("template_id") in seen:
            raise _Unclassifiable("its inheritance chain is circular")
        seen.add(parent.get("template_id"))
        chain.append(parent)
        current = parent
    return chain


def _resolved(row: dict[str, Any], templates: Templates) -> tuple[list[str], list[dict[str, Any]]]:
    """The version's identity_fields and fields with its pinned parents
    applied: a child's field replaces a parent's of the same name, and the
    nearest template with identity_fields decides them."""
    chain = _chain(row, templates)
    identity = next((list(t["identity_fields"]) for t in chain if t.get("identity_fields")), [])
    by_name: dict[str, dict[str, Any]] = {}
    for t in reversed(chain):  # root first: children override
        for f in t.get("fields") or []:
            by_name[f.get("name")] = f
    return identity, list(by_name.values())


def _leaf_field(
    fields: list[dict[str, Any]], segments: list[str], templates: Templates,
) -> dict[str, Any] | None:
    """The field an identity path ends at, following nested templates at
    their pinned versions; None when the path names no field."""
    by_name = {f.get("name"): f for f in fields}
    f = by_name.get(segments[0])
    if f is None:
        return None
    if len(segments) == 1:
        return f
    if f.get("type") != "object" or not f.get("template_ref"):
        return None
    version = f.get("template_ref_version")
    if version is None:
        raise _Unclassifiable(f"nested template {f['template_ref']} is not pinned to a version")
    nested = templates.get((f["template_ref"], version))
    if nested is None:
        raise _Unclassifiable(f"nested template {f['template_ref']} v{version} is not in the archive")
    _, nested_fields = _resolved(nested, templates)
    return _leaf_field(nested_fields, segments[1:], templates)


def referent_identity_paths(row: dict[str, Any], templates: Templates) -> list[str]:
    """The version's identity paths whose value is a term or a reference, as
    the template store works them out when it writes a version. Raises
    _Unclassifiable when the answer needs a template the archive lacks."""
    identity, fields = _resolved(row, templates)
    return [p for p in identity
            if (leaf := _leaf_field(fields, p.split("."), templates)) is not None
            and is_referent_field(leaf)]


def nested_referent_identity_paths(row: dict[str, Any], templates: Templates) -> list[str]:
    """The version's identity paths that end at a term or reference field
    inside a nested template. v2.1.0 resolved term and reference fields only
    at the top level, so a document's stored identity cannot be brought to
    today's rule for these."""
    return [p for p in referent_identity_paths(row, templates) if "." in p]


QUALIFIER_KEY = "@template"


def _effective_identity(template_id: str, by_id: dict[str, dict[str, Any]]) -> list[str] | None:
    """A template's identity_fields, else its nearest ancestor's along
    ``extends``; [] when the chain has none; None when the chain reaches a
    template the archive does not carry before it finds one."""
    seen: set[str] = set()
    current: str | None = template_id
    while current and current not in seen:
        row = by_id.get(current)
        if row is None:
            return None
        seen.add(current)
        if row.get("identity_fields"):
            return list(row["identity_fields"])
        current = row.get("extends")
    return []


def qualify_identity_synonyms(
    entry: dict[str, Any], by_id: dict[str, dict[str, Any]],
) -> str:
    """Re-key a document Registry entry's bare identity synonym to the
    template-qualified form, in place.

    A synonym is bare when its keys are exactly its template's identity
    fields; it becomes ``{"@template": <template value>, **keys}`` with the
    hash recomputed. Returns "qualified", "unchanged", or "unknown_identity"
    when the archive does not carry the entry's template or the ancestor its
    identity comes from, so its identity fields cannot be told.
    """
    template_id = (entry.get("primary_composite_key") or {}).get("template_id")
    if not isinstance(template_id, str):
        return "unchanged"  # an append-only document: no identity, no such synonym
    identity = _effective_identity(template_id, by_id)  # None also when the template is missing
    if identity is None:
        return "unknown_identity"
    keys = set(identity)
    bare = [s for s in entry.get("synonyms") or [] if keys and _is_bare(s, keys)]
    for syn in bare:
        syn["composite_key"] = {QUALIFIER_KEY: by_id[template_id].get("value"), **syn["composite_key"]}
        syn["composite_key_hash"] = compute_composite_key_hash(syn["composite_key"])
    return "qualified" if bare else "unchanged"


def _is_bare(synonym: Any, keys: set[str]) -> bool:
    key = synonym.get("composite_key") if isinstance(synonym, dict) else None
    return isinstance(key, dict) and QUALIFIER_KEY not in key and set(key) == keys


def _read_manifest(zin: zipfile.ZipFile, src: Path) -> dict[str, Any]:
    try:
        raw = json.loads(zin.read(MANIFEST_FILE))
    except KeyError:
        raise ValueError(f"{src} has no {MANIFEST_FILE}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{src}: {MANIFEST_FILE} is not JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise ValueError(f"{src}: {MANIFEST_FILE} is not a JSON object")
    return raw


def _ns_configs(raw: dict[str, Any]) -> list[dict[str, Any]]:
    configs = [e.get("namespace_config") for e in raw.get("namespaces") or [] if isinstance(e, dict)]
    configs.append(raw.get("namespace_config"))
    return [c for c in configs if isinstance(c, dict)]


def _layout(raw: dict[str, Any], names: set[str], src: Path) -> str:
    """'flat' for a v2.0 archive, 'v3' for a v3.0 one; refuses anything else."""
    fmt = raw.get("format_version")
    if any(c.get("namespace_id") for c in _ns_configs(raw)):
        raise ValueError(f"{src} already carries namespace ids; nothing to convert")
    if isinstance(fmt, str) and _V3.fullmatch(fmt):
        if fmt not in ("3", "3.0"):
            raise ValueError(f"{src} is format {fmt}, already current; nothing to convert")
        return "v3"
    if any(n.startswith(f"{NAMESPACES_DIR}/") for n in names):
        raise ValueError(
            f"{src} has the namespaces/ layout but states format_version {fmt!r}; "
            "cannot tell which format it is")
    if fmt not in (None, "2.0"):
        raise ValueError(f"{src} states format_version {fmt!r}, which this converter does not read")
    return "flat"


def _flat_to_v3_manifest(raw: dict[str, Any], src: Path) -> dict[str, Any]:
    ns = raw.get("namespace")
    if not ns:
        raise ValueError(f"{src} has no namespace in its manifest to convert")
    safe_segment(ns, "namespace prefix")
    out = dict(raw)
    out["namespaces"] = [{
        "prefix": ns,
        "namespace_config": raw.get("namespace_config"),
        "counts": raw.get("counts") or {},
    }]
    return out


def _assign_namespace_ids(manifest: dict[str, Any], report: ConversionReport) -> None:
    for entry in manifest.get("namespaces") or []:
        config = entry.get("namespace_config")
        if isinstance(config, dict):
            config["namespace_id"] = new_namespace_id()
            report.namespace_ids[entry["prefix"]] = config["namespace_id"]
        else:
            report.namespaces_without_config.append(entry["prefix"])
    top = manifest.get("namespace_config")
    if isinstance(top, dict):
        prefix = top.get("prefix") or manifest.get("namespace")
        top["namespace_id"] = report.namespace_ids.get(prefix) or new_namespace_id()


def _jsonl(data: bytes, member: str) -> list[dict[str, Any]]:
    rows = []
    for n, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{member} line {n} is not JSON: {exc}") from None
    return rows


def _dump(rows: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows).encode()


Members = dict[str, tuple[str, str]]


def _entity_members(manifest: dict[str, Any], names: set[str], layout: str) -> Members:
    """Each entity file the output holds, mapped to (its source member, its
    entity type)."""
    members: Members = {}
    for entry in manifest.get("namespaces") or []:
        ns = safe_segment(entry["prefix"], "namespace prefix")
        for entity_type, filename in ENTITY_FILES.items():
            source = filename if layout == "flat" else _entity_path(ns, entity_type)
            if source in names:
                members[_entity_path(ns, entity_type)] = (source, entity_type)
    return members


def _template_index(members: Members, rows: dict[str, list[dict[str, Any]]]) -> Templates:
    templates: Templates = {}
    for out, (_, entity_type) in members.items():
        if entity_type != "templates":
            continue
        for t in rows[out]:
            if t.get("template_id") is not None and t.get("version") is not None:
                templates[(t["template_id"], t["version"])] = t
    return templates


def _stamp_template(row: dict[str, Any], templates: Templates, report: ConversionReport) -> None:
    if "referent_identity_paths" in row or row.get("status") == "draft":
        return
    try:
        nested = nested_referent_identity_paths(row, templates)
        if nested:
            report.templates_nested_referent_identity.append(
                f"{row.get('namespace')}:{row.get('value')} v{row.get('version')}: "
                f"{', '.join(nested)}")
            return
        row["referent_identity_paths"] = referent_identity_paths(row, templates)
        report.templates_stamped += 1
    except _Unclassifiable as exc:
        report.templates_unclassified.append(
            f"{row.get('namespace')}:{row.get('value')} v{row.get('version')}: {exc}")


def _qualify_entry(row: dict[str, Any], by_id: dict[str, dict[str, Any]], report: ConversionReport) -> None:
    if row.get("entity_type") != "documents":
        return
    outcome = qualify_identity_synonyms(row, by_id)
    if outcome == "qualified":
        report.synonyms_qualified += 1
    elif outcome == "unknown_identity":
        template_id = (row.get("primary_composite_key") or {}).get("template_id")
        report.entries_identity_unknown.append(f"{row.get('entry_id')} (template {template_id})")


def _convert_rows(members: Members, rows: dict[str, list[dict[str, Any]]], report: ConversionReport) -> None:
    templates = _template_index(members, rows)
    # identity_fields, extends and value are the same on every version.
    by_id = {tid: row for (tid, _), row in sorted(templates.items(), key=lambda kv: kv[0][1])}
    for out, (_, entity_type) in members.items():
        for row in rows[out]:
            if entity_type == "terms" and convert_term_names(row):
                report.terms_converted += 1
            elif entity_type == "terminologies":
                # A field v2.1.0 stored and the platform no longer has.
                row.pop("extensible", None)
            elif entity_type == "templates":
                _stamp_template(row, templates, report)
            elif entity_type == "registry_entries":
                _qualify_entry(row, by_id, report)


def _refuse_unconvertible(report: ConversionReport, src: Path) -> None:
    problems = []
    if report.templates_nested_referent_identity:
        problems.append(
            "these template versions base their identity on a term or reference "
            "field inside a nested template, which v2.1.0 never resolved, so "
            "their documents' identity cannot be carried forward: "
            + "; ".join(report.templates_nested_referent_identity))
    if report.entries_identity_unknown:
        problems.append(
            "the identity fields of these documents come from a template the "
            "archive does not carry, so their identity synonyms cannot be "
            "converted; back up the namespaces those templates live in together, "
            "in one archive: " + "; ".join(report.entries_identity_unknown))
    if problems:
        raise ValueError(f"{src} cannot be converted: " + " Also, ".join(problems))


def _validated(manifest: dict[str, Any], src: Path) -> Manifest:
    try:
        parsed = Manifest(**manifest)
    except Exception as exc:  # pydantic ValidationError: say what is wrong
        raise ValueError(f"{src}: the converted manifest is still not valid: {exc}") from None
    if not parsed.is_v3():
        raise ValueError(f"{src}: the converted manifest does not state format 3")
    return parsed


def _carried(name: str, layout: str, entity_sources: set[str]) -> bool:
    """Whether a source member is copied as it is: everything but the
    manifest, the entity files (rewritten) and directory entries; from a flat
    archive, only root files and blobs."""
    if name == MANIFEST_FILE or name in entity_sources or name.endswith("/"):
        return False
    return layout != "flat" or name.startswith(BLOBS_DIR) or "/" not in name


def convert_archive(src_path: str | Path, dst_path: str | Path) -> ConversionReport:
    """Write a copy of ``src_path`` that today's restore accepts to
    ``dst_path``. Raises ValueError on an archive that is already current or
    that it cannot read."""
    src = Path(src_path)
    dst = Path(dst_path)
    with zipfile.ZipFile(src, "r") as zin:
        names = set(zin.namelist())
        for name in names:
            check_member_name(name)
        raw = _read_manifest(zin, src)
        layout = _layout(raw, names, src)
        report = ConversionReport(output=dst, source_format="2.0" if layout == "flat" else "3.0")
        manifest = _flat_to_v3_manifest(raw, src) if layout == "flat" else dict(raw)
        manifest["format_version"] = OUTPUT_FORMAT
        _assign_namespace_ids(manifest, report)

        members = _entity_members(manifest, names, layout)
        rows = {out: _jsonl(zin.read(source), source) for out, (source, _) in members.items()}
        _convert_rows(members, rows, report)
        _refuse_unconvertible(report, src)
        parsed = _validated(manifest, src)

        dst.parent.mkdir(parents=True, exist_ok=True)
        entity_sources = {source for source, _ in members.values()}
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            zout.writestr(MANIFEST_FILE, parsed.model_dump_json(indent=2))
            for out, data in rows.items():
                if data:
                    zout.writestr(out, _dump(data))
            for name in sorted(names):
                if _carried(name, layout, entity_sources):
                    zout.writestr(name, zin.read(name))
    return report


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: python -m wip_toolkit.convert_archive OLD.zip NEW.zip", file=sys.stderr)
        return 2
    try:
        report = convert_archive(args[0], args[1])
    except (ValueError, FileNotFoundError, zipfile.BadZipFile, ArchiveError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"converted {args[0]} (format {report.source_format}) → {report.output}")
    for prefix, ns_id in report.namespace_ids.items():
        print(f"  namespace {prefix}: new namespace_id {ns_id}")
    for prefix in report.namespaces_without_config:
        print(f"  namespace {prefix}: no namespace config in the archive; restored without one")
    print(f"  terms given names: {report.terms_converted}")
    print(f"  template versions given referent_identity_paths: {report.templates_stamped}")
    print(f"  document identity synonyms qualified with @template: {report.synonyms_qualified}")
    if report.templates_unclassified:
        print("  template versions left without referent_identity_paths "
              "(their documents cannot be written until a new version is saved "
              "and the documents migrated to it):")
        for line in report.templates_unclassified:
            print(f"    {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
