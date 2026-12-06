import type { BulkResponse, PaginatedResponse } from './common.js'

export type DocumentStatus = 'active' | 'inactive'

export interface DocumentMetadata {
  source_system: string | null
  warnings: string[]
  custom: Record<string, unknown>
}

export interface TermReference {
  field_path: string
  term_id: string
  terminology_ref?: string
  matched_via?: string
}

export interface Reference {
  field_path: string
  reference_type: 'document' | 'term' | 'terminology' | 'template'
  lookup_value: string
  version_strategy?: 'latest' | 'pinned'
  resolved: {
    document_id?: string
    identity_hash?: string
    template_id?: string
    version?: number
    term_id?: string
    terminology_value?: string
    matched_via?: string
    terminology_id?: string
    template_value?: string
  }
}

export interface Document {
  document_id: string
  namespace: string
  template_id: string
  template_value?: string
  template_version: number
  identity_hash: string
  version: number
  /**
   * The token to send as `if_match` (PATCH `ifMatch`). Equal to `version`,
   * except on a `versioned: false` template, where each in-place write moves
   * it on while the version stays 1. Absent from servers that predate it.
   */
  revision?: number
  data: Record<string, unknown>
  term_references: TermReference[]
  references: Reference[]
  file_references: Array<Record<string, unknown>>
  status: DocumentStatus
  created_at: string
  /** The authenticated caller who wrote this version. */
  created_by: string | null
  updated_at: string
  /** The authenticated caller who last changed this row. */
  updated_by: string | null
  /** The caller's own note on who acted, sent as `created_by` with the write
   * that made this version or as `updatedBy` with the delete that retired it. */
  actor_note?: string | null
  metadata: DocumentMetadata
  is_latest_version?: boolean
  latest_version?: number
  /**
   * Compact projection of the entity at the other end of the edge, attached
   * when the relationships endpoint is called with `?include=peers`. Absent
   * on documents returned by other endpoints. `null` with `peer_error_code`
   * set when the peer is missing or in a namespace the caller cannot read;
   * `null` with no code when the edge carries no peer id. An inactive peer
   * is projected (status `inactive`), not an error.
   */
  peer?: PeerProjection | null
  /**
   * `?include=peers` only — set when `peer` is null because the peer could
   * not be shown: `not_found` (missing, or in a namespace the caller cannot
   * read; the two read alike).
   */
  peer_error_code?: string | null
  /** Human-readable message for `peer_error_code`. */
  peer_error?: string | null
}

export interface CreateDocumentRequest {
  template_id: string
  template_version?: number
  document_id?: string
  version?: number
  namespace: string
  data: Record<string, unknown>
  /** A note on who acted, kept as the `actor_note` of the row the write stores (the new version, or the
   * overwritten row on a `versioned: false` template). A write answered `unchanged` stores nothing and leaves
   * the stored note. `created_by` is the authenticated caller. */
  created_by?: string
  metadata?: Record<string, unknown>
  synonyms?: Array<Record<string, unknown>>
  /**
   * An inline synonym the Registry refuses (one another entry owns): `'fail'`
   * (default) fails the create and rolls back what was allocated for it;
   * `'warn'` creates the document and reports the refused synonyms in
   * `warnings`. A Registry that cannot answer fails the create either way
   * (`registry_error`).
   */
  on_synonym_conflict?: 'fail' | 'warn'
}

/**
 * @deprecated No endpoint answers with this shape: every document write
 * answers a `BulkResponse`, one `BulkResultItem` per item (`document_id`,
 * `version`, `revision`, `is_new`, `warnings` …). It mirrors a
 * document-store internal and will be removed.
 */
export interface DocumentCreateResponse {
  document_id: string
  namespace: string
  template_id: string
  template_value?: string
  identity_hash: string
  version: number
  /** The template version the document is pinned to. */
  template_version?: number
  is_new: boolean
  previous_version?: number
  warnings: string[]
}

export interface DocumentQueryParams {
  page?: number
  page_size?: number
  template_id?: string
  template_value?: string
  status?: DocumentStatus
  latest_only?: boolean
  cursor?: string
  namespace?: string
  sort_by?: string
  sort_order?: 'asc' | 'desc'
  /** Only documents pinned to this template version. With `status: 'active'`,
   * the documents whose current version uses it. */
  template_version?: number
}

export interface DocumentListResponse extends PaginatedResponse<Document> {
  next_cursor?: string
}

