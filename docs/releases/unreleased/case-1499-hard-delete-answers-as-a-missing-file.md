---
section: fixes
cases: [1499]
---

### Hard-deleting a file in a namespace you cannot read answers as an unknown file id

**document-store:** `DELETE /files/{file_id}/hard` asked for admin on the file's
namespace and answered a namespace invisible to the caller with
`Namespace not found`, while an id that names nothing got the door's own miss
(`Could not resolve file_id '<id>' …`, or `File not found` for a key scoped to
several namespaces): the difference confirmed that the file exists, and where.
The door now answers either with the same miss, as the other file doors do. A
caller who can read the namespace but lacks admin still gets 403.
