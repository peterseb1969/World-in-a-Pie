---
section: fixes
cases: [1525]
---

### Ingest: a redirect from a target is a failed outcome, not a success

ingest-gateway treated any answer under 400 as a success. It does not follow
redirects, so a 301, 302, 307 or 308 from a target (a misconfigured URL, a
proxy) was recorded as `success` and the message acked, although nothing was
written. Any status outside 2xx is now `failed`, with `HTTP <status>: …` in
`error`, and is not retried: redelivery to the same URL gets the same redirect.

**Producers:** an outcome with `status: failed` and a 3xx `http_status_code`
means nothing was written.
