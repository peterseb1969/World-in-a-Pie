import { seg } from '../utils/path.js'
import { BaseService } from './base.js'
import type { BulkResponse, BulkResultItem } from '../types/common.js'
import type {
  Terminology,
  TerminologyListResponse,
  CreateTerminologyRequest,
  UpdateTerminologyRequest,
  Term,
  TermListResponse,
  CreateTermRequest,
  UpdateTermRequest,
  DeprecateTermRequest,
  ImportTerminologyRequest,
  ImportTerminologyCsvRequest,
  ImportedTerminologySummary,
  ExportTerminologyResponse,
  ValidateValueRequest,
  ValidateValueResponse,
  BulkValidateRequest,
  BulkValidateResponse,
  TermSearchResponse,
  ReconcileTerminologyRequest,
  ReconcileTerminologyResponse,
  AuditAction,
  AuditLogResponse,
} from '../types/terminology.js'
import type {
  TermRelation,
  TermRelationListResponse,
  CreateTermRelationRequest,
  DeleteTermRelationRequest,
  TraversalResponse,
} from '../types/ontology.js'

export class DefStoreService extends BaseService {
  constructor(transport: import('../http.js').FetchTransport) {
    super(transport, '/api/def-store')
  }

  // ---- Terminologies ----

  async listTerminologies(params?: {
    page?: number
    page_size?: number
    status?: string
    value?: string
    namespace?: string
    sort_by?: string
    sort_order?: 'asc' | 'desc'
  }): Promise<TerminologyListResponse> {
    return this.get('/terminologies', params)
  }

  /**
   * `namespace` scopes a value-form identifier (the terminology's value) for
   * a key that can see several namespaces; a UUID needs none.
   */
  async getTerminology(id: string, options?: { namespace?: string }): Promise<Terminology> {
    return this.get(`/terminologies/${seg(id)}`, options?.namespace !== undefined ? { namespace: options.namespace } : undefined)
  }

  async createTerminology(data: CreateTerminologyRequest): Promise<BulkResultItem> {
    return this.bulkWriteOne('/terminologies', data)
  }

  async createTerminologies(data: CreateTerminologyRequest[]): Promise<BulkResponse> {
    return this.bulkWrite('/terminologies', data)
  }

  /** `namespace` scopes a value-form or synonym `id`; a canonical id needs none. */
  async updateTerminology(id: string, data: UpdateTerminologyRequest, namespace?: string): Promise<BulkResultItem> {
    return this.bulkWriteOne('/terminologies', { ...data, terminology_id: id }, 'PUT', { namespace })
  }

  async deleteTerminology(id: string, options?: {
    force?: boolean
    hardDelete?: boolean
    /** Scopes a value-form or synonym `id`; a canonical id needs none. */
    namespace?: string
  }): Promise<BulkResultItem> {
    return this.bulkWriteOne('/terminologies', {
      id,
      force: options?.force,
      hard_delete: options?.hardDelete,
    }, 'DELETE', { namespace: options?.namespace })
  }

  // ---- Terms ----

  async listTerms(terminologyId: string, params?: {
    page?: number
    page_size?: number
    status?: string
    search?: string
    namespace?: string
    sort_by?: string
    sort_order?: 'asc' | 'desc'
  }): Promise<TermListResponse> {
    return this.get(`/terminologies/${seg(terminologyId)}/terms`, params)
  }

  /**
   * Snapshot reconcile: make the terminology match the submitted full
   * term set. dry_run defaults to TRUE server-side — the response is the
   * plan (created / updated with changed fields / deprecated / errors;
   * unchanged terms counted, not listed); pass dry_run: false to apply.
   * Absent active terms are deprecated (never deleted) only under
   * on_missing: 'deprecate'. label and names are authoritative;
   * description and parent_term_id change only when an item names them
   * (an explicit null clears them, omitted keeps them), and sort_order only
   * when an item names it (0 included; it takes no null). Reconcile never
   * reactivates retired terms.
   */
  async reconcileTerminology(
    terminologyId: string,
    request: ReconcileTerminologyRequest,
    options?: { namespace?: string },
  ): Promise<ReconcileTerminologyResponse> {
    return this.post(
      `/terminologies/${seg(terminologyId)}/reconcile`,
      request,
      options,
    )
  }

