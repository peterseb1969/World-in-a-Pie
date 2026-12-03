"""reporting-sync's PostgreSQL roles: nothing it serves runs as a superuser.

The reporting database's bootstrap login (``POSTGRES_USER``, ``wip`` on a
standard install) is the superuser the PostgreSQL image creates. The service
used to do everything as that role, including executing caller-supplied SQL.
Now it runs as two ordinary roles:

- the **sync owner** owns every reporting schema and relation and does the
  DDL the sync pipeline needs (create/drop schemas, tables, indexes, views);
- the **reader** can only read what the owner owns, in read-only
  transactions with a statement timeout; caller-driven SQL from privileged
  keys runs as it.

Neither is a superuser, and neither can create roles or databases. A third
login, the **role manager**, creates the per-namespace and per-scope roles
that non-privileged caller SQL runs as (``scoped_reads.py``). It holds
CREATEROLE, so it never serves requests and is opened only to provision. The
bootstrap login is used once, at startup, on a single connection that is
closed before the service takes requests: it creates or normalises the two
roles, gives the owner what the bootstrap role owned, and grants the reader
read access. Every step is idempotent, so it runs on every start — which
also restores the roles after the database volume is rebuilt.
"""

import logging
from dataclasses import dataclass, field

import asyncpg

from .schema_manager import CLOSED_SCHEMA_COMMENT

logger = logging.getLogger(__name__)

_ROLE_ATTRIBUTES = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
_MANAGER_ATTRIBUTES = "LOGIN NOSUPERUSER NOCREATEDB CREATEROLE NOREPLICATION NOBYPASSRLS"
_SYSTEM_SCHEMA_FILTER = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema') "
    "AND n.nspname NOT LIKE 'pg\\_%'"
)
# relkind -> the ALTER statement that changes its owner. Indexes and
# sequences owned by a column follow their table.
_ALTER_FOR_KIND = {
    "r": "TABLE",
    "p": "TABLE",
    "f": "FOREIGN TABLE",
    "v": "VIEW",
    "m": "MATERIALIZED VIEW",
    "S": "SEQUENCE",
}
# Serialises provisioning across concurrent starts against one database.
_PROVISION_LOCK_KEY = 0x5749505F524F4C45  # "WIP_ROLE"
# How long each lock wait of the startup reader grants may take. A namespace drop
# holds a schema's lock while it counts every table's rows, and the pools are
# stored only after these grants run, so an unbounded wait here would delay
# reporting-sync's SQL endpoints behind one deletion. The bound covers these
# grants only: the close, the drop, the grant step of a scoped read and the
# ensure of a missing schema wait on the same lock with no timeout.
_GRANT_LOCK_TIMEOUT = "10s"


@dataclass
class RoleSpec:
    owner: str
    owner_password: str
    reader: str
    reader_password: str
    reader_statement_timeout: str = "300s"
    # The role manager; provisioned only when both are set.
    manager: str = ""
    manager_password: str = ""


@dataclass
class ProvisionReport:
    roles_created: list[str] = field(default_factory=list)
    schemas_reowned: int = 0
    relations_reowned: int = 0
    # Schemas whose grants waited past _GRANT_LOCK_TIMEOUT for a lock: not granted.
    schemas_skipped: list[str] = field(default_factory=list)


async def _ensure_role(
    conn: asyncpg.Connection, name: str, password: str, attributes: str = _ROLE_ATTRIBUTES,
) -> bool:
    """Create the role if missing and (re)set its attributes and password.

    Returns True when the role was created. The password is set on every
    start, so changing the secret and restarting rotates it. Utility
    statements take no bind parameters, so the statement is built with
    PostgreSQL's own quoting (format %I / %L) on the server.
    """
    created = not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = $1)", name
    )
    if created:
        await conn.execute(
            await conn.fetchval(f"SELECT format('CREATE ROLE %I {attributes}', $1::text)", name)
        )
    await conn.execute(
        await conn.fetchval(
            f"SELECT format('ALTER ROLE %I WITH {attributes} PASSWORD %L', $1::text, $2::text)",
            name,
            password,
        )
    )
    return created


