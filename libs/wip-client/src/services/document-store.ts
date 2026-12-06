import { seg } from '../utils/path.js'
import { BaseService } from './base.js'
import { WipNotFoundError, WipValidationError } from '../errors.js'
import type { BulkResponse, BulkResultItem } from '../types/common.js'
import type {
  Document,
  DocumentListResponse,
  CreateDocumentRequest,
  DocumentQueryParams,
  DocumentQueryRequest,
  DocumentValidationResponse,
  ValidateDocumentRequest,
  ValidateDocumentsRequest,
  BulkValidationResponse,
  DocumentVersionResponse,
  PatchDocumentRequest,
  TableViewResponse,
  TableViewParams,
  ImportPreviewResponse,
  ImportDocumentsOptions,
  ReplayRequest,
  ReplaySessionResponse,
  DocumentRelationshipsParams,
  DocumentTraverseParams,
  DocumentTraverseResponse,
  DocumentMigrateRequest,
  DocumentMigrateResponse,
  RehashIdentitiesRequest,
  RehashIdentitiesResponse,
  TemplateFacetsParams,
  TemplateFacetsResponse,
} from '../types/document.js'
import type {
  BackupJobSnapshot,
  BackupProgressMessage,
  BackupRequest,
  ListBackupJobsParams,
  RestoreOptions,
  ValidateNamespaceParams,
} from '../types/backup.js'

/**
 * PATCH and DELETE /documents take `namespace` to resolve synonym ids. POST
 * does not: each created document names its namespace in the body, and the
 * service refuses an undeclared query parameter.
 */
function nsParam(namespace?: string): Record<string, unknown> | undefined {
  return namespace ? { namespace } : undefined
}

/**
 * The import routes refuse an unusable file (empty, unparseable, a bad column
 * mapping, nothing to import) with 422. Older document-stores answered it with
 * 200 and a bare `{error}` body; that is a failed call too, never a result.
 */
function refuseErrorBody<T>(body: T): T {
  if (body && typeof body === 'object' && 'error' in body) {
    const error = (body as { error?: unknown }).error
    if (typeof error === 'string' && error) throw new WipValidationError(error, body)
  }
  return body
}

/** Options of deleteDocument: `version` and `force` only with `hardDelete: true`. */
export type DeleteDocumentOptions = {
  /** A note on who deleted it, kept as the retired row's `actor_note` on a soft delete; a hard delete keeps none,
   * and deleting a document already retired leaves its note. `updated_by` is the authenticated caller. */
  updatedBy?: string
  /** Resolves a synonym id; required for a key that can read several namespaces. */
  namespace?: string
} & (
  | { hardDelete: true; version?: number; force?: boolean }
  | { hardDelete?: false; version?: never; force?: never }
)

export class DocumentStoreService extends BaseService {
  constructor(transport: import('../http.js').FetchTransport) {
    super(transport, '/api/document-store')
  }

  // ---- Documents ----

  async listDocuments(params?: DocumentQueryParams): Promise<DocumentListResponse> {
    return this.get('/documents', params)
  }

  /**
   * Which templates are a namespace's documents instances of?
   *
   * Grouped from the documents themselves, not from template ownership: a
   * document's namespace is independent of its template's namespace, so a
   * template picker built from the namespace's OWN templates misses shared
   * and foreign templates its documents actually use. Counts are distinct
   * logical documents (version rows collapse before counting); each facet
   * carries the template's own namespace so cross-namespace entries can be
   * labeled honestly.
   */
  async getTemplateFacets(params?: TemplateFacetsParams): Promise<TemplateFacetsResponse> {
    return this.get('/documents/template-facets', params)
  }