  /**
   * Ranked term search — the typeahead surface. Searches value, label and
   * every name; each hit carries the matched string, where it matched
   * (with the name's type for alias hits) and a rank (exact > prefix >
   * word-start > substring, then value > label > preferred name > name).
   * Always case-insensitive and literal. Exact mode returns every
   * candidate up to `limit` (the ambiguity-inspection surface); rollup 'root' replaces
   * each hit with its root is_a ancestor so a trade name returns the
   * molecule.
   */
  async searchTerms(query: string, options?: {
    terminology?: string
    namespace?: string
    mode?: 'exact' | 'prefix' | 'word-start' | 'substring'
    limit?: number
    statuses?: string
    rollup?: 'none' | 'root'
  }): Promise<TermSearchResponse> {
    return this.get('/terms/search', { q: query, ...options })
  }

  /**
   * Term identifiers accept a canonical UUID, the fully qualified
   * 'ns:terminology:value' form, or — with the terminology option set —
   * the opaque raw term value (never colon-parsed). The ambiguous
   * 2-part 'TERMINOLOGY:VALUE' shorthand is rejected (422).
   */
  async getTerm(termId: string, options?: {
    namespace?: string
    terminology?: string
  }): Promise<Term> {
    return this.get(`/terms/${seg(termId)}`, options)
  }

  async createTerm(
    terminologyId: string,
    data: CreateTermRequest,
    options: { namespace: string },
  ): Promise<BulkResultItem> {
    // bulkWriteOne carries error_code and details (e.g. already_exists) onto the thrown error.
    return this.bulkWriteOne(`/terminologies/${seg(terminologyId)}/terms`, data, 'POST', {
      namespace: options.namespace,
    })
  }

  async createTerms(
    terminologyId: string,
    terms: CreateTermRequest[],
    options: { namespace: string; batch_size?: number; registry_batch_size?: number },
  ): Promise<BulkResponse> {
    return this.post(`/terminologies/${seg(terminologyId)}/terms`, terms, options)
  }

  /**
   * Term write identifiers accept a canonical UUID, the fully qualified
   * 'ns:terminology:value' form, or — with the terminology option set —
   * the opaque raw term value (never colon-parsed). The ambiguous
   * 2-part 'TERMINOLOGY:VALUE' shorthand is rejected (422).
   */
  async updateTerm(termId: string, data: UpdateTermRequest, options?: {
    namespace?: string
    terminology?: string
  }): Promise<BulkResultItem> {
    return this.bulkWriteOne('/terms', { ...data, term_id: termId }, 'PUT', options)
  }

  /**
   * The terminology option scopes term_id AND replaced_by_term_id — a
   * replacement lives in the same vocabulary; a cross-terminology
   * pointer must be a UUID or fully qualified.
   */
  async deprecateTerm(termId: string, data: DeprecateTermRequest, options?: {
    namespace?: string
    terminology?: string
  }): Promise<BulkResultItem> {
    return this.bulkWriteOne('/terms/deprecate', { ...data, term_id: termId }, 'POST', options)
  }

  /**
   * Absorb one term into another of the same terminology. From then on the
   * absorbed term's value and names resolve to the survivor — in
   * validation, in new documents and through the Registry. The absorbed
   * term is deprecated (replaced_by = survivor); existing documents keep
   * its id. Reading the absorbed id afterwards (getTerm) returns the
   * survivor; the absorbed term itself, deprecated, appears in
   * listTerms of its terminology. A merge that cannot complete changes nothing. The result's
   * `details` list `names_added` and any `name_collisions` with a third
   * term. The terminology option scopes both ids.
   */
  async mergeTerms(survivorTermId: string, absorbedTermId: string, options?: {
    reason?: string
    namespace?: string
    terminology?: string
  }): Promise<BulkResultItem> {
    return this.bulkWriteOne('/terms/merge', {
      survivor_term_id: survivorTermId,
      absorbed_term_id: absorbedTermId,
      reason: options?.reason,
    }, 'POST', { namespace: options?.namespace, terminology: options?.terminology })
  }

