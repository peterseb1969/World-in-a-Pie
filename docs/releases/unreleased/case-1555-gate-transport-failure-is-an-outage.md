---
section: fixes
cases: [1555]
---

### A dropped connection at document-store's isolation gates reads as a Registry outage

Creating a document asks the Registry where its references live — the inbound
gate's namespace lookup, and the reference validator's placement check. Neither
caught a transport failure: `httpx.ConnectError` and `httpx.ReadTimeout` are
neither a `RegistryError` nor a `RegistryUnavailableError`, so a connection that
dropped or timed out on the way to the Registry escaped both gates unhandled and
the write answered **500** — this service's own fault, for a dependency that had
not answered.

Both gates now name it as what it is, and a caller reads it the way it reads any
Registry outage on that path: `error_code: "registry_error"` with
`details.rule: "registry_unavailable"` on the item that met it, or **503** with
`error_code: "registry_unavailable"` where the answer reaches the route. The
reference is refused, never written, and never reported as missing.

**Action:** none required. A monitor that filed a **500** from
`POST /api/document-store/documents` as a document-store fault now sees the
outage code, which is the one a retry answers.
