---
section: fixes
cases: [1282]
---

### A strict namespace refuses a reference the Registry cannot place

A document in a namespace with `isolation_mode: strict` may reference only
its own namespace and its allow-list. The check learns where a term or file
lives from the Registry, which answers only for an active entry. A term or
file whose entry was soft-deleted or removed at the Registry, an entry still
reserved — an identity provisioning minted ahead of its activation step, which
resolves only once activated — or an id several entries hold, came back with no
namespace, and the check let the reference through. A retired term or file is
not among these: its entry stays active, so the Registry places it. Such a
reference is now refused (`reference_violation` with `details.rule`
`unresolved_reference`, naming the id; `cross_namespace` stays the rule of a
refusal that also crosses a forbidden namespace): a strict namespace admits only
what it can show is inside its bounds.

The Registry's bulk lookup can also answer one id with an error inside an
otherwise successful response. Every service that places references with it
(the strict check above, both stores' inbound checks, template-store's
reference check) read that id as "nowhere"; they now treat it as the
Registry being unavailable for that write. reporting-sync's
entity-references view, which hides references into namespaces the caller
cannot read, places entries of any status: it reads such an id on its own,
as it already read an id the lookup missed. When that read finds the entry,
the reference is placed as usual; when the Registry has no entry for it
(404), the reference is reported broken and the view answers 200; only a
read the Registry does not answer, or refuses, makes the view answer 503.
One id the bulk lookup failed on no longer turns the whole view into a 503.
