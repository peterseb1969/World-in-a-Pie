---
section: fixes
cases: [1558]
---

### Registry and dependency outages keep the rest of the answer

- **Bulk delete.** After one item met a Registry outage, document-store's
  `DELETE /documents` refused every later item as the same outage, a
  document already deleted included. Such an item, which asks the Registry
  nothing, now answers `deleted`; a hard delete, or a soft delete of an
  active document, is still refused without asking the Registry again.
- **validate-bulk.** An item whose validation met a dependency outage now
  carries the outage's `details` on its error (`dependency`, or
  `rule: registry_unavailable`), where it carried only the code and message.
- **Hard delete.** A Registry that cannot answer the read-permission check on
  a referrer's namespace reports `Registry unavailable (read permission on
  '<ns>')`, without the "for a peer" that belonged to the relationships read.
- **Draft activation.** An activation that stops part-way (`activation_incomplete`)
  now returns the warnings gathered before it stopped, such as
  `synonym_not_reclaimed` for a member already activated, where it returned none.
