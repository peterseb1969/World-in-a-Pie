"""Import the install's key file and reservations file into Registry records.

One key model: the deployer keeps rendering its key file (plaintext keys,
their namespaces and grants) and its reservations file, and the Registry
imports both into its own records, marked `managed_by: "wip-deploy"`:

- a key into `api_keys`, hashed with bcrypt (the plaintext is never stored);
- a key's declared grants into `namespace_grants` (its namespaces give read,
  its grants their level, the same rule wip-auth applies to a config key);
- a reservation into `namespace_reservations`.

A pass runs at startup before the Registry serves, every
RECONCILE_INTERVAL_SECONDS, and when a reservation lookup finds either file
changed. It is idempotent: it creates what the files declare and is missing,
corrects what differs, and removes managed records the files no longer
declare. It never deletes a key it did not import: a Console or restored
one is only ever taken over. Grants and reservations are the exceptions, on
two paths: when the file declares a key's grants, the key's API-made grants
on namespaces the file does not declare are removed; and a managed key the
file drops goes as a revoke takes it, with all its grants (API-made
included) and its API reservations of namespaces never created.

Rules:

- **Never remove on a bad read.** A key file that is missing, unreadable,
  does not parse, or lacks the canary key (every rendered file has it, so a
  file without it is a broken render, not an install with no keys) imports
  nothing and removes nothing. The same holds for a missing or unparseable
  reservations file (an empty one is the deployer's render of "none"). The previous import stands until the file
  is fixed.
- **A collision: the managed record wins, loudly.** A Console or restored
  record with a name, grant or reserved prefix the file declares is taken
  over (the database keeps one record per name, grant and prefix), logged
  CRITICAL with what it replaced. A Console key with the same plaintext as a
  file key is shadowed by the shadow check (key_shadowing), which compares
  stored hashes with this module's file plaintexts.
- **Imported keys stay dormant while the Registry loads the same file as
  config keys.** A managed key whose name is a loaded config key is left out
  of key sync and of the Registry's own provider: every service still
  resolves that plaintext as the config key. Once the Registry no longer
  loads the file as config keys, the records are the keys.
- **Change detection without a persisted fast hash.** Each verified pair
  (the file plaintext's SHA-256 prehash, the stored bcrypt hash) is kept in
  memory only, so an unchanged key costs no bcrypt. After a restart each
  managed key costs one bcrypt check. Nothing fast to attack is stored in
  MongoDB or carried by a backup.
"""

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError
from pymongo.errors import DuplicateKeyError

from wip_auth import PRIVILEGED_GROUPS, APIKeyProvider, APIKeyRecord, privileged_scope_error
from wip_auth.providers.api_key import api_key_prehash, hash_api_key, prehash_matches

from ..models.api_key import StoredAPIKey, key_name_error
from ..models.grant import NamespaceGrant
from ..models.reservation import RuntimeReservation
from .managed import WIP_DEPLOY
from .namespace_identity import reservation_namespace_id
from .reservations import RESERVATIONS_FILE_ENV, ReservationsUnavailable, load_reservations

logger = logging.getLogger("registry.key_import")

# The key file: WIP_REGISTRY_KEY_FILE, which only the Registry reads. An
# install rendered before it existed declares WIP_AUTH_API_KEYS_FILE, which
# wip-auth also loads as config keys, so its imports stay dormant.
KEY_FILE_ENV = "WIP_REGISTRY_KEY_FILE"
LEGACY_KEY_FILE_ENV = "WIP_AUTH_API_KEYS_FILE"
# The key every rendered key file carries (wip-deploy's CANARY_KEY_NAME,
# deployer/src/wip_deploy/spec/deployment.py). Its absence marks a broken render.
CANARY_KEY_NAME = "wip-canary"

_EXPIRES: TypeAdapter[datetime | None] = TypeAdapter(datetime | None)

