---
section: fixes
cases: [1555]
packages: [wip-auth]
---

### The bulk namespace lookup names an unanswered request as the outage

`wip_auth`'s bulk namespace lookup — the request the isolation gates make to
learn where each referenced entry lives — gave every failed request one class:
`RegistryError`, whether the Registry answered 503 or refused the request with a
4xx. A connection that dropped left the call as a raw `httpx` error, and a 200
whose body could not be read failed as a JSON error.

The lookup now raises `RegistryUnavailableError`, with the operation named
(`entry namespace lookup`), for a transport failure, a timeout, a 5xx or a 429,
as the same client's lifecycle calls already do, and also for a 200 whose body
is not a lookup answer. Any other non-200 — the Registry settling the request
and refusing it — stays `RegistryError`. `lookup_entry_namespaces` with
`raise_on_error=False` still answers `{}` for a failed lookup of either class.

Two neighbouring reads follow the same rule. `place_entries` reads the entries
the bulk lookup misses one by one: a dropped connection, a 5xx, a 429 or a 200
that is not an entry now raises `RegistryUnavailableError` (`entry read`), where
a 5xx was a `RegistryError` and a dropped connection a raw `httpx` error. A 404
still means no entry, and any other non-200 stays `RegistryError`. The candidate
lookup, and its by-id fallback for a Registry without the candidates route,
already raised the outage for every non-200; a 200 whose body is not the answer
now raises it too, where it failed as a JSON error.

Who notices: the four isolation gates that make this call (document-store's
inbound gate and reference validator, template-store's inbound gate and reference
check) already turned a lookup the Registry did not answer into a 503, so a write that met a 5xx or a
dropped connection keeps the status it had. What changes is a 200 the gates could
not read: `json.JSONDecodeError` is neither a `RegistryError` nor an
`httpx.HTTPError`, so none of their catches took it, and the whole write went
down as this service's own **500**. It now reaches the caller as the outage the
gates report for a Registry that did not answer.
Reporting-Sync's entity-references answer, the one caller of `place_entries`,
keeps its **503** for these failures and gains `error_code: registry_unavailable`,
where it carried only `detail`. A document write whose value-form reference
meets an unreadable candidate answer now gets the outage class a non-200 already
gave it there, not a JSON error.

**Action:** none required. Nothing that answered 503 changed status. A caller
that recognises `details.rule == "registry_unavailable"` (or
`error_code: registry_unavailable` on a route answer) now also sees it where it
used to meet a 500.
