import type { BulkResultItem, PaginatedResponse } from './common.js'

export interface TerminologyMetadata {
  source?: string
  source_url?: string
  version?: string
  language: string
  custom: Record<string, unknown>
}

export interface Terminology {
  terminology_id: string
  namespace: string
  value: string
  label: string
  description?: string
  case_sensitive: boolean
  allow_multiple: boolean
  mutable: boolean
  /** Reject (not just warn about) term writes whose names collide with
   * another term's value or name. */
  unique_names: boolean
  metadata: TerminologyMetadata
  status: 'active' | 'inactive'
  term_count: number
  created_at: string
  created_by?: string
  updated_at: string
  updated_by?: string
}

export interface CreateTerminologyRequest {
  value: string
  label: string
  description?: string
  namespace: string
  case_sensitive?: boolean
  allow_multiple?: boolean
  mutable?: boolean
  unique_names?: boolean
  metadata?: Partial<TerminologyMetadata>
  created_by?: string
  /** Pre-assigned terminology id, for restore and migration: the Registry uses it
   * as it is instead of generating one. */
  terminology_id?: string
}

export interface UpdateTerminologyRequest {
  value?: string
  label?: string
  /** Explicit null clears; omitted means unchanged. */
  description?: string | null
  case_sensitive?: boolean
  allow_multiple?: boolean
  mutable?: boolean
  unique_names?: boolean
  metadata?: Partial<TerminologyMetadata>
  updated_by?: string
}

export type TerminologyListResponse = PaginatedResponse<Terminology>

/** Legacy per-language label shape, accepted at the API edge and served
 * as a derived projection; stored terms carry TermName entries instead. */
export interface TermTranslation {
  language: string
  label: string
  description?: string
}

/** One name of a term — the unified naming model. Every name resolves in
 * validation exactly like the term's value. */
export interface TermName {
  value: string
  /** Name type from the extensible _NAME_TYPES terminology
   * (e.g. 'INN', 'TRADE_GLOBAL', 'CODE'); null/absent = untyped synonym. */
  type?: string | null
  /** ISO 639-1 language code for language-specific names. */
  language?: string | null
  description?: string | null
  /** Where this name came from (e.g. 'RTiS', 'OBO:hasExactSynonym'). */
  source?: string | null
  /** At most one preferred name per (type, language) group. */
  preferred?: boolean
}

export interface Term {
  term_id: string
  namespace: string
  terminology_id: string
  terminology_value?: string
  value: string
  names: TermName[]
  /** Derived projection: every name's value, flat. */
  aliases: string[]
  label?: string
  description?: string
  sort_order: number
  parent_term_id?: string
  /** Derived projection: language-bearing, untyped names. */
  translations: TermTranslation[]
  metadata: Record<string, unknown>
  status: 'active' | 'deprecated' | 'inactive'
  deprecated_reason?: string
  replaced_by_term_id?: string
  created_at: string
  created_by?: string
  updated_at: string
  updated_by?: string
}

export interface CreateTermRequest {
  value: string
  names?: TermName[]
  /** Legacy shape: plain strings become untyped names. */
  aliases?: string[]
  label?: string
  description?: string
  sort_order?: number
  parent_term_id?: string
  /** Legacy shape: entries become language-bearing names. */
  translations?: TermTranslation[]
  metadata?: Record<string, unknown>
  created_by?: string
  /** Pre-assigned term id, for restore and migration: the Registry uses it as it
   * is instead of generating one. */
  term_id?: string
}

/** A term's value is its identity and cannot be updated: create the new
 * term, then deprecate the old one with replaced_by_term_id (or merge it). */
export interface UpdateTermRequest {
  /** Full replacement of the names list; mutually exclusive with the
   * legacy aliases/translations fields. Pass [] to remove all names
   * (null is rejected). */
  names?: TermName[]
  /** Legacy update: replaces only the untyped, language-less names. */
  aliases?: string[]
  /** Explicit null clears (display falls back to the value); omitted
   * means unchanged — RFC 7396 semantics, like document PATCH. */
  label?: string | null
  /** Explicit null clears; omitted means unchanged. */
  description?: string | null
  /** Explicit null resets to 0; omitted means unchanged. */
  sort_order?: number | null
  /** Explicit null detaches from the parent; omitted means unchanged. */
  parent_term_id?: string | null
  /** Legacy update: replaces only the language-bearing, untyped names. */
  translations?: TermTranslation[]
  metadata?: Record<string, unknown>
  updated_by?: string
}