_lock = asyncio.Lock()
# name -> (prehash of the file's plaintext, the stored hash it was verified against)
_verified: dict[str, tuple[bytes, str]] = {}
# name -> prehash of the file's plaintext, for the shadow check
_file_prehashes: dict[str, bytes] = {}
# Content digests of (key file, reservations file) at the last pass
_last_seen: tuple[str | None, str | None] | None = None
# Why the reservations file could not be used at the last pass, if it could not
_reservations_error: ReservationsUnavailable | None = None
# What the last pass did with the key file, as the health endpoint reports it
# (never why: the reason names paths and keys, and the log has it):
#   "imported"        the file's keys are what the Registry serves;
#   "refused"         the file could not be read or names a key twice — none of
#                     it imported, the previous import stands;
#   "failed"          the import raised partway, possibly half applied;
#   "not_configured"  this Registry has no key file path;
#   "pending"         no pass has finished yet.
# Only "imported" says the file took effect; a pass that raised is never
# reported as one that succeeded.
_key_file_state: str = "pending"
# Names this process has seen as managed records: a provider record under one
# of them that MongoDB no longer backs is stale (see _align_provider).
_seen_managed: set[str] = set()


@dataclass
class ImportReport:
    keys_created: list[str] = field(default_factory=list)
    keys_updated: list[str] = field(default_factory=list)
    keys_removed: list[str] = field(default_factory=list)
    taken_over: list[str] = field(default_factory=list)
    grants_changed: list[str] = field(default_factory=list)
    reservations_changed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def file_prehashes() -> dict[str, bytes]:
    """The plaintext prehash of every key in the last good key file."""
    return dict(_file_prehashes)


def is_dormant(doc: StoredAPIKey, config_key_names: Iterable[str]) -> bool:
    """A managed key the Registry also loads as a config key of the same name.

    It stays out of key sync and of the Registry's provider: the config key
    is what every service resolves its plaintext as, so a second record for
    one plaintext must not reach them.
    """
    return doc.managed_by is not None and doc.name in set(config_key_names)


async def scoped_privileged_keys() -> list[str]:
    """Names of the stored keys in a privileged group that carry a
    namespaces list: a combination the API, the key-file import and the
    restore refuse, so only a key stored before the rule has it."""
    docs = await StoredAPIKey.find(
        {"groups": {"$in": sorted(PRIVILEGED_GROUPS)}, "namespaces": {"$ne": None}}
    ).to_list()
    return sorted(d.name for d in docs if privileged_scope_error(d.groups, d.namespaces))


def _digest(path: str | None) -> str | None:
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _key_file_path() -> str | None:
    return os.getenv(KEY_FILE_ENV) or os.getenv(LEGACY_KEY_FILE_ENV) or None


def _current_digests() -> tuple[str | None, str | None]:
    return _digest(_key_file_path()), _digest(os.getenv(RESERVATIONS_FILE_ENV))


def _read_key_file() -> tuple[list[dict[str, Any]] | None, str | None]:
    """The key file's entries, or (None, why) when it must not be imported."""
    path = _key_file_path()
    if not path:
        return None, None  # a hand-run Registry: nothing to import, nothing to report
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None, f"{path} does not exist"
    except (OSError, ValueError) as e:
        return None, f"{path} cannot be read: {e}"
    entries = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        return None, f"{path} has no list of keys"
    names = [e.get("name") for e in entries]
    if CANARY_KEY_NAME not in names:
        return None, f"{path} lacks the canary key '{CANARY_KEY_NAME}'; not a complete render"
    if len(set(names)) != len(names):
        return None, f"{path} names a key twice"
    for entry in entries:
        record = {k: v for k, v in entry.items() if k != "key"}
        record.setdefault("key_hash", "x")
        try:
            APIKeyRecord(**record)
        except ValidationError as err:
            return None, f"{path}: key '{entry.get('name')}' is invalid: {err}"
        if not entry.get("key") and not entry.get("key_hash"):
            return None, f"{path}: key '{entry.get('name')}' has no key"
        name_error = key_name_error(str(entry.get("name")))
        if name_error:
            return None, f"{path}: {name_error}"
        scope_error = privileged_scope_error(entry.get("groups"), entry.get("namespaces"))
        if scope_error:
            return None, f"{path}: key '{entry.get('name')}': {scope_error}"
    return entries, None


Permission = Literal["read", "write", "admin"]


def _desired_grants(entry: dict[str, Any]) -> dict[str, Permission] | None:
    """A key's grants as the file declares them, or None when it declares
    none (its grants then stay under the API). Namespaces give read, grants
    their level: the rule wip-auth applies to a config key's declared grants."""
    grants = entry.get("grants")
    if grants is None:
        return None
    return {**{ns: "read" for ns in entry.get("namespaces") or []}, **grants}


