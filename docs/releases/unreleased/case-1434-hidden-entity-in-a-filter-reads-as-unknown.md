---
section: fixes
cases: [1434]
packages: [wip-auth]
---

### A template or term the caller may not see, named in a filter or a would-be write, answers as one that names nothing

A filter, a traversal start or a would-be write named its template, term or
terminology by `ns:VALUE` or by id. The Registry resolves with the service's
access, so the door resolved an entity in a namespace the caller cannot read,
found nothing of it in the caller's namespaces, and answered differently from
an id that names nothing:
- 200 with an empty page, a traversal or a `template_not_found` validation
  (which named the canonical id);
- a 202 import job;
- a migrate refusal naming the template's canonical id;
- a file upload accepted, with the hidden template stored in its
  `allowed_templates`;

where an unknown id got a 404. The difference told the caller the entity
exists.

These doors now answer such an entity exactly as an unknown one:
- template-store `GET /templates?extends=`;
- document-store `GET /documents?template_id=`, `POST /documents/query`,
  `GET /documents/by-identity/{hash}?template_id=`, `GET /documents/impact-stats`,
  the relationships edge-type filter, the three `/validation` doors, `POST /import`,
  `POST /documents/migrate`, and a file's `allowed_templates` on upload and update;
- def-store's term-relation listings and the ancestors, descendants, parents
  and children traversals, in the field form too.

**Which entities count as hidden** is the inbound gate's rule. An entity is
hidden when the caller cannot read its namespace and that namespace does not
accept references from every writer. `wip` and a namespace with
`inbound_references: open` and not locked for deletion stay visible, so a
caller still filters its own documents by a shared template it cannot read.
A reference a document already carries does not count: after a key loses read
on a closed namespace, a filter that resolves the identifier in a namespace
(an `NS:VALUE`, or an id with `?namespace=` or a single-namespace key) answers
404 for a template its own documents still carry, and a file update that keeps
such an `allowed_templates` entry is refused.
`wip://conventions` lists which doors need read on the entity's namespace
and which follow the inbound gate.

`resolve_or_404` and `resolve_term_by_fields_or_404` gain `readable=True` for
doors like these, and `wip_auth.fastapi_helpers.entity_visible` answers the
same question for an id a door resolved some other way.
