---
section: operational
cases: [1511]
---

### auth-gateway and the MCP server name their build on `/health`

The `/health` payloads of auth-gateway and of the MCP server's network
transports (streamable HTTP, SSE) now carry the `build` block (`version`, `sha`,
`built_at`, `image_tag`) the other services report on their root endpoint.
Between releases the platform version does not move, so this block is what
tells two builds apart. The field is additive; the `status` and `service`
fields are unchanged.