async def _refresh_provider(
    provider: APIKeyProvider | None, old_hash: str | None, doc: StoredAPIKey | None
) -> None:
    """Keep the Registry's provider in step with a managed record, unless the
    record is dormant (the provider already holds the config key)."""
    if provider is None:
        return
    from .key_shadowing import provider_lock, runtime_record

    async with provider_lock:
        if old_hash:
            provider.remove_key(old_hash)
        if doc is not None and doc.enabled and not is_dormant(doc, provider.config_key_names()):
            provider.remove_key(doc.key_hash)
            provider.add_key(runtime_record(doc))


async def _align_provider(provider: APIKeyProvider) -> None:
    """Make the provider's managed records exactly the enabled, non-dormant
    managed records in MongoDB, whatever earlier passes did.

    A pass refreshes the provider only for what it changed in MongoDB. When
    MongoDB was already current (another replica imported the file, or a
    pass ran without the provider), the provider would otherwise keep a
    rotated key's old hash, a removed key, or miss a new one until restart.

    Only names seen as managed are pruned: a key the API creates enters
    MongoDB and the provider outside provider_lock, so "a provider record
    without a document" alone is not proof of a stale record.
    """
    from .key_shadowing import provider_lock, runtime_record

    docs = await StoredAPIKey.find_all().to_list()
    managed = {d.name: d for d in docs if d.managed_by is not None}
    current = {d.name: d.key_hash for d in docs}
    _seen_managed.update(managed)
    config = provider.config_key_names()
    async with provider_lock:
        for rec in provider.iter_keys():
            if rec.name in config or rec.name not in _seen_managed:
                continue
            doc = managed.get(rec.name)
            live = doc is not None and doc.enabled and not is_dormant(doc, config)
            if current.get(rec.name) != rec.key_hash or (doc is not None and not live):
                provider.remove_key(rec.key_hash)
        held = {rec.key_hash for rec in provider.iter_keys()}
        for doc in managed.values():
            if doc.enabled and not is_dormant(doc, config) and doc.key_hash not in held:
                provider.add_key(runtime_record(doc))


async def _import_keys(
    entries: list[dict[str, Any]], provider: APIKeyProvider | None, report: ImportReport
) -> None:
    from .key_salt import current_salt

    salt = current_salt()
    prehashes: dict[str, bytes] = {}
    for entry in entries:
        prehash = await _import_key(entry, provider, report, salt)
        if prehash is not None:
            prehashes[entry["name"]] = prehash
        await _import_grants(entry["name"], _desired_grants(entry), report)
    await _remove_undeclared_keys({entry["name"] for entry in entries}, provider, report)
    _file_prehashes.clear()
    _file_prehashes.update(prehashes)


def _key_fields(entry: dict[str, Any]) -> dict[str, Any]:
    """The stored fields a key-file entry sets, other than the hash."""
    return {
        "owner": entry.get("owner", "system"),
        "groups": list(entry.get("groups") or []),
        "description": entry.get("description"),
        "expires_at": _EXPIRES.validate_python(entry.get("expires_at")),
        "enabled": entry.get("enabled", True),
        "namespaces": entry.get("namespaces"),
        "grants_managed": entry.get("grants") is not None,
    }


async def _import_key(
    entry: dict[str, Any], provider: APIKeyProvider | None, report: ImportReport, salt: str,
) -> bytes | None:
    """Create or bring up to date the stored key of one key-file entry, and
    refresh the provider when it changed. Returns the plaintext's prehash
    (None for an entry given by hash)."""
    name = entry["name"]
    plaintext = entry.get("key")
    prehash = api_key_prehash(plaintext, salt) if plaintext else None
    fields = _key_fields(entry)

    doc = await StoredAPIKey.find_one(StoredAPIKey.name == name)
    old_hash = doc.key_hash if doc else None
    if doc is None:
        doc = await _create_file_key(entry, plaintext, salt, fields)
        report.keys_created.append(name)
    elif await _update_file_key(doc, entry, plaintext, prehash, salt, fields, report):
        await doc.save()
        if name not in report.keys_created:
            report.keys_updated.append(name)
    if prehash is not None:
        _verified[name] = (prehash, doc.key_hash)
    if old_hash != doc.key_hash or name in report.keys_created or name in report.keys_updated:
        await _refresh_provider(provider, old_hash, doc)
    return prehash


