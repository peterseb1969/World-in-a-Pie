---
section: fixes
cases: [1462]
---

### Listings that name no namespace include the archived namespaces the caller can read

Archiving a namespace stops new entries; it does not take away read access.
For anyone but an administrator, though, the Registry's list of namespaces a
caller can read named active namespaces only. Every listing that names no
namespace filters by that list (documents, files, table views, terminologies,
terms, ontology, audit, templates, Registry entries and search), so a reader of
an archived namespace got nothing from it there. The answer was an empty
result, with nothing to say data was left out, even though reading the same
entities by id or with `?namespace=` worked. An administrator's list already
held archived namespaces.

The list now holds every namespace the caller can read, archived ones
included; a namespace locked for deletion stays out for everyone. The same
change applies to the Registry's own listings and to reporting SQL for a
namespace-scoped caller.

`GET /api/registry/my/namespaces` ("namespaces I can access") lists the same
namespaces: archived ones the caller can read are now included (administrators'
too), and each row gains `status` (`"active"` or `"archived"`), so a client can
mark or filter namespaces that accept no new entries. A namespace locked for
deletion is never listed. A client that offers these namespaces as places to
write should leave out `status: "archived"`.

**Action:** none for most callers. One narrowing: reporting-sync takes a
caller's namespace from this list when the caller can read exactly one
namespace and names none. A caller who reads one active and one archived
namespace, and whose key is not scoped to a single namespace (an OIDC login,
for example), now names the namespace in reporting calls. A key's own
namespace scope is unaffected.

This list is also the set a terminology value is searched in when the call
names no namespace, so a value that lives in both an active and an archived
namespace the caller reads resolves no longer: the call answers 400 "ambiguous"
and has to pass `namespace=`. Neither narrowing is new for an administrator,
whose list already held archived namespaces — but a value shared by two
namespaces their key reads answers 400 for them too, as it did before.