  /**
   * Fetch a document by ID (or any synonym/value the Registry resolves).
   *
   * `namespace` (CASE-457): under a MULTI-namespace key (e.g. the install admin
   * key), a value-form `id` has no namespace context to resolve against — pass
   * `namespace` to scope it. Maps to the `?namespace=` query param the endpoint
   * accepts. Single-namespace keys derive it automatically and can omit it.
   */
  async getDocument(id: string, version?: number, namespace?: string): Promise<Document> {
    const params: Record<string, unknown> = {}
    if (version !== undefined) params.version = version
    if (namespace !== undefined) params.namespace = namespace
    return this.get(`/documents/${seg(id)}`, Object.keys(params).length ? params : undefined)
  }

  async createDocument(data: CreateDocumentRequest): Promise<BulkResultItem> {
    return this.bulkWriteOne('/documents', data)
  }

  /**
   * Create or update documents in bulk. `continueOnError: false` stops at the
   * first item that fails; the items after it answer `skipped`. Default true.
   */
  async createDocuments(
    data: CreateDocumentRequest[],
    options?: { continueOnError?: boolean },
  ): Promise<BulkResponse> {
    return this.bulkWrite(
      '/documents',
      data,
      'POST',
      options?.continueOnError !== undefined ? { continue_on_error: options.continueOnError } : undefined,
    )
  }

  /**
   * Apply an RFC 7396 JSON Merge Patch to a document.
   *
   * Single-item convenience that wraps the bulk PATCH endpoint and unwraps the
   * single result. Throws {@link WipBulkItemError} (with `errorCode` populated)
   * on a per-item failure (e.g. `not_found`, `validation_failed`,
   * `concurrency_conflict`, `identity_field_change`).
   *
   * Identity fields cannot be changed via PATCH — use {@link createDocument}
   * to create a new document instead.
   */
  async updateDocument(
    documentId: string,
    patch: Record<string, unknown>,
    options?: {
      ifMatch?: number
      metadataPatch?: Record<string, unknown>
      /** Resolves a synonym document id; required for a key that can read several namespaces. */
      namespace?: string
    },
  ): Promise<BulkResultItem> {
    const item: PatchDocumentRequest = { document_id: documentId, patch }
    if (options?.ifMatch !== undefined) {
      item.if_match = options.ifMatch
    }
    if (options?.metadataPatch !== undefined) {
      item.metadata_patch = options.metadataPatch
    }
    return this.bulkWriteOne('/documents', item, 'PATCH', nsParam(options?.namespace))
  }

  /**
   * Bulk PATCH /documents — apply RFC 7396 merge patches to multiple documents
   * in a single round-trip. Each item is processed independently; per-item
   * failures appear in the response with a populated `error_code`.
   */
  async updateDocuments(items: PatchDocumentRequest[], options?: { namespace?: string }): Promise<BulkResponse> {
    return this.bulkWrite('/documents', items, 'PATCH', nsParam(options?.namespace))
  }

  /**
   * Delete a document: soft by default (status inactive), or permanently
   * with `hardDelete` in a namespace whose deletion_mode is `full`.
   *
   * A hard delete is refused while other documents still reference the
   * document (any namespace, any version or status): the item fails with
   * error_code `invalid_state`, `details.rule: 'referenced'`, and
   * `details.referrers` grouped by namespace and template. `force` deletes it
   * anyway and lists the referrers in `details.broken_references`.
   *
   * `force` and `version` exist only with `hardDelete: true`: a soft delete
   * always retires the newest active version (a `version` would be ignored and
   * the newest retired), and `force` without `hardDelete` is refused
   * (`force_unsupported`).
   */
  async deleteDocument(id: string, options?: DeleteDocumentOptions): Promise<BulkResultItem> {
    if (options && !options.hardDelete && (options.version !== undefined || options.force)) {
      throw new WipValidationError('version and force apply only with hardDelete: true')
    }
    return this.bulkWriteOne('/documents', {
      id,
      updated_by: options?.updatedBy,
      hard_delete: options?.hardDelete,
      version: options?.version,
      force: options?.force,
    }, 'DELETE', nsParam(options?.namespace))
  }