export interface DeprecateTermRequest {
  reason: string
  replaced_by_term_id?: string
  updated_by?: string
}

export interface TermListResponse extends PaginatedResponse<Term> {
  terminology_id: string
  terminology_value: string
}

/** A term as a JSON export writes it and an import reads it. A parent
 * and a replacement travel by value: an import mints fresh ids, so the
 * import resolves these values inside the imported terminology. */
export interface ExportedTerm {
  value: string
  label?: string
  description?: string | null
  sort_order?: number
  /** The import recreates it: a deprecated or inactive term is created,
   * then deprecated or deactivated. */
  status?: 'active' | 'deprecated' | 'inactive'
  names?: TermName[]
  metadata?: Record<string, unknown>
  parent_term_value?: string
  deprecated_reason?: string | null
  replaced_by_term_value?: string
}

export interface ImportTerminologyRequest {
  terminology: CreateTerminologyRequest
  terms: Array<CreateTermRequest | ExportedTerm>
  // The wire key is `relations` (matches def-store import service:
  // `data.get("relations", [])` in import_export.py). The previous
  // `relationships?` key was a latent client-side bug — payloads sent
  // under that key were silently dropped on the backend.
  relations?: Array<{
    source_term_value: string
    target_term_value: string
    relation_type: string
    metadata?: Record<string, unknown>
    /** Set by an export on a relation to a term of another terminology;
     * the import counts such a relation as dropped. */
    source_terminology_id?: string
    target_terminology_id?: string
    /** @deprecated Not read by the import. */
    target_terminology_value?: string
  }>
  /** Sent as query parameters, which is where the import route reads them. */
  options?: {
    skip_duplicates?: boolean
    update_existing?: boolean
    /** Terms per MongoDB batch (default 1000). */
    batch_size?: number
    /** Terms per Registry call (default 100); lower it if large imports time out. */
    registry_batch_size?: number
  }
}

/**
 * A CSV import of one terminology (`DefStoreService.importTerminologyCsv`).
 * The CSV's columns are value, label, description, sort_order, status,
 * metadata and names (a JSON list, as a JSON export carries them);
 * `column_mapping` ({csv_column: term_field}) names other headers
 * onto those fields, e.g. `{ Code: 'value', Name: 'label' }`. A column it does
 * not name keeps its own name. The import is extend-only.
 */
export interface ImportTerminologyCsvRequest {
  terminology_value: string
  terminology_label?: string
  csv_content: string
  column_mapping?: Record<string, string>
  /** Sent as query parameters. `namespace` is required unless the API key
   * is scoped to one namespace. */
  options?: {
    namespace?: string
    skip_duplicates?: boolean
    update_existing?: boolean
    batch_size?: number
    registry_batch_size?: number
  }
}

/**
 * The terminology an import created or extended — a summary, not the full
 * terminology. `status` is `created`, or `exists` when the import added terms
 * to an existing terminology; `differs` then lists the flags the file sets
 * differently (reported, not applied).
 */
export interface ImportedTerminologySummary {
  terminology_id: string
  value: string
  label: string
  status: 'created' | 'exists'
  differs?: Record<string, { file: unknown; stored: unknown }>
}

/**
 * The terminology as an export describes it: its definition, not its stored
 * state (no id, status, term count or timestamps). Import accepts it back.
 */
export interface ExportedTerminology {
  value: string
  label: string
  description?: string | null
  namespace: string
  case_sensitive: boolean
  allow_multiple: boolean
  mutable: boolean
  unique_names: boolean
  /** Present with includeMetadata. */
  metadata?: {
    source?: string | null
    source_url?: string | null
    version?: string | null
    language?: string | null
    custom?: Record<string, unknown>
  }
}