export type QueryFilterOperator = 'eq' | 'ne' | 'gt' | 'gte' | 'lt' | 'lte' | 'in' | 'nin' | 'exists' | 'regex'

export interface QueryFilter {
  /** Field path to filter on (e.g., 'data.account', 'data.status', 'template_id') */
  field: string
  /** Comparison operator. Default: 'eq' */
  operator?: QueryFilterOperator
  /** Value to compare against */
  value: unknown
}

export interface DocumentQueryRequest {
  /** Filter conditions (AND logic) */
  filters?: QueryFilter[]
  /** Filter by template ID */
  template_id?: string
  /** Filter by status */
  status?: DocumentStatus
  page?: number
  page_size?: number
  /** Field to sort by. Default: 'created_at' */
  sort_by?: string
  /** Sort order. Default: 'desc' */
  sort_order?: 'asc' | 'desc'
}

export interface DocumentValidationResponse {
  valid: boolean
  errors: Array<{
    field: string | null
    code: string
    message: string
    details?: Record<string, unknown>
  }>
  warnings: string[]
  identity_hash: string | null
  template_version: number | null
  term_references?: Array<Record<string, unknown>>
  references?: Array<Record<string, unknown>>
  file_references?: Array<Record<string, unknown>>
}

/**
 * Single item in a PATCH /documents bulk request.
 *
 * Applies an RFC 7396 JSON Merge Patch to the document's `data`. Identity fields
 * cannot be changed (use POST to create a new document instead).
 */
export interface PatchDocumentRequest {
  /** Canonical document_id (UUID) or registered synonym. Synonyms are resolved server-side. */
  document_id: string
  /**
   * RFC 7396 JSON Merge Patch applied to the document's `data` field.
   * Objects deep-merge, arrays replace, `null` deletes the key.
   * Pass `{}` for a metadata-only patch.
   */
  patch: Record<string, unknown>
  /**
   * Optional RFC 7396 JSON Merge Patch applied to the document's
   * `metadata.custom`. Metadata is non-identity document content — a
   * metadata change creates a new version like any other change, but never
   * feeds the identity hash. Platform-owned metadata (warnings,
   * source_system) cannot be addressed. Omitted = metadata carries forward.
   */
  metadata_patch?: Record<string, unknown>
  /**
   * Optional optimistic concurrency control: the document's `revision` as last
   * read. If supplied, the patch fails with `concurrency_conflict` unless the
   * document still holds it.
   */
  if_match?: number
}

export interface ValidateDocumentRequest {
  template_id: string
  namespace: string
  data: Record<string, unknown>
}

/** Bulk validate request (CASE-419): one template, many data payloads. */
export interface ValidateDocumentsRequest {
  template_id: string
  namespace: string
  /** Specific template version to validate against. Default: latest. */
  template_version?: number
  /** Document data payloads, each shaped like the singular validate `data`. */
  items: Array<Record<string, unknown>>
}

/** Bulk validate response (CASE-419): one result per item, in input order. */
export interface BulkValidationResponse {
  results: DocumentValidationResponse[]
}

/**
 * One row of a document's version history.
 *
 * `created_at` is the ENTITY's creation time — when version 1 was written — so
 * it is identical on every row and does NOT tell you when this particular
 * version was persisted. `updated_at` does, which is what makes the history a
 * usable audit trail. Code that sorts or displays version history by
 * `created_at` will not order anything; read `updated_at` instead.
 *
 * `updated_at` / `updated_by` are absent on documents written before the
 * platform distinguished the two stamps, hence optional.
 */
export interface DocumentVersionSummary {
  document_id: string
  version: number
  /** if_match token of this row: its version, except on a versioned:false row overwritten in place. */
  revision: number
  status: DocumentStatus
  created_at: string
  created_by: string | null
  updated_at?: string | null
  updated_by?: string | null
}

export interface DocumentVersionResponse {
  identity_hash: string
  current_version: number
  versions: DocumentVersionSummary[]
}

export interface TableColumn {
  name: string
  label: string
  type: string
  is_array: boolean
  is_flattened: boolean
}

export interface TableViewResponse {
  template_id: string
  template_value: string
  template_label: string
  columns: TableColumn[]
  rows: Record<string, unknown>[]
  total_documents: number
  total_rows: number
  page: number
  page_size: number
  pages: number
  /** How arrays were handled on this page: 'json' when at least one document's
   * arrays exceeded max_cross_product (its array cells hold JSON, while other
   * documents on the page may still be expanded), 'flattened' when no document
   * on the page exceeded it (each array item has its own row; an item that is
   * itself an object or array is a JSON cell), 'none' when the template has no
   * array fields or the page has no documents. */
  array_handling: 'none' | 'flattened' | 'json'
}