  /**
   * Delete several documents; `hardDelete` and `force` apply to every item,
   * as on `deleteDocument`. Referrers that are themselves hard-deleted, whole,
   * in the same call do not count against a hard delete.
   */
  async deleteDocuments(ids: string[], options?: {
    hardDelete?: boolean
    force?: boolean
    /** Resolves synonym ids; required for a key that can read several namespaces. */
    namespace?: string
  }): Promise<BulkResponse> {
    return this.bulkWrite('/documents', ids.map(id => ({
      id,
      hard_delete: options?.hardDelete,
      force: options?.force,
    })), 'DELETE', nsParam(options?.namespace))
  }

  // NOTE: restoreDocument was removed — no /documents/{id}/restore endpoint exists in the API spec.

  // ---- Validation ----

  async validateDocument(data: ValidateDocumentRequest): Promise<DocumentValidationResponse> {
    return this.post('/validation/validate', data)
  }

  /**
   * Bulk validate (CASE-419): validate many data payloads against ONE template
   * without saving. Side-effect-free — no documents/versions/identity-hash
   * registrations. Returns per-item results in input order.
   */
  async validateDocuments(request: ValidateDocumentsRequest): Promise<BulkValidationResponse> {
    return this.post('/validation/validate-bulk', request)
  }

  // ---- Versions ----

  /** `namespace` scopes a synonym `id`; a canonical id needs none. */
  async getVersions(id: string, namespace?: string): Promise<DocumentVersionResponse> {
    return this.get(`/documents/${seg(id)}/versions`, { namespace })
  }

  /** `namespace` scopes a synonym `id`; a canonical id needs none. */
  async getVersion(id: string, version: number, namespace?: string): Promise<Document> {
    return this.get(`/documents/${seg(id)}/versions/${seg(version)}`, { namespace })
  }

  // ---- Table View ----

  async getTableView(templateId: string, params?: TableViewParams): Promise<TableViewResponse> {
    return this.get(`/table/${seg(templateId)}`, params)
  }

  async exportTableCsv(
    templateId: string,
    params?: {
      status?: string
      /** Only documents in this namespace, which is also where a bare
       * template value resolves; without it, every readable namespace. */
      namespace?: string
      include_metadata?: boolean
      max_cross_product?: number
    },
  ): Promise<Blob> {
    return this.getBlob(`/table/${seg(templateId)}/csv`, params)
  }

  // ---- Additional Lookups ----

  /** `namespace` scopes a synonym `id`; a canonical id needs none. */
  async getLatestDocument(id: string, namespace?: string): Promise<Document> {
    return this.get(`/documents/${seg(id)}/latest`, { namespace })
  }

  /**
   * The latest version of the document with this identity hash. An identity
   * hash is unique only within a template and namespace: when several
   * readable documents match, the server answers 409 (`ambiguous_reference`) with the
   * candidates — pass namespace and templateId (ID or value) to name one.
   */
  async getDocumentByIdentity(
    identityHash: string,
    includeInactive?: boolean,
    namespace?: string,
    templateId?: string,
  ): Promise<Document> {
    const params: Record<string, unknown> = {}
    if (includeInactive !== undefined) params.include_inactive = includeInactive
    // namespace scopes identity-hash resolution under a multi-namespace key.
    if (namespace !== undefined) params.namespace = namespace
    if (templateId !== undefined) params.template_id = templateId
    return this.get(`/documents/by-identity/${seg(identityHash)}`, Object.keys(params).length ? params : undefined)
  }

