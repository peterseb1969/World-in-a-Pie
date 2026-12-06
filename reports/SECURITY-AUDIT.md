# WIP Security Audit Report

**Date:** 2026-03-20
**Scope:** Code review and configuration review of the entire WIP attack surface
**Auditor:** Automated security audit with manual review

> **Superseded tooling note (2026-06-10, CASE-383):** v1 commands referenced
> in this report (`setup.sh --prod`, `production-check.sh`) were retired —
> the scripts in commit `69f7036` and the checker in the CASE-383 sweep.
> `wip-deploy install` is the current installer (secrets are generated
> randomly per install); `wip-deploy verify --security --name <install>` is
> the v2 pre-exposure check (CASE-445). Where a row names `setup.sh` or
> `production-check.sh`, that part describes the v1 remediation; rows updated
> since describe the current code.

---

## Executive Summary

A comprehensive security audit was performed on the World In a Pie (WIP) project covering all core services, authentication library, infrastructure configuration, and deployment tooling. The audit identified 4 critical, 7 high, 8 medium, and 6 low severity findings. All findings have been remediated.

---

## Threat Model

### Deployment Tiers

| Tier | Environment | Network | Trust Level |
|------|-------------|---------|-------------|
| **Tier 1** | Home Pi on LAN | Trusted local network | Household members |
| **Tier 2** | Internet-exposed Pi/VPS | Public internet | Untrusted anonymous users |
| **Tier 3** | Enterprise / cloud | Corporate network + internet | Compliance-grade |

### Assets Protected

1. **Data at rest** — MongoDB documents, PostgreSQL reporting data, MinIO files
2. **Credentials** — API keys, OIDC tokens, database passwords, NATS tokens
3. **Service availability** — All API services + UI
4. **Configuration integrity** — Compose files, Caddy config, Dex config

---

## Findings and Remediation

### CRITICAL