  async deleteTerm(termId: string, options?: {
    hardDelete?: boolean
    namespace?: string
    terminology?: string
  }): Promise<BulkResultItem> {
    return this.bulkWriteOne('/terms', {
      id: termId,
      hard_delete: options?.hardDelete,
    }, 'DELETE', { namespace: options?.namespace, terminology: options?.terminology })
  }

  // ---- Import/Export ----

  async importTerminology(data: ImportTerminologyRequest): Promise<{
    terminology: ImportedTerminologySummary
    terms_result: BulkResponse
    // The wire key is `relations_result` (import_export.py sets it only when
    // the payload carried relations), matching the platform's post-2eeb872
    // "relation" = term-ontology-edge terminology. The old `relationships_result`
    // was undefined on every response that did include relation stats.
    relations_result?: {
      total: number; created: number; skipped: number; errors: number; error_samples: string[]
      /** Relations whose ends are not both terms of the imported
       * terminology; created + skipped + errors + dropped === total. */
      dropped: number; dropped_samples: Array<{ index: number; reason: string }>
    }
    /** Present when the import created terms the file marks deprecated
     * or inactive; a failed step leaves the term active and is listed. */
    lifecycle_result?: {
      deprecated: number; deactivated: number; errors: Array<{ value: string; error: string }>
    }
  }> {
    // The route reads the options from query parameters only; in the body they
    // would be ignored.
    const { options, ...body } = data
    return this.post('/import-export/import', body, options)
  }

  /** Import a terminology's terms from CSV text (see ImportTerminologyCsvRequest).
   * Answers as importTerminology does. */
  async importTerminologyCsv(
    data: ImportTerminologyCsvRequest,
  ): ReturnType<DefStoreService['importTerminology']> {
    const { options, ...body } = data
    return this.post('/import-export/import', body, { ...options, format: 'csv' })
  }

  async exportTerminology(
    terminologyId: string,
    options?: {
      format?: 'json' | 'csv'
      includeInactive?: boolean
      includeRelations?: boolean
      includeMetadata?: boolean
      languages?: string[]
    },
  ): Promise<ExportTerminologyResponse | string> {
    const format = options?.format ?? 'json'
    // CSV comes back as text/csv: read it as text, or the JSON parse fails
    // and the call resolves to undefined.
    return this.transport.request('GET', `${this.basePath}/import-export/export/${seg(terminologyId)}`, {
      params: {
        format,
        include_inactive: options?.includeInactive,
        include_relations: options?.includeRelations,
        include_metadata: options?.includeMetadata,
        languages: options?.languages,
      },
      responseType: format === 'csv' ? 'text' : 'json',
    })
  }

  async importOntology(
    data: Record<string, unknown>,
    options: {
      namespace: string
      terminology_value?: string
      terminology_label?: string
      prefix_filter?: string
      include_deprecated?: boolean
      max_synonyms?: number
      batch_size?: number
      registry_batch_size?: number
      relation_batch_size?: number
      skip_duplicates?: boolean
      update_existing?: boolean
    },
  ): Promise<{
    terminology: { terminology_id: string; value: string; label: string; status: string }
    terms: { total: number; created: number; skipped: number; errors: number }
    relations: {
      total: number; created: number; skipped: number; errors: number
      predicate_distribution: Record<string, number>
      error_samples: string[]
    }
    elapsed_seconds: number
  }> {
    return this.post('/import-export/import-ontology', data, options)
  }

  // ---- Validation ----