  /**
   * Query documents by template + filters (POST /documents/query).
   *
   * `namespace` (CASE-457): the read fails SILENTLY (total: 0, no error pre-fix)
   * when a value-form `template_id`/`template_value` can't resolve for lack of
   * namespace context — i.e. a MULTI-namespace key (the install admin key) with
   * no scope. Pass `namespace` to supply it. It maps to the `?namespace=` QUERY
   * PARAM, NOT the body — `namespace` in the JSON body is rejected
   * `extra_forbidden` (StrictModel). Single-namespace keys derive it and can omit.
   */
  async queryDocuments(body: DocumentQueryRequest, namespace?: string): Promise<DocumentListResponse> {
    return this.post('/documents/query', body, namespace !== undefined ? { namespace } : undefined)
  }

  // ---- Relationship-graph queries (Phase 4 / CASE-296) ----

  /**
   * List relationship documents touching a document.
   *
   * Returns relationship documents (templates with `usage: 'relationship'`)
   * that point at (incoming) or from (outgoing) the given document.
   *
   * Backed by Mongo indexes on `(template_id, data.source_ref)` and
   * `(template_id, data.target_ref)` — query is O(matches), not
   * O(documents).
   *
   * @param documentId Seed document ID (or any synonym/value the Registry resolves).
   * @param params Filter, pagination, and namespace overrides.
   */
  async getDocumentRelationships(
    documentId: string,
    params?: DocumentRelationshipsParams,
  ): Promise<DocumentListResponse> {
    return this.get(`/documents/${seg(documentId)}/relationships`, params)
  }

  /**
   * BFS traversal through relationship documents from a seed document.
   *
   * Capped at `depth=10` and `max_nodes=1000` (safety bounds). When a
   * cap fires, the response sets `truncated: true`.
   *
   * @param documentId Seed document ID.
   * @param params Depth (1..10), type filter, direction, namespace.
   */
  async traverseDocuments(
    documentId: string,
    params?: DocumentTraverseParams,
  ): Promise<DocumentTraverseResponse> {
    return this.get(`/documents/${seg(documentId)}/traverse`, params)
  }

  // ---- Migration ----

  /**
   * Migrate a cohort of documents from one template version to another —
   * a validated, identity-preserving bulk re-pin.
   *
   * `dry_run` defaults to true on the server: run it first and check
   * `failed === 0` before applying. Bulk-first: HTTP 200 with the
   * per-document outcome in `results`. A problem with the request itself
   * throws with its status and no `results` — 400 `invalid_migration`,
   * 404 `template_not_found`, 409 `target_inactive` or
   * `identity_fields_changed`, 422, 403 or 503.
   *
   * @param request Template (UUID or value/synonym), from/to versions, dry_run.
   * @param namespace Cohort namespace. Omittable when the key reads only one namespace,
   *   or its scope implies one; administrators name it.
   */
  async migrateDocuments(
    request: DocumentMigrateRequest,
    namespace?: string,
  ): Promise<DocumentMigrateResponse> {
    return this.post('/documents/migrate', request, namespace ? { namespace } : undefined)
  }

  // ---- Maintenance ----

  /**
   * Re-hash a namespace's documents to the resolved-referent identity feed.
   *
   * Term- and reference-typed identity fields hash the canonical ID of what
   * they resolve to; documents written before that rule carry hashes built
   * from the submitted spelling. The pass recomputes each document's hash,
   * rewrites every version row and re-keys the Registry's claims, and on
   * apply gives each document's identity-values synonym the same resolved
   * ids (`synonyms_replaced` / `synonyms_failed` count it).
   *
   * `dry_run` defaults to true on the server: run it first, read `items` and
   * `collision_groups`, then apply with `dry_run: false`. Documents that
   * would converge on one identity are reported as collisions and are never
   * applied. The call is synchronous (no job to poll) and the namespace is
   * named in the request body; requires admin permission on it. Reporting is
   * not updated by the pass — see `reporting_note` in the response.
   *
   * @param request Namespace, dry_run, optional template_values filter.
   */
  async rehashIdentities(
    request: RehashIdentitiesRequest,
  ): Promise<RehashIdentitiesResponse> {
    return this.post('/maintenance/rehash-identities', request)
  }

  // ---- Import ----