export interface TableViewParams {
  status?: DocumentStatus
  /** Only documents in this namespace, which is also where a bare template
   * value resolves (a shared template is named `wip:PERSON` or by its id).
   * Without it, the documents of every namespace the caller can read. */
  namespace?: string
  page?: number
  page_size?: number
  max_cross_product?: number
}

// ---- Template facets ----

export interface TemplateFacet {
  template_id: string
  template_value: string | null
  /**
   * The template's OWN namespace — may differ from the queried namespace
   * (shared / cross-namespace templates). Null when the template could not
   * be fetched.
   */
  template_namespace: string | null
  /** Distinct logical documents (version rows collapse before counting). */
  document_count: number
}

export interface TemplateFacetsResponse {
  namespace: string
  facets: TemplateFacet[]
}

export interface TemplateFacetsParams {
  /** Omittable only under a single-namespace API key. */
  namespace?: string
  /** Document status to count; 'all' disables the default active-only filter. */
  status?: DocumentStatus | 'all'
}

// ---- Import ----

export interface ImportPreviewResponse {
  headers: string[]
  /** The first rows of the file, keyed by header. */
  sample_rows: Record<string, unknown>[]
  /** Every data row in the file, not only the sample. */
  total_rows: number
  format: string
}

export interface ImportDocumentsOptions {
  template_id: string
  column_mapping: Record<string, string>
  namespace: string
  /** Go on past a failing row (the server's default); false stops at the first one. */
  skip_errors?: boolean
}

export interface ImportDocumentResult {
  row: number
  /** created: a new document; updated: a new version (or an in-place write
   * on a versioned:false template); unchanged: the row matched the current
   * version and nothing was written. Absent from a server that predates it. */
  status?: 'created' | 'updated' | 'unchanged'
  document_id: string
  version: number
  is_new: boolean
}

export interface ImportDocumentError {
  row: number
  error: string
  data: Record<string, string>
}

/**
 * What an import job did, on its record's `result` once the run reaches a
 * terminal status (`getBackupJob`). Rows are attempted and reported per row;
 * a job that failed on an outage carries the same report of what it wrote
 * before it.
 */
export interface ImportJobResult {
  total_rows: number
  /** Rows written or matched: created + updated + unchanged. */
  succeeded: number
  /** The succeeded rows by status (see ImportDocumentResult.status). Absent
   * from a server that predates them. */
  created?: number
  updated?: number
  unchanged?: number
  failed: number
  skipped: number
  /** Discriminator shared with a validation's findings: always 'import_report'. */
  result_kind: 'import_report'
  /** The first 100 succeeded rows; results_truncated says when there were more. */
  results: ImportDocumentResult[]
  results_truncated: boolean
  /** The first 50 failed rows; errors_truncated says when there were more. */
  errors: ImportDocumentError[]
  errors_truncated: boolean
}

// ---- Replay ----

export type ReplayStatus = 'pending' | 'running' | 'paused' | 'completed' | 'cancelled' | 'failed'

export interface ReplayFilter {
  template_id?: string
  template_value?: string
  /** The namespace whose documents are replayed. Required: never implied. */
  namespace: string
  status?: string
}

export interface ReplayRequest {
  filter: ReplayFilter
  throttle_ms?: number
  batch_size?: number
}

export interface ReplaySessionResponse {
  session_id: string
  status: ReplayStatus
  /** The namespace this session replays. */
  namespace: string
  total_count: number
  published: number
  throttle_ms: number
  message: string
  /** Why the session failed, when status is 'failed'. */
  error?: string | null
}

// ----------------------------------------------------------------------------
// Phase-4 relationship-graph query APIs (CASE-296)
// ----------------------------------------------------------------------------

/**
 * Params for `GET /api/document-store/documents/{id}/relationships`.
 *
 * Returns relationship documents (templates with `usage: 'relationship'`)
 * that point at (incoming) or from (outgoing) the given document.
 * Backed by Mongo indexes on `(template_id, data.source_ref)` and
 * `(template_id, data.target_ref)`.
 */