async def _create_file_key(
    entry: dict[str, Any], plaintext: str | None, salt: str, fields: dict[str, Any],
) -> StoredAPIKey:
    """Store a key-file entry's key, managed by the deployer: hashed from its
    plaintext, or with the hash the file gives."""
    key_hash = (
        await asyncio.to_thread(hash_api_key, plaintext, salt)
        if plaintext else entry["key_hash"]
    )
    doc = StoredAPIKey(
        name=entry["name"], key_hash=key_hash, created_by=WIP_DEPLOY,
        managed_by=WIP_DEPLOY, origin="file", **fields,
    )
    await doc.insert()
    return doc


async def _update_file_key(
    doc: StoredAPIKey,
    entry: dict[str, Any],
    plaintext: str | None,
    prehash: bytes | None,
    salt: str,
    fields: dict[str, Any],
    report: ImportReport,
) -> bool:
    """Bring a stored key to what its key-file entry says (taking over a key
    the file did not make); whether anything changed."""
    name = entry["name"]
    changed = False
    if doc.managed_by is None:
        logger.critical(
            "API key '%s' (origin %s, created by %s) has the name of a key in the "
            "install's key file; the key file's key replaces it and wip-deploy "
            "manages it from now on. The replaced key's value stops working.",
            name, doc.origin, doc.created_by,
        )
        report.taken_over.append(f"api_key:{name}")
        doc.managed_by = WIP_DEPLOY
        doc.origin = "file"
        changed = True
    if plaintext and prehash is not None:
        same = _verified.get(name) == (prehash, doc.key_hash) or await asyncio.to_thread(
            prehash_matches, prehash, doc.key_hash
        )
        if not same:
            doc.key_hash = await asyncio.to_thread(hash_api_key, plaintext, salt)
            changed = True
    elif doc.key_hash != entry["key_hash"]:
        doc.key_hash = entry["key_hash"]
        changed = True
    for attr, value in fields.items():
        if getattr(doc, attr) != value:
            setattr(doc, attr, value)
            changed = True
    return changed


async def _remove_undeclared_keys(
    in_file: set[str], provider: APIKeyProvider | None, report: ImportReport,
) -> None:
    """Managed keys the file no longer declares go, as a revoke takes them:
    with their grants, and their API reservations where never used."""
    from .reservation_store import release, reservations_of

    for doc in await StoredAPIKey.find(StoredAPIKey.managed_by == WIP_DEPLOY).to_list():
        if doc.name in in_file:
            continue
        await doc.delete()
        await _refresh_provider(provider, doc.key_hash, None)
        await NamespaceGrant.find(
            {"subject_type": "api_key", "subject": {"$in": [doc.name, f"apikey:{doc.name}"]}}
        ).delete()
        for r in await reservations_of(doc.name):
            if r.managed_by is None:
                await release(r.prefix)
        _verified.pop(doc.name, None)
        report.keys_removed.append(doc.name)


async def _import_grants(
    name: str, declared: dict[str, Permission] | None, report: ImportReport
) -> None:
    """Make the managed key's grants exactly what the file declares. When it
    declares none (None), only grants an earlier import made are removed;
    the key's other grants stay under the API."""
    desired = declared or {}
    existing = await NamespaceGrant.find(
        {"subject_type": "api_key", "subject": {"$in": [name, f"apikey:{name}"]}}
    ).to_list()
    by_ns: dict[str, list[NamespaceGrant]] = {}
    for g in existing:
        by_ns.setdefault(g.namespace, []).append(g)

    for ns, permission in desired.items():
        grants = by_ns.pop(ns, [])
        canonical = next((g for g in grants if g.subject == name), None)
        for g in grants:
            if g is canonical:
                continue
            if g.managed_by is None:
                logger.critical(
                    "Grant to '%s' on '%s' (%s, origin %s) is replaced by the install's "
                    "key file", g.subject, ns, g.permission, g.origin,
                )
                report.taken_over.append(f"grant:{ns}:{g.subject}")
            await g.delete()
        if canonical is None:
            await NamespaceGrant(
                namespace=ns, subject=name, subject_type="api_key",
                permission=permission, granted_by=WIP_DEPLOY,
                managed_by=WIP_DEPLOY, origin="file",
            ).create()
            report.grants_changed.append(f"{ns}:{name}")
        elif (canonical.managed_by, canonical.permission) != (WIP_DEPLOY, permission):
            if canonical.managed_by is None:
                logger.critical(
                    "Grant to '%s' on '%s' (%s, origin %s) is replaced by the install's "
                    "key file (%s)", name, ns, canonical.permission, canonical.origin, permission,
                )
                report.taken_over.append(f"grant:{ns}:{name}")
            canonical.permission = permission
            canonical.managed_by = WIP_DEPLOY
            canonical.origin = "file"
            canonical.granted_by = WIP_DEPLOY
            canonical.expires_at = None
            # The install's file declares this grant: it is effective, never
            # an orphan a restore left waiting.
            canonical.orphaned = False
            canonical.orphaned_at = None
            canonical.namespace_id = None  # an effective grant carries none
            await canonical.save()
            report.grants_changed.append(f"{ns}:{name}")

    # A grant on a namespace the file does not declare: one this import made
    # goes; one the API made goes too when the file owns the key's grants
    # (wip-auth never consulted it for a config key with declared grants).
    owns_grants = declared is not None
    for ns, grants in by_ns.items():
        for g in grants:
            if g.managed_by is None and not owns_grants:
                continue
            if g.managed_by is None:
                logger.warning(
                    "Grant to '%s' on '%s' (%s), made through the API, is removed: the "
                    "install's key file owns this key's grants", g.subject, ns, g.permission,
                )
            await g.delete()
            report.grants_changed.append(f"-{ns}:{g.subject}")