  async previewImport(file: Blob, filename: string): Promise<ImportPreviewResponse> {
    const form = new FormData()
    form.append('file', file, filename)
    return refuseErrorBody(await this.postFormData('/import/preview', form))
  }

  /**
   * Import documents from a CSV/XLSX file, as a job.
   *
   * The rows are written in the background, each through the ordinary create
   * path — minutes for a large file — so this answers with the job record
   * (HTTP 202) rather than a report that arrives when the last row is done.
   * Poll `getBackupJob(jobId)`: while it runs the record carries progress and
   * the counts written so far, and once `status` is `'complete'` or
   * `'failed'` its `result` is the report (`ImportJobResult`). The rows it
   * wrote stand either way; leaving never stopped the import.
   *
   * What the caller gets wrong before any row is written — an unreadable file,
   * a mapping naming columns the file has not got, a template that cannot be
   * used, an oversized upload — is refused by this call, and no job starts.
   */
  async importDocuments(
    file: Blob,
    filename: string,
    options: ImportDocumentsOptions,
  ): Promise<BackupJobSnapshot> {
    const form = new FormData()
    form.append('file', file, filename)
    form.append('template_id', options.template_id)
    form.append('column_mapping', JSON.stringify(options.column_mapping))
    form.append('namespace', options.namespace)
    // Sent whenever the caller sets it: the server's default is to go on past
    // a failing row, so an explicit false must reach it.
    if (options.skip_errors !== undefined) {
      form.append('skip_errors', String(options.skip_errors))
    }
    return refuseErrorBody(await this.postFormData('/import', form))
  }

  // ---- Replay ----

  async startReplay(request: ReplayRequest): Promise<ReplaySessionResponse> {
    return this.post('/replay/start', request)
  }

  async getReplayStatus(sessionId: string): Promise<ReplaySessionResponse> {
    return this.get(`/replay/${seg(sessionId)}`)
  }

  async pauseReplay(sessionId: string): Promise<ReplaySessionResponse> {
    return this.post(`/replay/${seg(sessionId)}/pause`)
  }

  async resumeReplay(sessionId: string): Promise<ReplaySessionResponse> {
    return this.post(`/replay/${seg(sessionId)}/resume`)
  }

  async cancelReplay(sessionId: string): Promise<ReplaySessionResponse> {
    return this.del(`/replay/${seg(sessionId)}`)
  }

  // ---- Backup / Restore (CASE-23 Phase 3 STEP 7) ----
  //
  // Wraps the document-store /backup REST surface. The server runs the
  // export/import in a worker thread; these methods return a job snapshot
  // immediately (HTTP 202 on start). Use `getBackupJob` for polling or
  // `streamBackupJobEvents` for an async iterator over SSE progress events.

  /**
   * Start a namespace backup. Returns the initial job snapshot (status
   * `pending` or `running`).
   *
   * Pass an empty object to take all defaults. Note `include_files`
   * defaults to `false` — see CASE-28 before setting it to `true`.
   */
  async startBackup(
    namespace: string,
    request: BackupRequest = {},
  ): Promise<BackupJobSnapshot> {
    return this.post(`/backup/namespaces/${seg(namespace)}/backup`, request)
  }

