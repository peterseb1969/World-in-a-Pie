<!-- card-sources: what this card condenses; checked by components/mcp-server/tests/test_card_drift.py
docs/technology-stack.md § 1. Required runtime stack sha256:eaa6ca2f51fac17b reviewed:ad15744b
docs/technology-stack.md § 2. Required @wip/* libraries sha256:d8caeb3ef776190d reviewed:ad15744b
docs/technology-stack.md § 4. Conventions sha256:44205ba4d4568a5e reviewed:ad15744b
docs/technology-stack.md § 5. Forbidden / discouraged choices sha256:4fb5f5515d60e95f reviewed:ad15744b
docs/ui-guidance.md sha256:8667dff0c17994c4 reviewed:ad15744b
docs/WIP_DevGuardrails.md § Guide 1: Gateway & Portal sha256:ae91ec8686757240 reviewed:ad15744b
docs/WIP_DevGuardrails.md § Guide 3: App Skeleton & Container Pattern sha256:3ed087b595b6d9c5 reviewed:ad15744b
docs/WIP_DevGuardrails.md § Guide 4: WIP Client Library sha256:4db7528c1f5d9baf reviewed:ad15744b
docs/WIP_DevGuardrails.md § Guide 5: Data Entry Patterns sha256:04c9ce1790376f59 reviewed:ad15744b
docs/WIP_DevGuardrails.md § Guide 6: Error Handling Guide sha256:58e9b613810e01d1 reviewed:ad15744b
docs/WIP_DevGuardrails.md § Guide 7: Testing Contract sha256:9ddb27948787b2f5 reviewed:ad15744b
docs/WIP_PoNIFs.md § 3. Document Identity — The Hash Decides sha256:03b27c013fe0718f reviewed:ad15744b
docs/WIP_PoNIFs.md § 4. Bulk First — 200 OK Always sha256:dca70c44c7c4e8b7 reviewed:3d947845
docs/WIP_PoNIFs.md § 8. `versioned: false` — Updates Overwrite In Place sha256:2642742202ae7174 reviewed:ad15744b
libs/wip-client/README.md § Critical Behaviors sha256:7ef80eadcbc9cf22 reviewed:3d947845
libs/wip-client/README.md § Configuration sha256:c4ea7f6642379e92 reviewed:ad15744b
libs/wip-client/README.md § Error Handling sha256:f514d8c098655e21 reviewed:ad15744b
libs/wip-client/README.md § resolveReference sha256:175d33666b0ca225 reviewed:ad15744b
libs/wip-client/README.md § BulkResponse Contract sha256:a6483aadeebf9614 reviewed:ad15744b
libs/wip-react/README.md § BulkResponse: Check results[], Not HTTP Status sha256:0f4de9841a1bbe34 reviewed:ad15744b
libs/wip-react/README.md § Provider Setup sha256:191827e685ff796c reviewed:ad15744b
libs/wip-react/README.md § `<WipFooter>` sha256:1c6f66eee7ae089d reviewed:ad15744b
libs/wip-react/README.md § Terminologies & Terms sha256:17e6228b45be5fba reviewed:ad15744b
libs/wip-react/README.md § Reporting sha256:d425f02fe68aee4f reviewed:ad15744b
libs/wip-react/README.md § Write Hooks (Mutations) sha256:efb19a7f87e6f2a5 reviewed:ad15744b
libs/wip-react/README.md § Specialized Hooks sha256:d64ab9a00eb51db6 reviewed:ad15744b
libs/wip-proxy/README.md § Usage sha256:0b45d9d6672efc23 reviewed:ad15744b
libs/wip-proxy/README.md § What It Does sha256:1b3c22f3dce7534d reviewed:ad15744b
libs/wip-proxy/README.md § Options sha256:ec8bc43a44d3795c reviewed:ad15744b
libs/wip-proxy/README.md § `appConfigHandler(entries)` sha256:c60c9137f636122f reviewed:ad15744b
docs/wip-deployable-app-contract.md § The contract sha256:b6976f2808bbb359 reviewed:bf4651ff
docs/wip-deployable-app-contract.md § Platform invariants you can rely on sha256:7e1e4f9b08ab74af reviewed:ad15744b
docs/playbooks/app-builder/build-app.md § Before Writing Any Code sha256:12651e78c90b76ce reviewed:ad15744b
docs/playbooks/app-builder/build-app.md § Steps sha256:f1350f43c1409a9b reviewed:ad15744b
docs/playbooks/app-builder/build-app.md § Reminders sha256:ec1b7843a250fcb3 reviewed:ad15744b
docs/playbooks/app-builder/bootstrap.md § Seed file structure sha256:be3f284d4597a937 reviewed:ad15744b
docs/playbooks/app-builder/bootstrap.md § Steps sha256:d569ffabb7d1e77c reviewed:ad15744b
scaffold/templates/claude-md/app.md § API Key sha256:ff18770e0da207ce reviewed:6697b6d7
scaffold/templates/claude-md/app.md § Client Libraries sha256:7e4f3149e5236809 reviewed:ad15744b
scaffold/templates/claude-md/app.md § Key Identity Concepts sha256:b0801e3a8a856a69 reviewed:ad15744b
scaffold/templates/claude-md/app.md § Namespace Bootstrap on Launch sha256:a6f77f27ed1693ed reviewed:ad15744b
scaffold/templates/claude-md/app.md § Dev Setup Gotchas sha256:1d82aeda34d74145 reviewed:ad15744b
-->
# WIP build card — Phase 4: writing the app

## Stack (pinned, v1)
- TypeScript ^5.8 · Vite ^6 · React ^19.1 · react-router-dom ^7 · `@tanstack/react-query` ^5 · Tailwind CSS ^3.4 (not 4) · lucide-react ^0.46+.
- `@wip/client` (typed REST), `@wip/react` (TanStack hooks), `@wip/proxy` (Express, injects the API key server-side).
- Install the vendored `./libs/wip-*.tgz` plus `@tanstack/react-query` (a peer dep you add).
- `package.json` refs stay relative (`file:libs/wip-<lib>-<version>.tgz`), never a home-dir path; never hand-edit or re-pack a tarball.
- Router basename is always `import.meta.env.BASE_URL`, never hardcoded.

## Forbidden
- Extra state stores (Redux, Zustand, Jotai…): server state = TanStack Query, local = `useState`, global UI = Context.
- Other CSS frameworks (Bootstrap CSS, Bulma, Foundation) and CSS-in-JS runtimes (styled-components, emotion).
- Client-side search indexes (Fuse.js, Lunr, FlexSearch).
- `axios`/raw `fetch` to WIP services — all WIP access goes through `@wip/client`.
- Local storage for runtime data — all runtime data goes through WIP.
- Dark mode, inline hex colours, `framer-motion`, your own auth/login UI.

## Providers
```tsx
<QueryClientProvider client={queryClient}>
  <WipProvider client={createWipClient({ baseUrl: `${import.meta.env.BASE_URL}wip` })}>
    <BrowserRouter basename={import.meta.env.BASE_URL}><App /></BrowserRouter>
  </WipProvider>
</QueryClientProvider>
```
- `QueryClientProvider` outermost, `WipProvider` inside. Both are required; `useWipClient()` throws outside `WipProvider`.
- Create the client once at the root. Behind the proxy pass **no `auth`**: the proxy injects the key.

## `baseUrl` rules
- Browser, behind your `@wip/proxy` mount: `` `${import.meta.env.BASE_URL}wip` `` (apps are served at `/`, so that is `/wip`).
- Node (server, scripts): absolute URL only (`WIP_BASE_URL`); relative or empty throws.
- Every other client fetch (`/api/...`, `/server-api/...`) is prefixed with `import.meta.env.BASE_URL`.
- Per-deployment values (e.g. namespace) come from `GET /api/app-config` at boot, never `VITE_*`; no API key in any `VITE_*` var.

## App origins (`https://<label>.<host>/`)
- Served at the origin's root, no base path. A browser call to WIP's origin has no session there: it fails.
- Keep `WipProvider` (`@wip/react` >= 0.26.0): it renews the session. With `appSession={false}` call `useAppSessionRenewal` yourself; `onSessionLost` runs before its reload.
- `/auth/logout`, `/auth/userinfo`: relative links.

## Proxy (server)
```ts
router.use('/wip', wipProxy({
  baseUrl: process.env.WIP_BASE_URL!,
  apiKey: process.env.WIP_API_KEY,
  apiKeyFile: process.env.WIP_API_KEY_FILE,
  defaultNamespace: process.env.WIP_NAMESPACE,
  onMissingKey: 'unavailable',
}))
router.use(express.json())   // body parsers AFTER the proxy
```
- The proxy streams the raw body: a parser before it (`express.json()`) drains it and the call stalls. Mount it above every parser, app-level included.
- Deployed, the app's own key comes as `WIP_API_KEY`; run locally, `.env`'s `WIP_API_KEY_FILE` wins. Once the app is installed, a scaffold re-run repoints it at `app-<name>-api-key` (by hand when `metadata.name` is not the slug).
- `onMissingKey: 'unavailable'`: no key → `/wip` answers 503 instead of the app dying on start.
- Key set or rotated while running: `getApiKey: keyFromFile(path)` (or `() => key`) replaces `apiKey`/`apiKeyFile`.
- `defaultNamespace` covers one endpoint only (`POST /documents/query`); pass `{ namespace }` on every other value-form read, or the search spans namespaces.
- File downloads: `GET <mount>/files/:fileId/content` through the proxy; storage URLs never reach the browser.

## TLS in dev
- WIP serves a self-signed cert, which Node `fetch` rejects. Put `NODE_TLS_REJECT_UNAUTHORIZED=0` in the `dev:server` script **only**, never in `start`/production.

## UI rules
- Tokens (`theme.extend.colors`): `primary` (#2B579A, `-light`, `-dark`), `accent`, `success`, `danger`, `surface`, `background`, `text`, `text-muted`. Use classes (`bg-primary`), never hex; add missing ones to `tailwind.config.js` (the query preset ships them). Font: Inter.
- Page: `<main className="mx-auto max-w-6xl px-4 py-6 sm:px-6 lg:px-8">`, `bg-background` page, `bg-surface` cards.
- Titles: h1 `text-2xl font-semibold tracking-tight`, h2 `text-xl`, h3/card `text-lg font-semibold`.
- Radius: `rounded-lg` cards/modals, `rounded-md` buttons/chips, `rounded-full` pills.
- Callouts: `rounded-lg border border-{c}/20 bg-{c}/5 p-4` + `text-{c}` heading. Other shapes: copy from ui-guidance.
- Buttons: primary `bg-primary text-white hover:bg-primary-light`; destructive `bg-danger`.
- Icons: lucide, `h-4 w-4` inline/button, `h-5 w-5` toolbar.
- A11y floor: visible focus ring `focus:outline-none focus:ring-2 focus:ring-primary/40`; `aria-label` on icon-only buttons; modals trap focus and close on Esc; never colour alone (add icon + text); touch targets ≥32px.
- Works at 375px wide.
- End the root layout with `<WipFooter />` from `@wip/react`: not sticky, no colour override, never hand-rolled.
- Charts: no standard yet; propose one before adding a library.

## Bootstrap gate (runtime, at app launch)
- Namespace missing → show an explicit bootstrap offer (the user confirms, or restores via console first). Never auto-bootstrap silently.
- Namespace exists → use it as-is: no schema reconciliation or merge.
- Exists but no `<NS_PREFIX>_BOOTSTRAP_RECORD` and **no documents** → `incomplete`: offer to resume. Has documents → `resume_blocked`: show namespace and doc count, offer nothing.
- The bootstrap writes the namespace-prefixed record (e.g. `KB_BOOTSTRAP_RECORD`) **last**.
- Build from `templates/bootstrap/*.template` (headers are the depth), then delete the dir.
- Seeds: `server/seed/terminologies/<VALUE>.json`, `server/seed/templates/<NN>_<VALUE>.json` (include the record template). Read from `SEED_DIR`, default `<cwd>/server/seed`.
- Namespace settings live in `wip-app.yaml` `spec.namespaces`, not seeds. Namespace `admin` creates a reserved namespace, re-registers views; `write` can't.
- No restore UI in the app; restore is console-initiated.

## DevGuardrails essentials (Guides 1–7)
- G1 Gateway: reach WIP only through Caddy routes (via your proxy), never service ports.
- G3 Skeleton: `<base>/api/health` must not depend on WIP being reachable (the app contract overrides Guide 3 here).
- G4 Client lib: single-item methods/hooks throw on item failure; bulk methods return `BulkResponse` (see PoNIF #4 below). Typed errors: `WipValidationError` (400/422), `WipNotFoundError`, `WipConflictError`, `WipAuthError` (401/403), `WipServerError`, `WipNetworkError`, `WipBulkItemError` (`errorCode`, `index`, `details`).
- G5 Data entry: forms via `useFormSchema(templateValue, { namespace })`; edit forms pass `version: doc.template_version` (term → `useTerms`, reference → `resolveReference(client, …)`, file → `useUploadFile`). Files: upload, then link its file ID now (an unlinked file is an orphan). Bulk import: preview, map columns → validate → create → report created/updated/failed per row.
- G6 Errors: 400/422 → inline field errors, keep form. 401 → "session expired", keep form. 403 → "not permitted", no re-login. 404 → message + back link. 5xx/network → persistent banner + retry button. Success toast ~3s. Only GETs retry (502/503/504, timeout, network error), never a write; a long reporting call (runQuery, readViewRows, the CSV exports, getIntegrityCheck) is not re-sent on a timeout or a dropped connection — narrow the work instead.
  The `useReportQuery`/`useIntegrityCheck` hooks don't retry either — pass `retry` to override.
- G7 Testing: data-layer tests vs live WIP in a test namespace (create, re-create → v2, bad term, bad reference, query, file round-trip). Vitest + Testing Library for components; Playwright for ≥1 create→view→update E2E. Done = all pass + health 200 + README.

## PoNIF #3 — identity (client consequences)
- `createDocument` is an upsert: same identity-field values under the same template = same `document_id`, new `version`. Read `is_new`/`version` from the result; don't assume "created".
- Don't check existence before writing or hash identities app-side; use the returned `document_id`. Identity is scoped to one template.
- Never put timestamps or per-run values in identity fields, or every write becomes a new document.
- Update = re-POST with full data, or `useUpdateDocument({ documentId, patch })` (JSON Merge Patch). PATCH on an identity-less template fails with `append_only`, so create a new doc instead. `versioned:false` templates stay at `version: 1`.
- Term/reference identity fields hash the resolved referent: aliases = one identity.

## PoNIF #4 — bulk-first, 200 OK always
- HTTP 200 ≠ success. Single-item calls/hooks throw `WipBulkItemError` (surfaced as `mutation.error`).
- Bulk calls/hooks (`createDocuments`, `useCreateDocuments`, `useUpdateDocuments`…) resolve normally even when items fail. Always loop `results[i].status === 'error'` and read `error`/`error_code`.
- Report both `succeeded` and `failed`; never infer success from the status code or the error count alone.
- Statuses: `created`, `updated`, `unchanged`, `skipped`, `deleted`, `error`; some endpoints add their own (`reactivated`, `deprecated`).

## When the card is not enough
- `docs/WIP_DevGuardrails.md`, `docs/technology-stack.md`, `docs/ui-guidance.md`, `docs/WIP_PoNIFs.md`, `libs/wip-{client,react,proxy}-README.md`.