async def _import_reservations(report: ImportReport) -> None:
    """Make the managed reservations exactly the file's. Raises
    ReservationsUnavailable for a file that is present and unusable."""
    path = os.getenv(RESERVATIONS_FILE_ENV)
    if not path:
        return
    reservations = load_reservations()  # raises ReservationsUnavailable
    if reservations is None:
        # Absent (also when it vanished since the change check): a bad read,
        # so the previous import stands.
        report.skipped.append(f"{RESERVATIONS_FILE_ENV}={path} does not exist")
        return

    for prefix, r in reservations.items():
        try:
            await _import_reservation(prefix, r, report)
        except DuplicateKeyError:
            # Another reservation claims one of its id_config prefixes (the
            # unique index); the rest of the file still imports.
            logger.critical(
                "Namespace '%s' in the install's reservations claims an id_config prefix "
                "another reservation holds; not imported. A prefix names one ID sequence "
                "on the install.", prefix,
            )
            report.skipped.append(f"reservation:{prefix}: id_config prefix held elsewhere")

    for doc in await RuntimeReservation.find(RuntimeReservation.managed_by == WIP_DEPLOY).to_list():
        if doc.prefix not in reservations:
            await doc.delete()
            report.reservations_changed.append(f"-{doc.prefix}")


async def _import_reservation(prefix: str, r: Any, report: ImportReport) -> None:
    """Create or bring up to date the stored record of one file reservation."""
    from .reservation_store import reservation_id_prefixes

    settings = r.settings.model_dump(exclude_none=True)
    id_prefixes = reservation_id_prefixes(prefix, r.app, settings)
    doc = await RuntimeReservation.find_one(RuntimeReservation.prefix == prefix)
    # The namespace's id while it exists; none otherwise (the install
    # gives the name to its app, whichever namespace holds it).
    namespace_id = await reservation_namespace_id(prefix, r.app, doc, managed=True)
    if doc is None:
        await RuntimeReservation(
            prefix=prefix, namespace_id=namespace_id, app=r.app, settings=settings,
            created_by=WIP_DEPLOY, managed_by=WIP_DEPLOY, origin="file",
            id_prefixes=id_prefixes,
        ).insert()
        report.reservations_changed.append(prefix)
        return
    if doc.managed_by is None:
        logger.critical(
            "Namespace '%s' is reserved by runtime API key '%s' and by app '%s' in the "
            "install's reservations; the install's reservation replaces it. Key '%s' "
            "keeps its grants.", prefix, doc.app, r.app, doc.app,
        )
        report.taken_over.append(f"reservation:{prefix}")
    wanted = (WIP_DEPLOY, r.app, settings, "file", namespace_id, id_prefixes)
    if (doc.managed_by, doc.app, doc.settings, doc.origin, doc.namespace_id,
            doc.id_prefixes) != wanted:
        doc.managed_by = WIP_DEPLOY
        doc.app = r.app
        doc.settings = settings
        doc.origin = "file"
        doc.namespace_id = namespace_id
        doc.id_prefixes = id_prefixes
        await doc.save()
        report.reservations_changed.append(prefix)