async def _quoted(conn: asyncpg.Connection, template: str, *args: str) -> str:
    """Build a utility statement with server-side identifier quoting."""
    placeholders = ", ".join(f"${i + 1}::text" for i in range(len(args)))
    return str(await conn.fetchval(f"SELECT format('{template}', {placeholders})", *args))


async def _grant_reader_on(conn: asyncpg.Connection, schema: str, reader: str) -> bool:
    """Grant the reader one schema under that schema's close lock, in a
    transaction of its own: it holds no other schema's lock while it waits,
    and each lock wait in it is bounded at _GRANT_LOCK_TIMEOUT. False when a
    lock in that transaction waited that long — SET LOCAL covers every statement
    in it, so the wait can be on the advisory lock, on the catalog read or on
    the GRANTs, and this transaction can wait on each of them in turn; the
    schema is then left as it is."""
    try:
        async with conn.transaction():
            await conn.execute(await _quoted(conn, "SET LOCAL lock_timeout = %L", _GRANT_LOCK_TIMEOUT))
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"wip-ns:{schema}")
            current = await conn.fetchrow(
                "SELECT obj_description(oid, 'pg_namespace') AS note FROM pg_namespace "
                "WHERE nspname = $1",
                schema,
            )
            # Dropped, or closed, while this step waited for its lock.
            if current is None or current["note"] == CLOSED_SCHEMA_COMMENT:
                return True
            await conn.execute(await _quoted(conn, "GRANT USAGE ON SCHEMA %I TO %I", schema, reader))
            await conn.execute(await _quoted(
                conn, "GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I", schema, reader,
            ))
    except asyncpg.exceptions.LockNotAvailableError:
        return False
    return True