  /** `namespace` is where a terminology value or synonym resolves; needed
   * when the key has several namespaces. */
  async validateValue(
    data: ValidateValueRequest, options?: { namespace?: string },
  ): Promise<ValidateValueResponse> {
    return this.post('/validate', data, options)
  }

  async bulkValidate(
    data: BulkValidateRequest, options?: { namespace?: string },
  ): Promise<BulkValidateResponse> {
    return this.post('/validate/bulk', data, options)
  }

  // ---- Ontology / Term Relations ----
  //
  // The platform renamed this surface in WIP commit 2eeb872 (Phase 0 of
  // the document-relationships work, 2026-04-25): "relationship" now
  // refers to document-to-document edges; "relation" / "term-relation"
  // refers to the term-ontology edges (is_a, part_of, ...). HTTP path,
  // wire field, and these client method names all moved together — no
  // backward-compat aliases.

  async listTermRelations(params: {
    term_id: string
    direction?: string
    relation_type?: string
    namespace?: string
    /** Scopes a value-form term_id as the opaque raw value (never colon-parsed). */
    terminology?: string
    page?: number
    page_size?: number
  }): Promise<TermRelationListResponse> {
    return this.get('/ontology/term-relations', params)
  }

  async listAllTermRelations(params?: {
    namespace?: string
    relation_type?: string
    status?: string
    page?: number
    page_size?: number
  }): Promise<TermRelationListResponse> {
    return this.get('/ontology/term-relations/all', params)
  }

  async createTermRelations(items: CreateTermRelationRequest[], namespace: string): Promise<BulkResponse> {
    return this.post('/ontology/term-relations', items, { namespace })
  }

  async deleteTermRelations(items: DeleteTermRelationRequest[], namespace: string): Promise<BulkResponse> {
    return this.del('/ontology/term-relations', items, { namespace })
  }

  async getAncestors(termId: string, params: {
    relation_type?: string
    /** Required: the service answers 422 without it. */
    namespace: string
    /** Scopes a value-form termId as the opaque raw value (never colon-parsed). */
    terminology?: string
    max_depth?: number
  }): Promise<TraversalResponse> {
    return this.get(`/ontology/terms/${seg(termId)}/ancestors`, params)
  }

  async getDescendants(termId: string, params: {
    relation_type?: string
    /** Required: the service answers 422 without it. */
    namespace: string
    terminology?: string
    max_depth?: number
  }): Promise<TraversalResponse> {
    return this.get(`/ontology/terms/${seg(termId)}/descendants`, params)
  }

  async getParents(termId: string, params: {
    relation_type?: string
    /** Required: the service answers 422 without it. */
    namespace: string
    terminology?: string
  }): Promise<TermRelation[]> {
    return this.get(`/ontology/terms/${seg(termId)}/parents`, params)
  }

  async getChildren(termId: string, params: {
    relation_type?: string
    /** Required: the service answers 422 without it. */
    namespace: string
    terminology?: string
  }): Promise<TermRelation[]> {
    return this.get(`/ontology/terms/${seg(termId)}/children`, params)
  }

  // ---- Audit Log ----

  async getTerminologyAuditLog(terminologyId: string, params?: {
    action?: AuditAction
    /** Scopes a value-form or synonym `terminologyId`; a canonical id needs none. */
    namespace?: string
    page?: number
    page_size?: number
  }): Promise<AuditLogResponse> {
    return this.get(`/audit/terminologies/${seg(terminologyId)}`, params)
  }

  async getTermAuditLog(termId: string, params?: {
    action?: AuditAction
    namespace?: string
    /** Scopes a value-form termId as the opaque raw value (never colon-parsed). */
    terminology?: string
    page?: number
    page_size?: number
  }): Promise<AuditLogResponse> {
    return this.get(`/audit/terms/${seg(termId)}`, params)
  }

  async getRecentAuditLog(params?: {
    action?: AuditAction
    page?: number
    page_size?: number
  }): Promise<AuditLogResponse> {
    return this.get('/audit/', params)
  }
}
