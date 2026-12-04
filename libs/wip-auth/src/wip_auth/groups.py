"""The platform's own group names.

Fixed names, not settings: the Registry, every store, the auth gateway and
the deployer all recognise these groups by name, so a service that spelled
one differently would disagree with the authority it asks. Every Python
service takes them from here; a source check in each suite
(``wip_auth.testing.assert_no_privileged_group_literals``) fails on a new
inline spelling, so the copies cannot drift apart again.

Leaf module: no imports from the rest of wip_auth, so providers, policies
and config can all use it without import order mattering.
"""

from typing import Final

# Platform administrators: admin on every namespace (a namespace locked for
# deletion excepted — the Registry answers for that).
ADMIN_GROUP: Final = "wip-admins"

# The platform's own services, calling each other with the install's keys.
SERVICES_GROUP: Final = "wip-services"

# Groups whose callers act for the platform rather than for one namespace:
# their keys are never scoped (namespaces=None, see privileged_scope_error),
# and they pass the platform-level gates (system endpoints, reserved
# synonyms, stack-wide backup). Membership is not the per-namespace
# permission: the stores ask the Registry that question, and its answer
# gives admin everywhere to wip-admins alone, leaving a wip-services key
# with its grants. At the Registry's own doors the group is wider, read AND
# write, and the doors split two ways on what they ask. Resolution, search
# and synonym add/remove/merge (which ask write through the same flag) reach
# every namespace not locked for deletion. The entry routes — register,
# provision, reserve, activate, PUT and DELETE /entries — ask a privileged
# key and no namespace permission, and go by the namespace's own status:
# register, provision and reserve read it and run only where the namespace is
# active, while activate, PUT and DELETE /entries read no status at all, so
# they reach entries of a namespace locked for deletion as well (a hard
# DELETE asks that namespace only for its deletion_mode).
#
# The stores gate a further set of doors by group rather than by a grant, and
# a services key passes those too: reporting-sync's raw SQL (POST /query,
# POST /export/csv) runs a privileged key on the reader pool, which reads
# every namespace's schema, and reporting-sync's operator routes, the
# integrity scans (GET /health/integrity) and namespace storage-object
# deletion are listed by group precisely because a service key holds no
# grants to gate them with. Storage-object deletion asks the namespace back
# by status: bytes go only while the Registry holds a deletion journal for
# that namespace that is still running, and the namespace is locked for
# deletion or already gone. So "no further than its grants" holds of the
# per-namespace permission check, and of nothing on either list above.
PRIVILEGED_GROUPS: Final = frozenset({ADMIN_GROUP, SERVICES_GROUP})


def privileged_scope_error(groups: list[str] | None, namespaces: list[str] | None) -> str | None:
    """Why a key in these groups may not carry this namespaces list, or None.

    A key in a privileged group is the platform acting on every namespace,
    so it is never scoped: a list on it, an empty one included, would scope
    it at some doors (a store's per-namespace permission) and not at others
    (the Registry's platform doors), a key no door agrees about. A key that
    needs a namespace scope carries no privileged group and gets its access
    through grants.
    """
    if namespaces is None:
        return None
    held = sorted(set(groups or []) & PRIVILEGED_GROUPS)
    if not held:
        return None
    return (
        f"a key in {', '.join(held)} acts on every namespace and is never "
        f"scoped, so it cannot carry `namespaces` ({namespaces!r}); drop the "
        "list, or drop the group and give the key grants"
    )