| ID | Finding | Status | Fix |
|----|---------|--------|-----|
| C1 | CORS wildcard with credentials | **Fixed** | Default CORS origin changed to `https://localhost:8443`. Restricted `allow_methods` and `allow_headers` to required values only. Configurable via `CORS_ORIGINS` env var. setup.sh generates hostname-specific CORS for prod. |
| C2 | No file upload size limit | **Fixed** | Added `WIP_MAX_UPLOAD_SIZE` (default 100MB). Upload endpoint reads in 64KB chunks with byte counter, returns HTTP 413 if exceeded. Document import (`/import`, `/import/preview`) reads the same way (2026-11-08). |
| C3 | No rate limiting | **Fixed** | `wip_auth.ratelimit` installs a per-client limit (default 40,000 req/min, `WIP_RATE_LIMIT`; empty disables) in every HTTP service: registry, def-store, template-store, document-store, reporting-sync, ingest-gateway, auth-gateway and the MCP server's network transports, one budget per client per service. It applies to every request that came through Caddy (keyed by the rightmost `X-Forwarded-For` entry outside the ranges wip-caddy trusts, `WIP_TRUSTED_PROXIES`: on k8s the pod ranges, so entries a client put left of the ingress controller's are never the key; off k8s nothing is trusted and the header holds the one entry its proxy wrote. Keyed by the first entry until 2026-11-15, which a client could choose behind the k8s ingress) and runs before authentication; calls from inside the platform (no `X-Forwarded-For`) and health/ready/livez probes are not limited. Buckets are in memory per process. Enforced 2026-11-08 in the five data services, 2026-11-09 in the rest; until then the limiter was configured but never applied. The 2026-11-08 cut scoped a budget per URL path (slowapi's default), so distinct paths each started a fresh budget; scoped per service since 2026-11-09. |
| C4 | Default API key accepted in production | **Fixed** | Added `check_production_security()` to all service startups. Services refuse to start in `WIP_VARIANT=prod` if the well-known default key `dev_master_key_for_testing` is configured. |

### HIGH

| ID | Finding | Status | Fix |
|----|---------|--------|-----|
| H1 | API key hashing uses SHA-256 | **Fixed** | Migrated to bcrypt. `hash_api_key()` now generates bcrypt hashes. Legacy SHA-256 hashes are still accepted with a deprecation warning. `verify_api_key()` uses `bcrypt.checkpw()` (constant-time). |
| H2 | Hardcoded salt for API key hashing | **Fixed** | setup.sh generates per-deployment random salt (`openssl rand -hex 16`) in prod mode. Stored as `WIP_AUTH_API_KEY_HASH_SALT` in `.env`. Dev mode retains default salt. |
| H3 | API key comparison not timing-safe | **Fixed** | Bundled with H1. bcrypt.checkpw() is inherently constant-time. Legacy SHA-256 fallback uses `hmac.compare_digest()`. |
| H4 | Missing security headers | **Fixed** | setup.sh now generates security headers for ALL deployment modes (X-Content-Type-Options, X-Frame-Options, Referrer-Policy). Prod mode adds HSTS and CSP. |
| H5 | No file content-type validation | **Fixed** | Added content-type allowlist validation and blocked-extension check. Configurable via `WIP_ALLOWED_MIME_TYPES` env var. A name the file would be stored under that ends in a dangerous extension (.exe, .bat, .ps1, etc.) is rejected. The check judges the LAST extension only, so a dangerous extension in the middle of a name is not — that scope is recorded as accepted under Residual Risks. |
| H6 | MinIO console and NATS monitoring exposed | **Fixed** | Ports controlled by `WIP_MINIO_CONSOLE_PORT` and `WIP_NATS_MONITOR_PORT` env vars. setup.sh sets these to empty (disabled) in prod mode. production-check.sh validates. |
| H7 | Debug endpoints unauthenticated | **Fixed** | `/debug/timing`, `/debug/timing/reset`, `/debug/cache`, `/debug/cache/clear` now require API key authentication via `Depends(require_api_key)`. |

### MEDIUM

| ID | Finding | Status | Fix |
|----|---------|--------|-----|
| M1 | No JWT refresh token mechanism | **Accepted** | Deferred to UI improvement cycle. Current token lifetime is controlled by Dex configuration. Short-lived tokens (15 min) can be configured in Dex. |
| M2 | User groups sent as query parameters | **Fixed** | Groups now sent via `X-User-Groups` header. Registry endpoints updated to read from header (with query param fallback for backward compatibility). |
| M3 | Health check exposes exception details | **Fixed** | All service health checks now return generic error messages to clients. Full exception details logged server-side only. |
| M4 | MongoDB auth disabled by default | **Fixed** | Since 2026-10-18 (CASE-890) MongoDB runs with `--auth` on every wip-deploy target (compose, dev, k8s): the deployer generates one password per client, and each component or app that declares a `mongo_client` block connects as its own user with the privileges its manifest declares (`deployer/src/wip_deploy/config_gen/mongodb.py`). Before then: production-check.sh flagged MongoDB without auth in prod mode, and setup.sh `--prod` generated credentials. |
| M5 | API key last_used_at not persisted | **Fixed** | Added structured logging on every API key use (key name, owner, HTTP method, path). Enables log-based audit of key usage for rotation decisions. |
| M6 | No Kubernetes NetworkPolicy | **Fixed** | The k8s target renders a namespace-isolation NetworkPolicy bundle with every install (`_render_network_policies` in `deployer/src/wip_deploy/renderers/k8s.py`, CASE-238). It replaced the v1 `k8s/network-policies.yaml`, deleted with the `k8s/` tree. |
| M7 | MCP server has no authentication | **Fixed** | The network transports (streamable HTTP, SSE) refuse a request without an `X-API-Key`: from 2026-10-14 (CASE-857) it had to equal the server's own key; since 2026-10-30 (CASE-993) any key the Registry accepts is taken, and each tool call acts with that caller's key (`build_network_app` in `components/mcp-server/src/wip_mcp/server.py`). `MCP_ALLOW_UNAUTHENTICATED=1` turns the check off for local development and logs a warning at startup. `/health` stays unauthenticated. Stdio is local-only. |
| M8 | NATS message validation missing | **Fixed** | Ingest gateway now validates that messages are JSON dicts before processing. Non-dict messages are rejected with a warning log. |

### LOW

| ID | Finding | Status | Fix |
|----|---------|--------|-----|
| L1 | Permission cache race condition | **Fixed** | Replaced raw `dict` caches with `cachetools.TTLCache` (thread-safe, automatic expiry). Simplified cache code. |
| L2 | Filename not sanitised on upload | **Fixed** | Added `sanitize_filename()` in `file_validation.py`. Strips path separators, null bytes, control characters, and dangerous sequences. Applied in `file_service.py` before storage. |
| L3 | API keys stored in plaintext JSON files | **Mitigated** | API key provider now warns at startup if any key uses legacy SHA-256 hash. Bcrypt is the new default. |
| L4 | Debug logging can include SQL values | **Fixed** | SQL values in debug logs are now truncated to 100 chars per value. Prevents sensitive document content from appearing in logs. |
| L5 | No secrets rotation documentation | **Already existed** | `docs/security/key-rotation.md` covers API keys, database passwords, NATS tokens, Dex secrets, and TLS certificates. |
| L6 | K8s secrets in plaintext etcd | **Documented** | `docs/security/encryption-at-rest.md` covers etcd encryption requirements. |

---

## Residual Risks

| Risk | Severity | Mitigation | Notes |
|------|----------|------------|-------|
| JWT refresh tokens not implemented | Medium | Short-lived access tokens via Dex config | UI would benefit from silent refresh |
| MCP SSE transport lacks auth middleware | Medium | Warning on startup; typically local-only use | Depends on MCP library auth support |
| MongoDB auth optional in dev mode | Low | Dev is trusted local only; prod check enforces | By design for ease of development |
| No WAF or DDoS protection | Low | Per-client rate limit in the services (C3); Caddy itself renders no rate limit | Acceptable for Tier 1-2; Tier 3 needs external WAF |
| Filename blocklist judges the last extension only (H5, L2) | Low | The final suffix is what the OS picks a handler by, and the check looks at names and declared types, never bytes: a stored name ending `.pdf` or `.zip` does not run | So `invoice.exe.pdf` and `deploy.sh.zip` upload and download normally. The rule is stated at `document-store/services/file_validation.py` (`BLOCKED_EXTENSIONS`, `blocked_extension`) and enforced by `document-store/tests/test_case_1155_filenames.py`. Re-checked 2026-11-16 (CASE-1356) against the expectation raised with CASE-1155 that every extension in a name be judged: the project owner kept last-extension-only, so that expectation no longer stands. Judging every suffix would refuse ordinary names such as `backup.sh.tar.gz` or `my.js.notes.txt` without stopping anything from running. |

---

## Recommendations for Tier 2+ Deployments

1. **Always use `--prod` flag** with setup.sh to enable all security defaults
2. **Run production-check.sh** before exposing to the internet
3. **Enable Let's Encrypt** (`--email admin@example.com`) for proper TLS
4. **Rotate secrets** on the schedule in `docs/security/key-rotation.md`
5. **Monitor logs** for API key usage patterns and failed auth attempts
6. **Consider a reverse proxy** (Cloudflare, nginx) for DDoS protection at Tier 2+

---

## Tools and Verification

### Production Readiness Check

```bash
./scripts/security/production-check.sh   # retired — see the tooling note at the top
```

Validated, while it existed: CORS, rate limiting, upload limits, API key strength, MongoDB auth, MinIO/NATS port exposure, security headers, file permissions, TLS, and deployment variant. It no longer exists, so nothing in this list is checked by it any more. Rate limiting (C3) is covered only by the library's own test, `libs/wip-auth/tests/test_case_1160_rate_limit.py`, which mounts the limiter as the services do; no check runs against a deployed service.

### Security Dependencies

| Package | Purpose | Added in |
|---------|---------|----------|
| `bcrypt` | API key hashing (GPU-resistant) | wip-auth |
| `slowapi` | Rate limiting | wip-auth |
| `cachetools` | Thread-safe TTL caches | wip-auth |

---

## Files Modified

### wip-auth library
- `providers/api_key.py` — bcrypt hashing, timing-safe comparison, usage logging
- `permissions.py` — TTLCache, groups-in-header
- `config.py` — salt configuration
- `ratelimit.py` — **new** shared rate limit configuration
- `security.py` — **new** startup security checks
- `pyproject.toml` — added bcrypt, slowapi, cachetools

### Services
- All 4 service `main.py` files — CORS lockdown, rate limiting, startup security check
- `reporting-sync/main.py` — rate limiting, security check
- `document-store/api/files.py` — upload size limit, content-type validation
- `document-store/services/file_service.py` — filename sanitisation
- `document-store/services/file_validation.py` — **new** content-type + filename validation
- `document-store/main.py` — debug endpoint auth gating
- `registry/api/grants.py` — groups from header
- `reporting-sync/worker.py` — SQL log truncation
- `ingest-gateway/worker.py` — message validation
- `mcp-server/server.py` — SSE auth warning

### Infrastructure
- `docker-compose/modules/files.yml` — conditional MinIO console port
- `docker-compose/modules/nats.yml` — conditional monitoring port
- `scripts/setup.sh` — CORS hostname, security headers, salt generation, port control
- `scripts/security/production-check.sh` — expanded security checks
- `k8s/network-policies.yaml` — **new** pod-to-pod communication policies

### Documentation
- `reports/SECURITY-AUDIT.md` — **this report**