async def provision_roles(conn: asyncpg.Connection, spec: RoleSpec) -> ProvisionReport:
    """Create, normalise and grant the two service roles. Idempotent.

    ``conn`` must belong to a role that can create roles and change object
    ownership — the database's bootstrap superuser on a standard install.
    """
    report = ProvisionReport()
    database = await conn.fetchval("SELECT current_database()")
    bootstrap = await conn.fetchval("SELECT current_user")

    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _PROVISION_LOCK_KEY)
        for name, password in ((spec.owner, spec.owner_password), (spec.reader, spec.reader_password)):
            if await _ensure_role(conn, name, password):
                report.roles_created.append(name)

        # Pin search_path so an unqualified name can never resolve into a
        # schema named after the role (the bookkeeping split's cause).
        for name in (spec.owner, spec.reader):
            await conn.execute(await _quoted(conn, "ALTER ROLE %I SET search_path = public", name))
        await conn.execute(await _quoted(conn, "ALTER ROLE %I SET default_transaction_read_only = on", spec.reader))
        await conn.execute(await _quoted(
            conn, "ALTER ROLE %I SET statement_timeout = %L", spec.reader, spec.reader_statement_timeout,
        ))

        await conn.execute(await _quoted(conn, "GRANT CONNECT, CREATE ON DATABASE %I TO %I", database, spec.owner))
        await conn.execute(await _quoted(conn, "GRANT CONNECT ON DATABASE %I TO %I", database, spec.reader))
        await conn.execute(await _quoted(conn, "GRANT USAGE, CREATE ON SCHEMA public TO %I", spec.owner))
        await conn.execute(await _quoted(conn, "GRANT USAGE ON SCHEMA public TO %I", spec.reader))

        if spec.manager and spec.manager_password:
            if await _ensure_role(conn, spec.manager, spec.manager_password, _MANAGER_ATTRIBUTES):
                report.roles_created.append(spec.manager)
            await conn.execute(await _quoted(conn, "ALTER ROLE %I SET search_path = public", spec.manager))
            # The grant option lets it give the scope roles it creates
            # CONNECT, whatever PUBLIC holds on this database.
            await conn.execute(await _quoted(
                conn, "GRANT CONNECT ON DATABASE %I TO %I WITH GRANT OPTION", database, spec.manager,
            ))

    # Re-ownership: everything the bootstrap role owns in non-system
    # schemas moves to the owner — one transaction per schema, so a large
    # install stays under max_locks_per_transaction. Objects some other role
    # owns (an operator's own tables) are left alone.
    schemas = await conn.fetch(
        f"""
        SELECT n.nspname, pg_get_userbyid(n.nspowner) AS owner
        FROM pg_namespace n
        WHERE {_SYSTEM_SCHEMA_FILTER}
        ORDER BY n.nspname
        """  # nosec B608  # SQL fragments are code constants, values bound
    )
    for row in schemas:
        schema = row["nspname"]
        async with conn.transaction():
            if schema != "public" and row["owner"] == bootstrap:
                await conn.execute(await _quoted(conn, "ALTER SCHEMA %I OWNER TO %I", schema, spec.owner))
                report.schemas_reowned += 1
            relations = await conn.fetch(
                """
                SELECT c.relname, c.relkind::text AS relkind
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = $1
                  AND pg_get_userbyid(c.relowner) = $2
                  AND c.relkind::text = ANY($3::text[])
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_depend d
                      WHERE d.objid = c.oid AND d.deptype = 'a'
                        AND d.classid = 'pg_class'::regclass
                        AND d.refclassid = 'pg_class'::regclass
                  )
                """,
                schema,
                bootstrap,
                list(_ALTER_FOR_KIND),
            )
            for rel in relations:
                kind = _ALTER_FOR_KIND[rel["relkind"]]
                await conn.execute(await _quoted(
                    conn, f"ALTER {kind} %I.%I OWNER TO %I", schema, rel["relname"], spec.owner,
                ))
                report.relations_reowned += 1

    # The reader can read everything the owner owns, now and later — except
    # the schema of a namespace whose deletion has begun (close_namespace
    # revoked its USAGE; re-granting it here on a restart would reopen it).
    # Each schema is checked under the per-schema lock close_namespace takes,
    # so a close running alongside (another replica during a rolling update)
    # is either seen by the check or waits for the grants and revokes them.
    owned = await conn.fetch(
        f"""
        SELECT n.nspname FROM pg_namespace n
        WHERE {_SYSTEM_SCHEMA_FILTER}
          AND (pg_get_userbyid(n.nspowner) = $1 OR n.nspname = 'public')
        """,  # nosec B608  # SQL fragments are code constants, values bound
        spec.owner,
    )
    for schema in sorted(row["nspname"] for row in owned):
        if not await _grant_reader_on(conn, schema, spec.reader):
            report.schemas_skipped.append(schema)
    if report.schemas_skipped:
        logger.warning(
            "Reader grants skipped for %s: the grants waited more than %s for a lock "
            "(most often a namespace being closed or dropped). The reader keeps the "
            "grants it already had there; the next start grants them again.",
            ", ".join(report.schemas_skipped), _GRANT_LOCK_TIMEOUT,
        )
    async with conn.transaction():
        await conn.execute(await _quoted(
            conn, "ALTER DEFAULT PRIVILEGES FOR ROLE %I GRANT SELECT ON TABLES TO %I", spec.owner, spec.reader,
        ))
        await conn.execute(await _quoted(
            conn, "ALTER DEFAULT PRIVILEGES FOR ROLE %I GRANT USAGE ON SCHEMAS TO %I", spec.owner, spec.reader,
        ))

    logger.info(
        "PostgreSQL roles ensured (%s, %s): created %s; re-owned %d schemas, %d relations",
        spec.owner, spec.reader, report.roles_created or "none",
        report.schemas_reowned, report.relations_reowned,
    )
    return report


async def is_privileged(conn: asyncpg.Connection) -> bool:
    """True when the connection's role is a superuser or can create roles —
    a pool that must never serve requests."""
    return bool(await conn.fetchval(
        "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user"
    ))