export interface ExportTerminologyResponse {
  terminology: ExportedTerminology
  terms: ExportedTerm[]
  export_date: string
  // Wire fields from def-store's _export_json (import_export.py): the format
  // tag is `format`, not `export_format`; `version` is the export schema
  // version; `relations` is present only when the export pulled any term
  // relations (includeRelations).
  format: string
  version: string
  relations?: Array<{
    source_term_value: string
    target_term_value: string
    relation_type: string
    metadata?: Record<string, unknown>
    source_terminology_id?: string
    target_terminology_id?: string
  }>
}

export interface ValidateValueRequest {
  /** The terminology: its canonical id, value, `ns:VALUE` or a Registry
   * synonym, resolved in the request's `namespace`. */
  terminology_id: string
  value: string
}

export interface ValidateValueResponse {
  valid: boolean
  terminology_id: string
  terminology_value: string
  value: string
  matched_term?: Term
  matched_via?: 'value' | 'alias'
  /** The exact name that matched (set when matched_via is 'alias'),
   * with its type and language. */
  matched_name?: TermName
  /** How many distinct terms bear the submitted value; more than 1 means
   * the name is ambiguous and matched_term is merely the first bearer in
   * storage order. */
  matches?: number
  /** Every bearer of the name, populated when matches > 1. */
  candidates?: TermMatchCandidate[]
  suggestion?: Term
  error?: string
  /** Why the value is not valid: term_not_found (no active term bears it),
   * not_found (no such terminology), ambiguous_terminology (the terminology
   * value names several), invalid_request (no namespace to resolve the
   * identifier in). */
  error_code?: 'term_not_found' | 'not_found' | 'ambiguous_terminology' | 'invalid_request' | null
}

/** One bearer of an ambiguous value or name. */
export interface TermMatchCandidate {
  term: Term
  /** The name that matched; null when the term's own value matched. */
  matched_name: TermName | null
}

/** One ranked hit from the term search (typeahead) surface. */
export interface TermSearchHit {
  term: Term
  /** The exact string that matched. */
  matched_value: string
  matched_via: 'value' | 'label' | 'alias'
  /** The name that matched, with type and language (alias hits only). */
  matched_name?: TermName | null
  rank: number
  /** rollup 'root' only: the term that actually matched, when `term` was
   * replaced by its root ancestor. */
  matched_term?: Term | null
}

export interface TermSearchResponse {
  query: string
  mode: string
  rollup: string
  items: TermSearchHit[]
  total_matched: number
}

/** Policy + desired term set for a terminology snapshot reconcile. */
export interface ReconcileTerminologyRequest {
  /** The complete desired term set, keyed by value. */
  terms: CreateTermRequest[]
  /** 'ignore' (default) counts absent active terms; 'deprecate' retires them. */
  on_missing?: 'ignore' | 'deprecate'
  /** Absent value -> successor value (may itself be new in the snapshot). */
  successors?: Record<string, string>
  deprecation_reason?: string
  /** true (default): return the plan, write nothing. */
  dry_run?: boolean
}

export interface ReconcileCounts {
  created: number
  updated: number
  unchanged: number
  deprecated: number
  missing_ignored: number
  /** Creates found already done (e.g. by a concurrent writer) — not errors. */
  skipped: number
  errors: number
}

export interface ReconcileTerminologyResponse {
  dry_run: boolean
  terminology_id: string
  terminology_value: string
  counts: ReconcileCounts
  /** Rows for creates, updates, deprecations and errors — unchanged terms
   * are counted, not listed. */
  results: BulkResultItem[]
  total_submitted: number
  total_existing_active: number
}

export interface BulkValidateRequest {
  items: ValidateValueRequest[]
}

export interface BulkValidateResponse {
  results: ValidateValueResponse[]
  total: number
  valid_count: number
  invalid_count: number
}

// ---- Audit Log ----

export type AuditAction = 'created' | 'updated' | 'deprecated' | 'deleted' | 'restored' | 'merged'

export interface AuditLogEntry {
  /** Namespace the change was recorded in. */
  namespace: string
  /** The term changed; equals terminology_id on a terminology-level entry. */
  term_id: string
  terminology_id: string
  action: AuditAction
  changed_at: string
  changed_by: string | null
  changed_fields: string[]
  previous_values: Record<string, unknown>
  new_values: Record<string, unknown>
  comment: string | null
}

export interface AuditLogResponse {
  items: AuditLogEntry[]
  total: number
  page: number
  page_size: number
}