async def _import_key_file(
    entries: list[dict[str, Any]] | None, why: str | None,
    provider: APIKeyProvider | None, report: ImportReport,
) -> None:
    """The key-file step of one pass: import the file when it is readable, record
    the refusal when it is not, and keep the provider in step either way.

    The state keeps the last finished pass's verdict while this step runs:
    "failed" is written only once the pass has actually raised, so a reader
    mid-pass never sees a transient verdict. BaseException, not Exception: a
    pass cancelled mid-import raised CancelledError too, and a cancelled pass
    is not one that succeeded.
    """
    global _key_file_state
    if entries is None:
        _key_file_state = "refused" if why else "not_configured"
        if why:
            logger.error("Key file not imported (nothing changed): %s", why)
            report.skipped.append(why)
        if provider is not None:
            await _align_provider(provider)
        return
    try:
        await _import_keys(entries, provider, report)
        if provider is not None:
            await _align_provider(provider)
    except BaseException:
        _key_file_state = "failed"
        raise
    _key_file_state = "imported"


async def run_pass(provider: APIKeyProvider | None = None) -> ImportReport:
    """One import of both files. Safe to call concurrently: passes run one at a time.

    Every pass keeps the Registry's own provider in step, whichever caller
    started it: without `provider` it uses the one wired at startup. A pass
    that wrote MongoDB without refreshing the provider would leave it stale
    for good, since the next pass finds MongoDB current and changes nothing.
    """
    global _last_seen, _reservations_error
    if provider is None:
        from ..api.api_keys import _api_key_provider_or_none

        provider = _api_key_provider_or_none()
    async with _lock:
        report = ImportReport()
        digests = _current_digests()

        entries, why = _read_key_file()
        await _import_key_file(entries, why, provider, report)

        try:
            await _import_reservations(report)
            _reservations_error = None
        except ReservationsUnavailable as e:
            logger.critical("Reservations file not imported (nothing changed): %s", e)
            report.skipped.append(str(e))
            _reservations_error = e

        _last_seen = digests
        changes = [
            report.keys_created, report.keys_updated, report.keys_removed,
            report.taken_over, report.grants_changed, report.reservations_changed,
        ]
        if any(changes):
            logger.info(
                "Key import: keys created=%s updated=%s removed=%s; grants=%s; "
                "reservations=%s; taken over=%s",
                report.keys_created, report.keys_updated, report.keys_removed,
                report.grants_changed, report.reservations_changed, report.taken_over,
            )
        announce, keys_changed = _access_announcement(report)
        if announce:
            from .event_bus import access_changed

            await access_changed(keys=keys_changed)
        return report


def _access_announcement(report: ImportReport) -> tuple[bool, bool]:
    """(announce at all, the runtime key set changed) for an import pass.

    A key taken over is also counted as updated, so the key set changed
    exactly when a key was created, updated or removed. A grant taken over
    changes access as a grant change does; a reservation taken over does not
    (the services cache no reservations), like a plain reservation change.
    """
    keys_changed = bool(report.keys_created or report.keys_updated or report.keys_removed)
    access_taken_over = any(not t.startswith("reservation:") for t in report.taken_over)
    return keys_changed or access_taken_over or bool(report.grants_changed), keys_changed


async def ensure_current(provider: APIKeyProvider | None = None) -> None:
    """Import now if either file changed since the last pass, so a lookup
    never answers from an import older than the files. Raises
    ReservationsUnavailable when the reservations file is unusable."""
    if _current_digests() != _last_seen:
        await run_pass(provider)
    if _reservations_error is not None:
        raise _reservations_error


async def run_loop(provider: APIKeyProvider | None) -> None:
    """Import, then recompute the shadows, every RECONCILE_INTERVAL_SECONDS
    until cancelled. A pass also re-asserts every managed record, so a
    MongoDB restore under a running Registry heals within one interval."""
    from . import key_salt, key_shadowing

    while True:
        await asyncio.sleep(key_shadowing.RECONCILE_INTERVAL_SECONDS)
        try:
            # Another Registry replica may have adopted a restored salt.
            await key_salt.refresh(provider)
            await run_pass(provider)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Key import failed; the previous import stands")
        if provider is not None:
            try:
                await key_shadowing.reconcile(provider)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("API key shadow check failed; keeping the previous result")


def key_file_state() -> str:
    """What the last pass did with the key file (see _key_file_state)."""
    return _key_file_state


def reset_for_tests() -> None:
    global _last_seen, _reservations_error, _key_file_state
    _verified.clear()
    _seen_managed.clear()
    _file_prehashes.clear()
    _last_seen = None
    _reservations_error = None
    _key_file_state = "pending"