export interface DocumentRelationshipsParams {
  /** `incoming` | `outgoing` | `both`. Default `both`. */
  direction?: 'incoming' | 'outgoing' | 'both'
  /** Comma-separated relationship template values. Default: all. */
  template?: string
  /**
   * Only edges stored in this namespace. Default: edges in every namespace
   * the caller can read (an edge lives in its source's namespace, so a
   * document's incoming edges may sit elsewhere). Edge-type filter values
   * resolve in this namespace, or in the seed document's when omitted.
   */
  namespace?: string
  /** Default true — exclude inactive rel docs. */
  active_only?: boolean
  page?: number
  /** Default 50, capped at 500. */
  page_size?: number
  /**
   * Comma-separated optional inclusions. Currently supports:
   *   - `peers` — embeds a PeerProjection on each item (CASE-303 / CASE-343)
   */
  include?: string
}

/**
 * Compact projection of a peer entity document, returned on relationship
 * items when `?include=peers` is set: the peer's latest version.
 *
 * The fields surfaced in `data` and `metadata` are the peer template's
 * `header_fields` when it declares any; otherwise its `identity_fields`,
 * plus `title` and `doc_status` where the template declares them; and
 * `{title, doc_status}` for a template with neither (or one template-store
 * could not serve).
 */
export interface PeerProjection {
  document_id: string
  namespace: string
  template_id: string
  template_value?: string | null
  status: 'active' | 'inactive'
  /** Projected data fields, per the rule above. */
  data: Record<string, unknown>
  /**
   * Projected metadata fields. Only populated when the peer template's
   * `header_fields` references `metadata.custom.<name>` paths
   * (CASE-343). Shape is `{custom: {<name>: <value>, ...}}` when
   * present, otherwise null/undefined.
   */
  metadata?: { custom: Record<string, unknown> } | null
}

/** One node in a document-relationship traversal result (CASE-296). */
export interface DocumentTraverseNode {
  document_id: string
  template_id: string
  template_value?: string | null
  namespace: string
  /** Hops from the seed (1 = a direct neighbour). The seed itself is not a node. */
  depth: number
  /** Document_id of the relationship doc traversed to reach this node; every node has one, since the seed is not listed. */
  via_relationship?: string | null
  /** Chain of document_ids from seed (exclusive) to this node (inclusive). */
  path: string[]
}

/**
 * Response for `GET /api/document-store/documents/{id}/traverse`.
 *
 * BFS expansion through relationship documents, capped at depth=10 and
 * max_nodes=1000. `truncated` is true when reachable nodes were left unread
 * (see the field).
 */
export interface DocumentTraverseResponse {
  seed_document_id: string
  /** `outgoing` | `incoming` | `both`. */
  direction: string
  depth: number
  /** Relationship template values used to constrain traversal; empty = all. */
  types_filter: string[]
  nodes: DocumentTraverseNode[]
  total_nodes: number
  /** True when reachable nodes were left unread: the node cap was reached
   *  with endpoints left, or a hop's re-reads ran out while endpoints the
   *  caller cannot read took the room. Reaching `depth` does not set it. */
  truncated: boolean
}

/** Params for `GET /api/document-store/documents/{id}/traverse` (CASE-296). */
export interface DocumentTraverseParams {
  /** 1..10. Default 1. */
  depth?: number
  /** Comma-separated relationship template values. Default: all. */
  types?: string
  /** `outgoing` | `incoming` | `both`. Default `outgoing`. */
  direction?: 'outgoing' | 'incoming' | 'both'
  /**
   * Only edges stored in this namespace. Default: edges in every namespace
   * the caller can read (an edge lives in its source's namespace, so a
   * document's incoming edges may sit elsewhere). Edge-type filter values
   * resolve in this namespace, or in the seed document's when omitted.
   */
  namespace?: string
}

/**
 * Request for `POST /api/document-store/documents/migrate`.
 *
 * Re-pins every active document on `from_version` to `to_version`,
 * identity-preserving only — the two template versions must declare the same
 * identity_fields, or the operation is rejected (an identity-changing move is
 * a fork, not a migrate). No data transformation happens; per-document data
 * prep is the caller's job while the source version is still writable.
 */
export interface DocumentMigrateRequest {
  /** Template to migrate (canonical UUID or registered value/synonym). */
  template_id: string
  /** Source version documents are pinned to. May be inactive (frozen). */
  from_version: number
  /** Target version to re-pin to. Must be active. */
  to_version: number
  /**
   * Default true: report per-document readiness without writing. A dry-run
   * with failed === 0 guarantees a successful apply (barring concurrent writes).
   */
  dry_run?: boolean
}

/**
 * Bulk-first migrate result — HTTP 200, per-document outcome in
 * `results` (status `updated` or `error`). A problem with the request
 * itself is answered with a status and no `results`. When `dry_run` is
 * true the statuses are PROJECTED — nothing was written.
 */
