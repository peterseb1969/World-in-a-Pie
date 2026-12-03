# @wip/react

React hooks for WIP (World In a Pie) services, powered by TanStack Query v5. Wraps `@wip/client` with sensible stale times, automatic cache invalidation, and progress-tracked bulk imports.

## Critical Behaviors

### Mutations Auto-Invalidate Queries

Every mutation hook invalidates related query caches on success. Creating a document automatically refetches any `useDocuments()` queries. You rarely need to manually invalidate.

```tsx
const { data } = useDocuments({ template_id: 'TPL-001' })
const create = useCreateDocument()

// After this succeeds, useDocuments automatically refetches
create.mutate({ template_id: 'TPL-001', data: { name: 'Jane' } })
```

The invalidation is hierarchical — creating a term invalidates `wipKeys.terms.all` (all term queries) **and** `wipKeys.terminologies.detail(id)` (the parent terminology, since its term count changed).

### BulkResponse: Check results[], Not HTTP Status

WIP's bulk-first API always returns HTTP 200. Single-item mutation hooks (`useCreateDocument`, `useCreateTerminology`, etc.) resolve with a `BulkResultItem` — the underlying client throws `WipBulkItemError` if `status === "error"`, which TanStack Query surfaces via `mutation.error`.

Bulk mutation hooks (`useCreateDocuments`) resolve with a full `BulkResponse`. You **must** check `results[i].status` yourself:

```tsx
const createMany = useCreateDocuments()
createMany.mutate(items, {
  onSuccess: (response) => {
    // response.succeeded, response.failed
    const errors = response.results.filter(r => r.status === 'error')
    if (errors.length > 0) {
      // Handle partial failures — HTTP was still 200!
    }
  },
})
```

### Stale Times Are Tuned for WIP's Data Patterns

Documents change frequently (30s stale time). Terminologies and templates change rarely (5min). Files almost never change (10min). A download URL is cached for 1min; the URL itself is valid for the server's `expires_in` (default 1 hour). Override per-hook if needed:

```tsx
// Override stale time for a specific query
const { data } = useDocuments(params, { staleTime: 5_000 })  // 5 seconds
```

### Detail Queries Are Disabled When ID Is Falsy

Hooks like `useTerminology(id)`, `useDocument(id)`, etc. set `enabled: !!id`. They won't fire until you provide a real ID. This is safe for conditional rendering:

```tsx
const [selectedId, setSelectedId] = useState<string | null>(null)
const { data: doc } = useDocument(selectedId ?? '')  // no request until selectedId is set
```

---

## Quick Start

```tsx
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createWipClient } from '@wip/client'
import { WipProvider, useTerminologies, useCreateDocument } from '@wip/react'

const queryClient = new QueryClient()
const wipClient = createWipClient({
  baseUrl: '',  // In browser: uses window.location.origin (e.g. https://localhost:8443)
  auth: { type: 'api-key', key: 'dev_master_key_for_testing' },
})

function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <WipProvider client={wipClient}>
        <MyComponent />
      </WipProvider>
    </QueryClientProvider>
  )
}

function MyComponent() {
  const { data, isLoading, error } = useTerminologies({ status: 'active' })
  const createDoc = useCreateDocument()

  if (isLoading) return <div>Loading...</div>
  if (error) return <div>Error: {error.message}</div>

  return (
    <div>
      {data?.items.map(t => <div key={t.terminology_id}>{t.label}</div>)}
      <button
        disabled={createDoc.isPending}
        onClick={() => createDoc.mutate({
          template_id: 'TPL-1',
          data: { name: 'Test' },
        })}
      >
        Create Document
      </button>
    </div>
  )
}
```

## Installation

Requires three packages:

```json
{
  "dependencies": {
    "@wip/client": "file:../../libs/wip-client",
    "@wip/react": "file:../../libs/wip-react",
    "@tanstack/react-query": "^5.0.0",
    "react": "^18.0.0 || ^19.0.0"
  }
}
```

`@wip/client` and `@tanstack/react-query` are peer dependencies — you must install them alongside `@wip/react`.

## Provider Setup

Wrap your app with both `QueryClientProvider` (from TanStack) and `WipProvider` (from @wip/react). Order matters — `QueryClientProvider` must be the outer wrapper:

```tsx
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createWipClient } from '@wip/client'
import { WipProvider } from '@wip/react'

const queryClient = new QueryClient()
const wipClient = createWipClient({
  baseUrl: '',  // In browser: uses window.location.origin (e.g. https://localhost:8443)
  auth: { type: 'api-key', key: 'dev_master_key_for_testing' },
})

function Root() {
  return (
    <QueryClientProvider client={queryClient}>
      <WipProvider client={wipClient}>
        <App />
      </WipProvider>
    </QueryClientProvider>
  )
}
```

Access the WIP client directly from any component:

```tsx
import { useWipClient } from '@wip/react'

function MyComponent() {
  const client = useWipClient()  // throws if used outside WipProvider
  // Use client.defStore, client.templates, etc. directly
}
```

### App origins: the session renews itself

WIP serves each app at the root of its own origin (`https://<app>.<host>/`),
and the app holds a short-lived
session for that origin, handed over by the auth gateway. A page load renews
it invisibly, but a background `fetch` cannot follow the gateway's redirect,
so `WipProvider` keeps the session fresh while the app is open: it calls
`useAppSessionRenewal`, which loads `/auth/renew` in a hidden iframe every few
minutes (and when a hidden tab becomes visible again) and listens for the
gateway's answer.

- Where the page is not on an app origin (bare local dev without the
  gateway), it finds none after the first check and stops.
- When the WIP login has ended (logout, or expiry), the page reloads, which
  signs in again. Pass `onSessionLost` to do something else first, such as
  saving a draft. If the first renewal after that reload fails too, the
  default does not reload again and warns once in the console: the renewal
  cannot reach WIP's login at all, which happens when WIP's origin and the
  app's are different sites (a hostname without a dot, such as `localhost`;
  the deployer refuses app origins there).
- When nothing answers (a dev server without the gateway), it tries again
  later and never reloads.

```tsx
<WipProvider client={wipClient} appSession={{ onSessionLost: () => saveDraftThenReload() }}>
  {children}
</WipProvider>

// Turn it off (and call useAppSessionRenewal yourself, or not at all):
<WipProvider client={wipClient} appSession={false}>…</WipProvider>
```

The app's own requests must stay on its origin (every URL under its base path,
as the app contract requires); nothing else is needed.

---

## Components

### `<WipFooter>`

Brand-attribution footer. Drop into any WIP app's root layout to render a small "Built on WIP" mark with the embedded logo.

```tsx
import { WipFooter } from '@wip/react'

function App() {
  return (
    <>
      {/* ...your app... */}
      <WipFooter />                       {/* "Built on WIP" */}
      <WipFooter appName="ClinTrial" />   {/* "ClinTrial · Built on WIP" */}
    </>
  )
}
```

| Prop | Type | Default | Purpose |
|---|---|---|---|
| `appName` | `string` | `undefined` | Prepends `<appName> · ` to the attribution text. |
| `className` | `string` | `undefined` | Layout-only override merged onto the wrapper `<footer>`. |
| `variant` | `'compact' \| 'full'` | `'compact'` | v1 ships `compact` only. `full` reserved for v1.5. |
| `style` | `CSSProperties` | `undefined` | Optional inline style override. |
| `buildStamp` | `string` | `undefined` | Build timestamp baked at image-build time (e.g. `import.meta.env.VITE_BUILD_STAMP`). Renders as a muted suffix so an operator can see which build is running. Omit or leave the `'dev'` sentinel to hide. |
| `buildSha` | `string` | `undefined` | Short git SHA of the build (e.g. `import.meta.env.VITE_BUILD_SHA`). Rendered alongside `buildStamp` when set. |

The logo embeds as a base64 data URL (~12 KB) inside the component — no asset copy needed in your app's `public/`.

---

## Read Hooks

All read hooks return TanStack Query's `UseQueryResult<T>` with `data`, `isLoading`, `error`, `refetch`, etc. Every hook accepts an optional final parameter to override TanStack Query options (staleTime, refetchInterval, etc.).

### Terminologies & Terms

| Hook | Returns | Stale Time | Enabled |
|------|---------|-----------|---------|
| `useTerminologies(params?)` | `TerminologyListResponse` | 5min | always |
| `useTerminology(id, { namespace? })` | `Terminology` | 5min | when `id` is truthy |
| `useTerms(terminologyId, params?)` (params take `namespace`) | `TermListResponse` | 5min | when `terminologyId` is truthy |
| `useTerm(id, { namespace?, terminology? })` | `Term` | 5min | when `id` is truthy |

`namespace` scopes a value-form identifier for a key that can see several
namespaces; a single-namespace key's namespace is derived by the server, and a
UUID needs none.

```tsx
// List terminologies with pagination
const { data } = useTerminologies({ status: 'active', page: 1, page_size: 25 })
// data.items, data.total, data.pages

// Get single terminology
const { data: terminology } = useTerminology('COUNTRY')

// List terms under a terminology with search
const { data: terms } = useTerms('COUNTRY', { search: 'united', page: 1 })

// Get single term: a UUID, 'ns:terminology:value', or the raw value with
// `terminology` set. The 2-part 'COUNTRY:United States' shorthand is refused (422).
const { data: term } = useTerm('wip:COUNTRY:United States')
const { data: same } = useTerm('United States', { terminology: 'COUNTRY' })
```

### Templates

