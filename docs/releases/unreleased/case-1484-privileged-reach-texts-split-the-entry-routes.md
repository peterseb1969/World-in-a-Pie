---
section: fixes
cases: [1484]
packages: [wip-auth]
---

### The texts on what a privileged key reaches now split the Registry's entry routes

Four texts listed the Registry's entry routes under one sentence: gated by "holds
a privileged key" alone, on every namespace not locked for deletion. That list
covers two kinds of route, which differ in both halves of the sentence.
`/entries/register`, `/provision` and `/reserve` read the namespace and run only
where it is `active`, so an archived one, a locked one, or one that does not
exist is refused. `/activate`, `PUT /entries` and `DELETE /entries` read no
namespace status and reach the entries of a namespace locked for deletion too — a
hard delete asks that namespace only for its `deletion_mode`. Four further routes
stand behind the same privileged-key gate and ask no namespace at all:
`/entries/deactivate` and `/entries/reactivate` retire and reclaim an entry's
synonyms, `/entries/rekey-identity` moves a document entry's identity key, and
`/entries/advance-counters` raises a prefix's counter. Namespace storage-object
deletion runs the other way round: it removes bytes only for a namespace locked
for deletion or already gone, and only while the Registry holds a deletion journal
for it that is still running.

The guide's §4.5, the `wip-auth` notes on the privileged groups and the
Registry's `NamespaceAccess` now say which entry route consults the namespace,
and what it consults; the reference policy, the federated-group rule and the
system-archive note on `ArchiveScope` name the doors each group reaches, and
`stack_wide` says platform-wide where it said reaches every namespace.
`schemas/registry.json` is refreshed with the served description of
`ArchiveScope.keys_left_out`. `NamespaceAccess` also names the doors it actually
gates: it covers the synonym routes, which ask write through the same flag, not
resolution and search alone.

The failure-modes table no longer sends a key that gets 403 on every call to
`wip-services`: at a store's per-namespace check such a key reaches no further
than its grant rows, and with none it still sees no namespace. The cure is a
`namespaces` list, on which key creation writes a grant (`read`, unless the call
grants more). `wip-admins` answers it another way, by being admin wherever a
namespace is not locked for deletion.

**Action:** none — no gate moved. The routes behaved this way before and do now;
what was wrong was the words describing them.