  /**
   * Restore from an uploaded archive. The archive is streamed to disk on
   * the server, so multi-GB uploads do not buffer in memory.
   *
   * ID-preserving restore-to-self: the archive manifest determines the
   * target namespaces (each writes to itself). `mode: 'restore'` (default)
   * requires every target to be empty; `mode: 'merge'` reconciles the
   * archive into a namespace that already holds data, under the
   * definitions-compatibility check, then `on_clash` for documents, and may
   * redirect — `target_namespace` for a single-namespace archive,
   * `namespace_map` for one target per archived namespace. Set `dry_run: true` to get the
   * report without writing anything. Retired toolkit-era params are no
   * longer sent — the endpoint 400s them; see `RestoreOptions`.
   */
  async startRestore(
    namespace: string,
    archive: Blob | File,
    options: RestoreOptions = {},
    filename = 'archive.zip',
  ): Promise<BackupJobSnapshot> {
    const form = new FormData()
    form.append('archive', archive, filename)
    if (options.mode !== undefined) form.append('mode', options.mode)
    if (options.target_namespace !== undefined)
      form.append('target_namespace', options.target_namespace)
    if (options.namespace_map !== undefined)
      form.append('namespace_map', JSON.stringify(options.namespace_map))
    if (options.on_clash !== undefined) form.append('on_clash', options.on_clash)
    if (options.older_versions !== undefined)
      form.append('older_versions', options.older_versions)
    if (options.add_missing !== undefined)
      form.append('add_missing', String(options.add_missing))
    if (options.extend_terminologies !== undefined)
      form.append('extend_terminologies', String(options.extend_terminologies))
    if (options.align_templates !== undefined)
      form.append('align_templates', String(options.align_templates))
    if (options.carry_retirements !== undefined)
      form.append('carry_retirements', String(options.carry_retirements))
    if (options.skip_documents !== undefined)
      form.append('skip_documents', String(options.skip_documents))
    if (options.skip_files !== undefined)
      form.append('skip_files', String(options.skip_files))
    if (options.batch_size !== undefined)
      form.append('batch_size', String(options.batch_size))
    if (options.dry_run !== undefined)
      form.append('dry_run', String(options.dry_run))
    if (options.drop_stale_reporting !== undefined)
      form.append('drop_stale_reporting', String(options.drop_stale_reporting))
    if (options.drop_unresolved_edges !== undefined)
      form.append('drop_unresolved_edges', String(options.drop_unresolved_edges))
    if (options.allow_failed_verify !== undefined)
      form.append('allow_failed_verify', String(options.allow_failed_verify))
    if (options.allow_missing_identity !== undefined)
      form.append('allow_missing_identity', String(options.allow_missing_identity))
    return this.postFormData(`/backup/namespaces/${seg(namespace)}/restore`, form)
  }

  /**
   * Verify a namespace's referential, identity and mandatory-field integrity.
   * Returns a job.
   *
   * Checks that every reference resolves — template, term, document, file —
   * that every document's stored identity hash still matches its own data,
   * and that each document's head row has a value for every field its pinned
   * template version declares mandatory. It is the referential twin of the
   * reporting parity check: that one compares PostgreSQL against MongoDB,
   * this compares MongoDB against itself.
   *
   * It matters most after a restore, which writes documents straight to
   * MongoDB and validates nothing while writing. Every restore starts one of
   * these per namespace it wrote and records the ids on its own snapshot
   * (`validation_job_ids`); this is the same check on demand.
   *
   * Poll `getBackupJob` for progress and `result`. Findings do not fail the
   * job — it completes with `result.status` of healthy, warning, error or
   * incomplete (a check could not run because a store did not answer).
   */
  async validateNamespace(
    namespace: string,
    params: ValidateNamespaceParams = {},
  ): Promise<BackupJobSnapshot> {
    return this.post(`/backup/namespaces/${seg(namespace)}/validate`, undefined, params)
  }

  /** Get the latest persisted snapshot for a backup or restore job. */
  async getBackupJob(jobId: string): Promise<BackupJobSnapshot> {
    return this.get(`/backup/jobs/${seg(jobId)}`)
  }

  /** List recent backup/restore jobs, optionally filtered. */
  async listBackupJobs(params?: ListBackupJobsParams): Promise<BackupJobSnapshot[]> {
    return this.get('/backup/jobs', params)
  }

  /**
   * Download the archive produced by a completed backup job.
   *
   * Throws `WipConflictError` (409) if the job is not yet complete,
   * `WipNotFoundError` (404) if the job_id is unknown, or `WipError` (410)
   * if the archive file has already been cleaned up from disk.
   */
  async downloadBackupArchive(jobId: string): Promise<Blob> {
    return this.transport.request<Blob>('GET', `${this.basePath}/backup/jobs/${seg(jobId)}/download`, {
      responseType: 'blob',
    })
  }