export interface DocumentMigrateResponse extends BulkResponse {
  dry_run: boolean
  template_id: string
  from_version: number
  to_version: number
}

/**
 * Request for `POST /api/document-store/maintenance/rehash-identities`.
 *
 * One pass over ONE namespace. Requires admin permission on it.
 */
export interface RehashIdentitiesRequest {
  /** The namespace to scan. Required; there is no instance-wide mode. */
  namespace: string
  /**
   * Default true: report what would change without writing anything.
   * An apply recomputes the pass, so a dry run is a snapshot, not a plan.
   */
  dry_run?: boolean
  /**
   * Limit the pass to documents of these templates (template values, not
   * IDs or synonyms). Omit to scan every document in the namespace.
   */
  template_values?: string[]
}

/**
 * One document the rehash pass did not leave unchanged — or, on an apply, an
 * unchanged document whose Registry re-key did not answer `unchanged`, or
 * whose identity-values synonym was replaced or could not be.
 */
export interface RehashIdentitiesItem {
  document_id: string
  template_id: string
  template_value: string | null
  /**
   * `changed`: the hash differs and the pass can apply it.
   * `unchanged`: the stored hash is already right; listed only on an apply
   * whose Registry re-key for it did not answer `unchanged` (an earlier
   * apply's Registry leg had failed) — see `registry_status`.
   * `unresolved`: nothing to recompute the row's hash from — a referent
   * identity field with no stored resolution, or an identity field missing or
   * null on the row; left as is.
   * `collision`: another document converges on the same identity; reported,
   * never applied.
   * `error`: the template version could not be read, or an identity path the
   * template cannot classify.
   */
  status: 'changed' | 'unchanged' | 'unresolved' | 'collision' | 'error'
  old_hash: string | null
  new_hash: string | null
  detail: string | null
  /** Version rows rewritten; 0 on a dry run. */
  versions_updated: number
  /**
   * Outcome of the Registry re-key for this document: `rekeyed` or
   * `unchanged` on success; `not_found`, `conflict`, `error`, `missing` or
   * `error: <reason>` otherwise. Null on a dry run and for documents the pass
   * did not re-key.
   */
  registry_status: string | null
  /**
   * Outcome of replacing the document's identity-values synonym with one
   * holding the resolved ids: `replaced`, `unchanged` or `skipped` on success;
   * `not_found`, `conflict`, `error`, `missing` or `error: <reason>`
   * otherwise. Null on a dry run and for an edge type.
   */
  synonym_status: string | null
}

/** Documents that converge on one (template, identity hash). */
export interface RehashCollisionGroup {
  template_id: string
  identity_hash: string
  document_ids: string[]
}

/**
 * Result of the rehash pass. A dry run and an apply return the same shape.
 *
 * The call is synchronous: one request, one response, no job to poll, so
 * the duration grows with the namespace. Nothing is merged — documents that
 * would converge are reported as collisions and left untouched. An apply is
 * safe to re-run: read `registry_failed`, not only `applied`.
 */
export interface RehashIdentitiesResponse {
  namespace: string
  dry_run: boolean
  scanned: number
  changed: number
  unchanged: number
  unresolved: number
  collisions: number
  errors: number
  /**
   * Documents migrated completely: version rows rewritten AND the Registry
   * re-key succeeded. 0 on a dry run.
   */
  applied: number
  /**
   * Documents whose Registry re-key did not succeed, rewritten by this run or
   * an earlier one. Re-run the apply once the cause is fixed: every apply
   * re-sends the re-key for documents whose stored hash is already right.
   */
  registry_failed: number
  /**
   * Documents whose stored hash was already right but whose Registry claim
   * was not, re-keyed by this run.
   */
  registry_repaired: number
  /**
   * Documents whose identity-values synonym held a term or reference field's
   * submitted spelling and now holds its resolved id. 0 on a dry run.
   */
  synonyms_replaced: number
  /** Documents whose identity-values synonym could not be replaced. */
  synonyms_failed: number
  /**
   * Every scanned document except the unchanged ones; on an apply, also
   * unchanged documents whose Registry re-key did not answer `unchanged`,
   * or whose identity-values synonym was replaced or could not be.
   */
  items: RehashIdentitiesItem[]
  collision_groups: RehashCollisionGroup[]
  /** The pass does not update reporting; this says how to refresh it. */
  reporting_note: string
}