| Hook | Returns | Stale Time | Enabled |
|------|---------|-----------|---------|
| `useTemplates(params?)` | `TemplateListResponse` | 5min | always |
| `useTemplate(id, { namespace? })` | `Template` | 5min | when `id` is truthy |
| `useTemplateByValue(value, { namespace? })` | `Template` | 5min | when `value` is truthy |

```tsx
// List all active templates (latest versions only)
const { data } = useTemplates({ latest_only: true, status: 'active' })

// Get by ID
const { data: template } = useTemplate('PATIENT_RECORD')

// Get by value code (e.g., 'PATIENT_RECORD') in a given namespace
const { data: template } = useTemplateByValue('PATIENT_RECORD', { namespace: 'clinic' })
```

**A template value is unique only within a namespace.** Pass `namespace` whenever your key can see more than one namespace (an admin or multi-namespace key): without it the lookup searches every namespace the key can read and returns the highest-numbered version among them; between namespaces whose highest versions are equal, which one you get is not defined. A scoped lookup does not fall back to the `wip` namespace. With a single-namespace key, omit it; the server derives it. The namespace is part of the query key, so lookups in different namespaces never share a cache entry.

### Documents

| Hook | Returns | Stale Time | Enabled |
|------|---------|-----------|---------|
| `useDocuments(params?)` | `DocumentListResponse` | 30s | always |
| `useDocument(id, { version?, namespace? })` | `Document` | 30s | when `id` is truthy |
| `useQueryDocuments(query, { namespace? })` | `DocumentListResponse` | 30s | unless `query.template_id` is present and empty |
| `useDocumentVersions(id, { namespace? })` | `DocumentVersionResponse` | 30s | when `id` is truthy |
| `useTableView(templateId, params?)` | `TableViewResponse` | 30s | when `templateId` is truthy |
| `useDocumentRelationships(id, params?)` | `DocumentListResponse` | 30s | when `id` is truthy |
| `useTraverseDocuments(id, params?)` | `DocumentTraverseResponse` | 30s | when `id` is truthy |

```tsx
// List documents for a template
const { data } = useDocuments({ template_id: 'PATIENT_RECORD', status: 'active' })

// Get single document
const { data: doc } = useDocument('my-document-id')

// Complex query with filters
const { data } = useQueryDocuments({
  template_id: 'PATIENT_RECORD',
  filters: [
    { field: 'data.country', operator: 'eq', value: 'US' },
    { field: 'data.age', operator: 'gte', value: 18 },
  ],
  sort_by: 'created_at',
  sort_order: 'desc',
})

// Document version history
const { data: versions } = useDocumentVersions('my-document-id')
```

### Files

| Hook | Returns | Stale Time | Enabled |
|------|---------|-----------|---------|
| `useFiles(params?)` | `FileListResponse` | 10min | always |
| `useFile(id)` | `FileEntity` | 10min | when `id` is truthy |
| `useDownloadUrl(id)` | `FileDownloadResponse` | 1min | when `id` is truthy |

```tsx
const { data: files } = useFiles({ status: 'active' })
const { data: file } = useFile('FILE-001')

// Download URL has short stale time because URLs expire
const { data } = useDownloadUrl('FILE-001')
// data.download_url — use within its validity window
```

### Registry & Namespaces

| Hook | Returns | Stale Time | Enabled |
|------|---------|-----------|---------|
| `useNamespaces()` | `Namespace[]` | 5min | always |
| `useRegistrySearch(params)` | `RegistrySearchResponse` | 5min | when `params.q` is truthy |

```tsx
const { data: namespaces } = useNamespaces()

const { data: results } = useRegistrySearch({
  q: 'patient',
  namespaces: ['wip'],
  entity_types: ['documents'],
})
```

### Reporting

| Hook | Returns | Stale Time | Enabled |
|------|---------|-----------|---------|
| `useIntegrityCheck(params?)` | `IntegrityCheckResult` | 1min | always |
| `useActivity(params?)` | `ActivityResponse` | 1min | always |
| `useReportQuery(sql, params?)` | `ReportQueryResult` | 10s | always — at most `maxRows` rows (server default 1000); `truncated` says when rows were cut |
| `useSyncStatus()` | `SyncStatus` | 1min | always |
| `useBatchJobs()` | `BatchSyncJob[]` | 0 (live) | always |
| `useBatchJob(jobId)` | `BatchSyncJob` | 0 (live) | when `jobId` is truthy |

`useIntegrityCheck` and `useReportQuery` default to `retry: false`: the server keeps running a scan or a query after the client stopped waiting, so one call that did not answer is not re-issued three more times. Pass `retry` to ask for the query layer's retries anyway.

```tsx
const { data: integrity } = useIntegrityCheck({ check_term_refs: true })
// integrity.status: 'healthy' | 'warning' | 'error'
// integrity.issues: [{ type, severity, entity_id, message }]

const { data: activity } = useActivity({ types: 'document,template', limit: 20 })
// activity.activities: [{ type, action, entity_id, timestamp, user }]
```

