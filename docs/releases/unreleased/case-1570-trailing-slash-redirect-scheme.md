---
section: fixes
cases: [1570]
packages: [wip-deploy]
---

### A trailing-slash redirect through the edge keeps the scheme the client used

FastAPI answers a path with a trailing slash that matches no route with a 307 to
the path without it, and Starlette builds that `Location` as an absolute URL from
the request as the service sees it. Behind wip-caddy the request is the plain-http
hop the edge dials, so the answer named `http://` on a port that speaks only https:
a client following it (`curl -L`, a browser, httpx with `follow_redirects`) failed
where the same path without the slash worked. `/api/def-store/terminologies/`,
`/api/template-store/templates/` and `/api/registry/namespaces/` did this on a
Caddy-routed install, and every other service behaved the same way.

The edge already sends the scheme: Caddy sets `X-Forwarded-Proto` to the scheme it
served, and on k8s wip-caddy sets it to `https` for every backend. uvicorn applies
it only from a peer listed in `FORWARDED_ALLOW_IPS`, which defaults to loopback and
was set nowhere, so each service ignored it. `wip-deploy` now hands
`FORWARDED_ALLOW_IPS=*` to the eight services that serve HTTP with uvicorn:
registry, def-store, template-store, document-store, reporting-sync, ingest-gateway,
auth-gateway and mcp-server. The edge's own address cannot be rendered instead — a
rendered install gives its containers no static address, so wip-caddy's is
assigned at each start, and the ingress controller's pods are unknown on k8s — and
a list that misses the edge leaves the redirect wrong without saying so. What a
peer can forge with it is the scheme of its own redirects and the client address
uvicorn records: a proxied request is still rate-limited on `X-Forwarded-For`
itself, so per-client buckets are unchanged, and asserting a user through proxy
headers still needs a privileged API key. A request carrying no forwarded
headers — a container or kubelet health probe, a call from another service — is
unaffected.

**Action:** re-render an existing install (`wip-deploy redeploy --name <install>`)
so its services take the variable up. Until then, call the paths without the
trailing slash.