  /** Delete a backup/restore job and its archive file. */
  async deleteBackupJob(jobId: string): Promise<void> {
    await this.del(`/backup/jobs/${seg(jobId)}`)
  }

  /**
   * Async iterator over Server-Sent Events for a backup/restore job.
   *
   * Yields a `BackupProgressMessage` for every change in the job's status,
   * phase, percent or message. Terminates when the job reaches a terminal
   * state (`complete` or `failed`) or when the consumer aborts via
   * `signal`. Throws `WipNotFoundError` when the job disappears mid-stream
   * (the server sends an `error` event and closes), so that end is never
   * read as a normal one.
   *
   * Example:
   * ```ts
   * const ctrl = new AbortController()
   * for await (const evt of client.documents.streamBackupJobEvents(jobId, ctrl.signal)) {
   *   console.log(evt.phase, evt.percent, evt.message)
   *   if (evt.status === 'complete' || evt.status === 'failed') break
   * }
   * ```
   */
  async *streamBackupJobEvents(
    jobId: string,
    signal?: AbortSignal,
  ): AsyncIterableIterator<BackupProgressMessage> {
    const response = await this.stream('GET', `/backup/jobs/${seg(jobId)}/events`, {
      headers: { Accept: 'text/event-stream' },
      signal,
    })
    if (!response.body) {
      throw new Error('SSE response has no body')
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''

    try {
      while (true) {
        const { value, done } = await reader.read()
        if (done) return
        buffer += decoder.decode(value, { stream: true })

        // SSE messages are separated by a blank line. Each message is a
        // sequence of `field: value` lines.
        let sepIdx: number
        while ((sepIdx = buffer.indexOf('\n\n')) !== -1) {
          const raw = buffer.slice(0, sepIdx)
          buffer = buffer.slice(sepIdx + 2)
          const parsed = parseSseMessage(raw)
          if (parsed && parsed.event === 'error') {
            let detail: unknown = parsed.data
            try {
              detail = JSON.parse(parsed.data)
            } catch {
              // keep the raw text
            }
            const message =
              detail && typeof detail === 'object' && typeof (detail as { error?: unknown }).error === 'string'
                ? (detail as { error: string }).error
                : `Backup job ${jobId} event stream failed`
            throw new WipNotFoundError(message, detail)
          }
          if (parsed && parsed.event === 'progress' && parsed.data) {
            try {
              yield JSON.parse(parsed.data) as BackupProgressMessage
            } catch {
              // Skip malformed payloads — keep the iterator alive.
            }
          }
        }
      }
    } finally {
      try {
        reader.releaseLock()
      } catch {
        /* ignore */
      }
    }
  }
}

interface ParsedSseMessage {
  event: string
  data: string
}

/**
 * Parse a single SSE message block into an `{event, data}` pair.
 *
 * Lines beginning with `:` are comments (used for keep-alive). The `data`
 * field may span multiple lines and is joined with `\n` per the SSE spec.
 * Returns null for comment-only or empty blocks.
 */
function parseSseMessage(raw: string): ParsedSseMessage | null {
  let event = 'message'
  const dataLines: string[] = []
  for (const line of raw.split('\n')) {
    if (!line || line.startsWith(':')) continue
    const colonIdx = line.indexOf(':')
    if (colonIdx === -1) continue
    const field = line.slice(0, colonIdx)
    // SSE allows a single optional space after the colon.
    const value = line.slice(colonIdx + 1).replace(/^ /, '')
    if (field === 'event') event = value
    else if (field === 'data') dataLines.push(value)
  }
  if (dataLines.length === 0) return null
  return { event, data: dataLines.join('\n') }
}