---

## Write Hooks (Mutations)

All mutations return TanStack Query's `UseMutationResult` with `mutate`, `mutateAsync`, `isPending`, `error`, `data`, etc. Every hook accepts an optional parameter to override TanStack Query mutation options (`onSuccess`, `onError`, `onSettled`, etc.).

The tables below list every exported mutation hook and the query keys each one
invalidates on success (`useDeleteNamespace` and `useBulkImport` invalidate on
settle, failure included). Rows are grouped by resource. (`useBulkImport` is a
mutation too, documented under [Specialized Hooks](#usebulkimport).)

**Terminologies & Terms**

| Hook | Input | Returns | Invalidates |
|------|-------|---------|-------------|
| `useCreateTerminology()` | `CreateTerminologyRequest` | `BulkResultItem` | `terminologies.all` + `registry.all` (active) |
| `useUpdateTerminology()` | `{ id, data }` | `BulkResultItem` | `terminologies.all` + `registry.all` (active) |
| `useDeleteTerminology()` | `string` | `BulkResultItem` | `terminologies.all` + `registry.all` (active) |
| `useCreateTerm(terminologyId, namespace)` | `CreateTermRequest` | `BulkResultItem` | `terms.all` + `terminologies.detail` + `registry.all` (active) |
| `useUpdateTerm()` | `{ termId, data }` | `BulkResultItem` | `terms.all` |
| `useDeprecateTerm()` | `{ termId, data }` | `BulkResultItem` | `terms.all` + `registry.all` (active) |
| `useDeleteTerm(terminologyId)` | `string` | `BulkResultItem` | `terms.all` + `terminologies.detail` + `registry.all` (active) |
| `useCreateTermRelations()` | `{ items, namespace }` | `BulkResponse` | `terms.all` |
| `useDeleteTermRelations()` | `{ items, namespace }` | `BulkResponse` | `terms.all` |

**Templates**

| Hook | Input | Returns | Invalidates |
|------|-------|---------|-------------|
| `useCreateTemplate()` | `CreateTemplateRequest` | `BulkResultItem` | `templates.all` + `registry.all` (active) |
| `useUpdateTemplate()` | `{ id, data }` | `BulkResultItem` | `templates.all` |
| `useDeleteTemplate()` | `{ id, updatedBy?, version?, force?, hardDelete? }` | `BulkResultItem` | `templates.all` + `registry.all` (active) |
| `useActivateTemplate()` | `{ id, namespace, dry_run? }` | `ActivateTemplateResponse` | `templates.all` + `registry.all` (active); nothing on a dry run |
| `useReactivateTemplate()` | `{ id, version, namespace }` | `Template` | `templates.all` + `registry.all` (active) |
| `useAddEdgeTypeEndpoints()` | `{ id, namespace, addSourceTemplates?, addTargetTemplates? }` | `Template` | `templates.all` |

**Documents**

| Hook | Input | Returns | Invalidates |
|------|-------|---------|-------------|
| `useCreateDocument()` | `CreateDocumentRequest` | `BulkResultItem` | `documents.all` + file lists/details + `registry.all` (active) |
| `useCreateDocuments()` | `CreateDocumentRequest[]` | `BulkResponse` | `documents.all` + file lists/details + `registry.all` (active) |
| `useUpdateDocument()` | `{ documentId, patch, ifMatch?, metadataPatch? }` | `BulkResultItem` | `documents.all` + `documents.detail` + `documents.versions` + file lists/details |
| `useUpdateDocuments()` | `PatchDocumentRequest[]` | `BulkResponse` | `documents.all` + file lists/details |
| `useDeleteDocument()` | `{ id, updatedBy? }` | `BulkResultItem` | `documents.all` + file lists/details + `registry.all` (active) |

**Files**

| Hook | Input | Returns | Invalidates |
|------|-------|---------|-------------|
| `useUploadFile()` | `{ file, filename?, metadata?, namespace }` (`namespace` is required: the service refuses an upload without one) | `FileEntity` | `files.all` + `registry.all` (active) |
| `useUpdateFileMetadata()` | `{ fileId, data }` | `BulkResultItem` | `files.all` |
| `useDeleteFile()` | `string`, or `{ fileId, namespace?, force? }` (`force` deletes a file documents still reference) | `BulkResultItem` | `files.all` + `registry.all` (active) |
| `useDeleteFiles()` | `string[]`, or `{ fileIds, namespace?, force? }` | `BulkResponse` | `files.all` + `registry.all` (active) |
| `useHardDeleteFile()` | `string` | `void` | `files.all` + `registry.all` (active) |

**Namespaces & Registry**

| Hook | Input | Returns | Invalidates |
|------|-------|---------|-------------|
| `useCreateNamespace()` | `CreateNamespaceRequest` | `Namespace` | `registry.all` |
| `useUpdateNamespace()` | `{ prefix, data }` | `Namespace` | `registry.all` |
| `useArchiveNamespace()` | `{ prefix, archivedBy? }` | `Namespace` | `registry.all` |
| `useRestoreNamespace()` | `{ prefix, restoredBy? }` | `Namespace` | `registry.all` |
| `useDeleteNamespace()` | `{ prefix, deletedBy?, force? }` | `NamespaceDeletionResult` — `status` is `in_progress` while a step is deferred; only `completed` / `completed_with_warnings` mean done | `wipKeys.all` (every cache: the namespace's entities go with it), on settle |
| `useAddSynonym()` | `AddSynonymRequest` | `SynonymResult` (`added` / `already_exists`; any refusal is a `WipBulkItemError`) | `registry.all` |
| `useRemoveSynonym()` | `RemoveSynonymRequest` | `SynonymResult` (`removed`; any refusal is a `WipBulkItemError`) | `registry.all` |
| `useMergeEntries()` | `MergeRequest` | `MergeResult` (`merged`; any refusal is a `WipBulkItemError`) | `registry.all` |
| `useDeactivateEntry()` | `{ entryId, updatedBy? }` | `DeactivateEntryResult` (`deactivated` / `deleted`; the entry stops resolving). Needs a privileged key (wip-admins or wip-services) | `registry.all` |

**Reporting & Sync**

| Hook | Input | Returns | Invalidates |
|------|-------|---------|-------------|
| `useTriggerBatchSyncAll()` | `BatchSyncAllVars` (`force?`, `page_size?`, `namespace?` — required with `force`) | `BatchSyncResponse[]` | `reporting.batchJobs` |
| `useTriggerBatchSync()` | `BatchSyncVars` (`template_value`, `force?`, `page_size?`, `namespace?` — required with `force`) | `BatchSyncResponse` | `reporting.batchJobs` |
| `useTriggerTerminologySync()` | `EntitySyncVars` | `BatchEntitySyncResult` | — (backend sync; no local cache) |
| `useTriggerTermSync()` | `EntitySyncVars` | `BatchEntitySyncResult` | — (backend sync; no local cache) |
| `useTriggerTermRelationSync()` | `EntitySyncVars` | `BatchEntitySyncResult` | — (backend sync; no local cache) |
| `useCancelBatchJob()` | `string` | `BatchJobCancelResult` | `reporting.batchJob` + `reporting.batchJobs` |
| `useClearCompletedJobs()` | `void` | `BatchJobsCleared` | `reporting.batchJobs` |

**Maintenance**

The pass is per-namespace, needs admin on it, and defaults to a dry run on the server. It invalidates only after an applied pass (`dry_run: false`).

| Hook | Input | Returns | Invalidates |
|------|-------|---------|-------------|
| `useRehashIdentities()` | `RehashIdentitiesRequest` (`namespace`, `dry_run?`, `template_values?`) | `RehashIdentitiesResponse` | `documents.all` + `registry.all` (applied pass only) |

### Single-Item Mutations

```tsx
const createTerminology = useCreateTerminology()

// Fire-and-forget
createTerminology.mutate({ value: 'GENDER', label: 'Gender' })

// With callbacks
createTerminology.mutate(
  { value: 'GENDER', label: 'Gender' },
  {
    onSuccess: (result) => {
      console.log('Created:', result.id, result.status)
    },
    onError: (error) => {
      // WipBulkItemError if the item failed
      console.error('Failed:', error.message)
    },
  },
)

// Async/await
const result = await createTerminology.mutateAsync({ value: 'GENDER', label: 'Gender' })
```

### Bulk Mutations

```tsx
const createDocs = useCreateDocuments()

createDocs.mutate(
  [
    { template_id: 'TPL-1', data: { name: 'Alice' } },
    { template_id: 'TPL-1', data: { name: 'Bob' } },
  ],
  {
    onSuccess: (response) => {
      console.log(`${response.succeeded}/${response.total} succeeded`)
      // Check for partial failures
      const errors = response.results.filter(r => r.status === 'error')
      if (errors.length > 0) {
        console.warn('Some items failed:', errors)
      }
    },
  },
)
```

### File Upload

```tsx
const upload = useUploadFile()

const handleUpload = (file: File) => {
  upload.mutate({
    file,
    filename: file.name,
    namespace: 'clinic',
    metadata: {
      description: 'Patient scan',
      tags: ['radiology'],
      category: 'imaging',
    },
  })
}

// upload.isPending — show spinner
// upload.data — FileEntity on success
// namespace is required — the service refuses an upload that names none
```

### Delete

```tsx
const deleteDoc = useDeleteDocument()

deleteDoc.mutate(
  { id: 'my-document-id', updatedBy: 'user@example.com' },
  {
    onSuccess: () => {
      // Documents list auto-refetches via cache invalidation
      navigate('/documents')
    },
  },
)
```

---

## Specialized Hooks

### useFormSchema

Fetches a template by value and converts it to framework-agnostic form field descriptors. Combines `getTemplateByValue()` + `templateToFormSchema()` from @wip/client in a single hook.

```tsx
import { useFormSchema } from '@wip/react'

function PatientForm() {
  // Pass `namespace` when your key can see more than one (see useTemplateByValue)
  const { data: fields, isLoading } = useFormSchema('PATIENT_RECORD', { namespace: 'clinic' })

  if (isLoading || !fields) return <div>Loading form...</div>

  return (
    <form>
      {fields.map(field => (
        <div key={field.name}>
          <label>
            {field.label}
            {field.required && ' *'}
            {field.isIdentity && ' (ID)'}
          </label>
          {field.inputType === 'text' && <input type="text" name={field.name} />}
          {field.inputType === 'number' && <input type="number" name={field.name} />}
          {field.inputType === 'checkbox' && <input type="checkbox" name={field.name} />}
          {field.inputType === 'select' && (
            // field.terminologyCode tells you which terminology to load
            <TermSelect terminologyCode={field.terminologyCode!} name={field.name} />
          )}
          {field.inputType === 'file' && (
            // field.fileConfig.allowedTypes, .maxSizeMb, .multiple
            <FileInput config={field.fileConfig!} name={field.name} />
          )}
        </div>
      ))}
    </form>
  )
}
```

**FormField properties:** `name`, `label`, `inputType` (text/number/integer/checkbox/date/datetime/select/search/file/group/list), `required`, `defaultValue`, `isIdentity`, `terminologyCode`, `referenceType`, `targetTemplates`, `targetTerminologies`, `fileConfig`, `validation` (pattern, minLength, maxLength, minimum, maximum, enum), `semanticType`, `arrayItemType`. A group field (`inputType: 'group'`, an `object` field) carries no subfields: they live in the template it references (`template_ref`), which the converter does not load.

- **Stale time:** 5min (template stale time)
- **Enabled:** only when `templateValue` is truthy
- **Options:** `namespace?`, `version?` plus the usual query options. Without `version` the schema is the latest version; a form that edits an existing document passes its `template_version`, since the update is validated against the version the document is pinned to
- **Query key:** `[...wipKeys.templates.byValue(value, namespace), 'form-schema', version ?? 'latest']`

### useBulkImport

Progress-tracked batch import with configurable batch size. Wraps `bulkImport()` from @wip/client in a mutation hook.

```tsx
import { useBulkImport, useWipClient } from '@wip/react'

function ImportTerms({ terminologyId }: { terminologyId: string }) {
  const client = useWipClient()

  const { mutate, isPending, progress, error, data } = useBulkImport({
    writeFn: (batch) => client.defStore.createTerms(terminologyId, batch),
    batchSize: 100,
    continueOnError: true,
    invalidateKeys: wipKeys.terms.all,  // what to refetch on completion
  })

  const handleImport = (terms: CreateTermRequest[]) => {
    mutate(terms)  // auto-batched internally
  }

  return (
    <div>
      <button onClick={() => handleImport(myTerms)} disabled={isPending}>
        Import {myTerms.length} terms
      </button>

      {progress && (
        <div>
          {progress.processed}/{progress.total}
          ({progress.succeeded} ok, {progress.failed} errors)
        </div>
      )}

      {data && (
        <div>
          Done: {data.succeeded}/{data.total} imported
          {data.failed > 0 && ` — ${data.failed} failed`}
          {data.rejected.length > 0 && ` (${data.rejected.length} batch requests failed)`}
        </div>
      )}
    </div>
  )
}
```

**Options:**
- `writeFn: (batch: T[]) => Promise<BulkResponse>` — the API call for each batch
- `batchSize?: number` — items per batch (default: 100)
- `continueOnError?: boolean` — keep processing batches after items fail (default: true). A batch whose request fails counts all its items as failed and is listed in `rejected`; it stops the run only when `continueOnError` is false. Either way the mutation settles as a success: read `data.failed` and `data.rejected`, not `isError`, to see what did not land
- `invalidateKeys?: readonly unknown[]` — query keys to invalidate when the run settles, failure included: batches written before a failure stay written (default: `wipKeys.all`)

**Returns** (extends `UseMutationResult`):
- `progress: BulkImportProgress | null` — live progress: `{ processed, total, succeeded, failed, rejected }`, where `rejected` lists each batch whose request failed (`{ offset, size, error }`)
- `reset()` — clear progress and mutation state

Progress is cleared automatically 2 seconds after completion.

---

## Cache Strategy

### Query Key Factory

All query keys are structured hierarchically via `wipKeys`. Use them for manual cache operations:

```tsx
import { wipKeys } from '@wip/react'
import { useQueryClient } from '@tanstack/react-query'

function RefreshButton() {
  const queryClient = useQueryClient()

  return (
    <button onClick={() => {
      // Invalidate all document queries (lists, details, versions, table views)
      queryClient.invalidateQueries({ queryKey: wipKeys.documents.all })
    }}>
      Refresh Documents
    </button>
  )
}
```

### Key Hierarchy

```
wipKeys.all                                    → ['wip']
wipKeys.terminologies.all                      → ['wip', 'terminologies']
wipKeys.terminologies.list(params?)            → ['wip', 'terminologies', 'list', params]
wipKeys.terminologies.detail(id)               → ['wip', 'terminologies', 'detail', id]
wipKeys.terms.all                              → ['wip', 'terms']
wipKeys.terms.list(terminologyId, params?)     → ['wip', 'terms', 'list', terminologyId, params]
wipKeys.terms.detail(id)                       → ['wip', 'terms', 'detail', id]
wipKeys.templates.all                          → ['wip', 'templates']
wipKeys.templates.list(params?)                → ['wip', 'templates', 'list', params]
wipKeys.templates.detail(id)                   → ['wip', 'templates', 'detail', id]
wipKeys.templates.byValue(value, namespace?)   → ['wip', 'templates', 'by-value', value, namespace ?? null]
wipKeys.documents.all                          → ['wip', 'documents']
wipKeys.documents.list(params?)                → ['wip', 'documents', 'list', params]
wipKeys.documents.detail(id)                   → ['wip', 'documents', 'detail', id]
wipKeys.documents.versions(id)                 → ['wip', 'documents', 'versions', id]
wipKeys.documents.tableView(templateId, params?) → ['wip', 'documents', 'table', templateId, params]
wipKeys.documents.relationships(id, params?)   → ['wip', 'documents', 'relationships', id, params]
wipKeys.documents.traverse(id, params?)        → ['wip', 'documents', 'traverse', id, params]
wipKeys.files.all                              → ['wip', 'files']
wipKeys.files.list(params?)                    → ['wip', 'files', 'list', params]
wipKeys.files.detail(id)                       → ['wip', 'files', 'detail', id]
wipKeys.files.downloadUrl(id)                  → ['wip', 'files', 'download-url', id]
wipKeys.registry.all                           → ['wip', 'registry']
wipKeys.registry.namespaces()                  → ['wip', 'registry', 'namespaces']
wipKeys.registry.namespace(prefix)             → ['wip', 'registry', 'namespaces', prefix]
wipKeys.registry.entries(params?)              → ['wip', 'registry', 'entries', params]
wipKeys.registry.entry(id)                     → ['wip', 'registry', 'entries', id]
wipKeys.registry.search(params?)               → ['wip', 'registry', 'search', params]
wipKeys.reporting.all                          → ['wip', 'reporting']
wipKeys.reporting.integrity(params?)           → ['wip', 'reporting', 'integrity', params]
wipKeys.reporting.activity(params?)            → ['wip', 'reporting', 'activity', params]
wipKeys.reporting.search(params?)              → ['wip', 'reporting', 'search', params]
wipKeys.reporting.query(sql, params?, namespace?) → ['wip', 'reporting', 'query', sql, params, namespace]
wipKeys.reporting.syncStatus()                 → ['wip', 'reporting', 'sync-status']
wipKeys.reporting.batchJobs()                  → ['wip', 'reporting', 'batch-jobs']
wipKeys.reporting.batchJob(jobId)              → ['wip', 'reporting', 'batch-jobs', jobId]
```

Invalidating a parent key cascades to all children. For example, `queryClient.invalidateQueries({ queryKey: wipKeys.templates.all })` invalidates every template list, detail, and byValue query.

### Stale Time Defaults

| Domain | Stale Time | Rationale |
|--------|-----------|-----------|
| Terminologies | 5 min | Change infrequently after initial setup |
| Terms | 5 min | Change infrequently after initial import |
| Templates | 5 min | Structural changes are rare |
| Documents | 30 sec | Actively edited, need fresh data |
| Files | 10 min | Rarely change after upload |
| Download URLs | 1 min | Pre-signed object-storage URLs are time-limited |
| Registry | 5 min | Namespace config rarely changes |
| Reporting | 1 min | Activity/integrity data should be recent |

Override on any hook:

```tsx
const { data } = useDocuments(params, { staleTime: 5_000 })       // 5 seconds
const { data } = useTemplates(params, { staleTime: Infinity })     // never refetch
const { data } = useActivity(params, { refetchInterval: 10_000 }) // poll every 10s
```

### Mutation Auto-Invalidation Map

| Mutation | Invalidates |
|----------|-------------|
| `useCreateTerminology` | `wipKeys.terminologies.all` + `wipKeys.registry.all` (active) |
| `useCreateTerm(terminologyId, namespace)` | `wipKeys.terms.all` + `wipKeys.terminologies.detail(terminologyId)` + `wipKeys.registry.all` (active) |
| `useCreateTemplate` | `wipKeys.templates.all` + `wipKeys.registry.all` (active) |
| `useCreateDocument` | `wipKeys.documents.all` + file lists and details + `wipKeys.registry.all` (active) |
| `useCreateDocuments` | `wipKeys.documents.all` + file lists and details + `wipKeys.registry.all` (active) |
| `useUploadFile` | `wipKeys.files.all` + `wipKeys.registry.all` (active) |
| `useUpdateDocument`, `useUpdateDocuments` | `wipKeys.documents.all` + file lists and details |
| `useDeleteDocument` | `wipKeys.documents.all` + file lists and details + `wipKeys.registry.all` (active) |

This map shows the common cases; the tables under [Write Hooks](#write-hooks-mutations)
list every hook. A document write moves the reference count and status of the
files it references, so file lists and details refetch (download URLs do not).
Registry searches on screen refetch after any hook that changes what the
Registry holds: a create (a new entry), a terminology rename (a new synonym), a
retirement (a delete, a deprecation, every template version deactivated
releases the entity's synonyms), a reactivation (claims them again) and a hard
delete (removes the entry). A dry run refetches nothing.

---

## Exports

```typescript
// Provider & client access
export { WipProvider, useWipClient, type WipProviderProps }

// Brand-attribution component
export { WipFooter, type WipFooterProps }

// Cache management
export { wipKeys, STALE_TIMES }

// Read hooks — Terminologies & Terms
export { useTerminologies, useTerminology }
export { useTerms, useTerm }

// Read hooks — Templates
export { useTemplates, useTemplate, useTemplateByValue }

// Read hooks — Documents
export { useDocuments, useDocument, useQueryDocuments, useDocumentVersions }

// Read hooks — Files
export { useFiles, useFile, useDownloadUrl }

// Read hooks — Registry & Reporting
export { useNamespaces, useRegistrySearch }
export { useIntegrityCheck, useActivity }

// Write hooks
export {
  useCreateTerminology, useCreateTerm,
  useCreateTemplate,
  useCreateDocument, useCreateDocuments,
  useUploadFile, useDeleteDocument,
}

// Specialized hooks
export { useFormSchema, useBulkImport }
```

All types come from `@wip/client` — import them directly:

```typescript
import type { Template, Document, BulkResponse } from '@wip/client'
```

---

## Common Patterns

### Template-Driven Document Form

```tsx
function DocumentForm({ templateValue }: { templateValue: string }) {
  const { data: fields } = useFormSchema(templateValue)
  const { data: template } = useTemplateByValue(templateValue)
  const createDoc = useCreateDocument()

  const handleSubmit = (formData: Record<string, unknown>) => {
    if (!template) return
    createDoc.mutate(
      { template_id: template.template_id, data: formData },
      {
        onSuccess: (result) => {
          console.log('Created:', result.id, 'version:', result.version)
        },
      },
    )
  }

  if (!fields) return <div>Loading...</div>
  return <DynamicForm fields={fields} onSubmit={handleSubmit} />
}
```

### Term Selector (Dropdown)

```tsx
function TermSelect({ terminologyId, value, onChange }: {
  terminologyId: string
  value: string
  onChange: (value: string) => void
}) {
  const { data } = useTerms(terminologyId, { status: 'active', page_size: 100 })

  return (
    <select value={value} onChange={e => onChange(e.target.value)}>
      <option value="">Select...</option>
      {data?.items.map(term => (
        <option key={term.term_id} value={term.value}>{term.label || term.value}</option>
      ))}
    </select>
  )
}
```

### Document List with Pagination

```tsx
function DocumentList({ templateId }: { templateId: string }) {
  const [page, setPage] = useState(1)
  const { data, isLoading } = useDocuments({
    template_id: templateId,
    status: 'active',
    page,
    page_size: 25,
  })

  if (isLoading) return <div>Loading...</div>

  return (
    <div>
      {data?.items.map(doc => (
        <div key={doc.document_id}>{JSON.stringify(doc.data)}</div>
      ))}
      <div>
        Page {data?.page} of {data?.pages}
        <button disabled={page <= 1} onClick={() => setPage(p => p - 1)}>Prev</button>
        <button disabled={page >= (data?.pages ?? 1)} onClick={() => setPage(p => p + 1)}>Next</button>
      </div>
    </div>
  )
}
```

---

## Further Reading

- **@wip/client README** — complete service API reference, error handling, utilities, type exports
- **TanStack Query docs** — https://tanstack.com/query/latest — for advanced patterns (optimistic updates, prefetching, suspense)
- **API conventions:** `docs/api-conventions.md` — bulk-first convention, BulkResponse contract
- **Data models:** `docs/data-models.md` — document, template, term models
