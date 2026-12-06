// Which served schema each of @wip/client's exported types describes, for
// tests/types-match-schemas.test.ts. A type whose name is a component of
// exactly one service needs no entry. Every exception names its reason: an
// exception is a decision that the two sides differ on purpose.

export const SERVICES = ['registry', 'def-store', 'template-store', 'document-store', 'reporting-sync'] as const

export interface Mapping {
  /** `service#Component`, or `service METHOD /path` for an operation's query parameters. */
  target: string
  /** Fields the schema has and the client type leaves out, each with why. */
  omit?: Record<string, string>
  /** Fields the client type has and the schema does not, each with why. */
  extra?: Record<string, string>
}

const BY_ARGUMENT = 'the client method takes it as its own argument'
const PATH = 'a path parameter, which the client method fills in'
const RETIRED = 'retired: the server refuses a request that sets it (400)'

export const MAPPED: Record<string, Mapping> = {
  // common.ts
  ApiError: { target: 'registry#HTTPValidationError' },

  // terminology.ts
  Terminology: { target: 'def-store#TerminologyResponse' },
  Term: { target: 'def-store#TermResponse' },
  CreateTerminologyRequest: { target: 'def-store#CreateTerminologyRequest' },
  UpdateTerminologyRequest: { target: 'def-store#UpdateTerminologyItem', omit: { terminology_id: BY_ARGUMENT } },
  CreateTermRequest: { target: 'def-store#CreateTermRequest' },
  UpdateTermRequest: { target: 'def-store#UpdateTermItem', omit: { term_id: BY_ARGUMENT } },
  DeprecateTermRequest: { target: 'def-store#DeprecateTermItem', omit: { term_id: BY_ARGUMENT } },
  ReconcileTerminologyRequest: { target: 'def-store#ReconcileRequest' },
  ReconcileTerminologyResponse: { target: 'def-store#ReconcileResponse' },

  // template.ts
  Template: { target: 'template-store#TemplateResponse' },
  UpdateTemplateRequest: { target: 'template-store#UpdateTemplateItem', omit: { template_id: BY_ARGUMENT } },

  // document.ts
  Document: {
    target: 'document-store#DocumentResponse',
    extra: {
      peer: 'set only on the rows of GET /documents/{id}/relationships?include=peers (RelationshipItem)',
      peer_error_code: 'set only on the rows of GET /documents/{id}/relationships (RelationshipItem)',
      peer_error: 'set only on the rows of GET /documents/{id}/relationships (RelationshipItem)',
    },
  },
  CreateDocumentRequest: { target: 'document-store#DocumentCreateRequest' },
  DocumentQueryParams: { target: 'document-store GET /api/document-store/documents' },
  DocumentValidationResponse: { target: 'document-store#ValidationResponse' },
  PatchDocumentRequest: { target: 'document-store#PatchDocumentItem' },
  ValidateDocumentRequest: { target: 'document-store#ValidationRequest' },
  ValidateDocumentsRequest: { target: 'document-store#BulkValidationRequest' },
  TableViewParams: { target: 'document-store GET /api/document-store/table/{template_id}' },
  TemplateFacetsParams: { target: 'document-store GET /api/document-store/documents/template-facets' },
  ImportDocumentsOptions: {
    target: 'document-store#Body_import_documents_api_document_store_import_post',
    omit: { file: BY_ARGUMENT },
  },
  DocumentRelationshipsParams: { target: 'document-store GET /api/document-store/documents/{document_id}/relationships' },
  DocumentTraverseNode: { target: 'document-store#TraverseNode' },
  DocumentTraverseResponse: { target: 'document-store#TraverseResponse' },
  DocumentTraverseParams: { target: 'document-store GET /api/document-store/documents/{document_id}/traverse' },
  RehashIdentitiesItem: { target: 'document-store#RehashItemResponse' },
  DocumentMigrateResponse: {
    target: 'document-store#DocumentMigrateResponse',
    extra: { skipped: 'optional on the shared BulkResponse it extends; migrate never sends it' },
  },

  // file.ts
  FileEntity: { target: 'document-store#FileResponse' },
  FileQueryParams: { target: 'document-store GET /api/document-store/files' },
  FileUploadMetadata: {
    target: 'document-store#Body_upload_file_api_document_store_files_post',
    omit: {
      file: BY_ARGUMENT,
      namespace: BY_ARGUMENT,
      file_id: 'pre-assigned ids are for restore, which uploads through the backup job, not this client',
    },
  },
  UpdateFileMetadataRequest: { target: 'document-store#UpdateFileItem', omit: { file_id: BY_ARGUMENT } },

  // registry.ts
  Namespace: { target: 'registry#NamespaceResponse' },
  NamespaceStats: { target: 'registry#NamespaceStatsResponse' },
  IdAlgorithmConfig: { target: 'registry#IdAlgorithmWrite' },
  CreateNamespaceRequest: { target: 'registry#NamespaceCreate' },
  UpdateNamespaceRequest: { target: 'registry#NamespaceUpdate' },
  RegistryEntry: { target: 'registry#BrowseEntryItem' },
  RegistrySourceInfo: { target: 'registry#SourceInfo' },
  RegistrySynonym: { target: 'registry#Synonym' },
  RegistryEntryFull: { target: 'registry#EntryDetailResponse' },
  RegistryByTermHit: { target: 'registry#SearchResult' },
  SynonymResult: { target: 'registry#AddSynonymResponse' },
  MergeResult: { target: 'registry#MergeResponse' },
  DeactivateEntryResult: { target: 'registry#DeleteResponse' },
  RegistryLookupResponse: { target: 'registry#LookupResponse' },
  RegistryLookupCandidate: { target: 'registry#LookupCandidate' },
  RegistryBrowseParams: { target: 'registry GET /api/registry/entries' },
  RegistrySearchResult: { target: 'registry#UnifiedSearchResultItem' },
  RegistrySearchResponse: { target: 'registry#UnifiedSearchResponse' },
  RegistrySearchParams: { target: 'registry GET /api/registry/entries/search' },
  AddSynonymRequest: { target: 'registry#AddSynonymItem' },
  RemoveSynonymRequest: { target: 'registry#RemoveSynonymItem' },
  MergeRequest: {
    target: 'registry#MergeItem',
    omit: { owner_merge: "set only by the service that owns the entries, inside its own merge (terms merge through def-store's mergeTerms)" },
  },
  Grant: { target: 'registry#GrantResponse' },
  CreateGrantRequest: { target: 'registry#GrantCreate' },
  ActivateGrantRequest: { target: 'registry#GrantActivate' },
  RevokeGrantRequest: { target: 'registry#GrantRevoke' },
  GrantBulkResult: { target: 'registry#GrantBulkResultItem' },
  GrantActivateResult: { target: 'registry#GrantActivateBulkResultItem' },
  GrantRevokeResult: { target: 'registry#GrantRevokeBulkResultItem' },
  ListAllGrantsParams: { target: 'registry GET /api/registry/grants' },
  APIKeyInfo: { target: 'registry#APIKeyResponse' },
  CreateAPIKeyRequest: { target: 'registry#APIKeyCreateRequest' },
  CreateAPIKeyResponse: { target: 'registry#APIKeyCreatedResponse' },
  UpdateAPIKeyRequest: { target: 'registry#APIKeyUpdateRequest' },
  ListAPIKeysParams: { target: 'registry GET /api/registry/api-keys' },
  NamespaceReserve: { target: 'registry#NamespaceReserveRequest' },
  NamespaceReservation: { target: 'registry#ReservationResponse' },
  AddAPIKeyNamespaceRequest: { target: 'registry#NamespaceAddRequest' },
  Attachment: { target: 'registry#AttachmentResponse' },
  AttachmentBulkResult: { target: 'registry#AttachmentBulkResultItem' },
  ListAttachmentsParams: { target: 'registry GET /api/registry/attachments' },
  SystemArchiveScope: { target: 'registry#ArchiveScope' },
  SystemBackupOptions: { target: 'registry POST /api/registry/system-backup' },
  SystemRestoreSkipped: { target: 'registry#SkippedRecord' },
  SystemRestoreRecordReport: { target: 'registry#RecordReport' },

  // ontology.ts
  TermRelation: { target: 'def-store#TermRelationResponse' },

  // reporting.ts
  ReportQueryParams: { target: 'reporting-sync#ReportQuery' },
  BatchSyncRequest: {
    target: 'reporting-sync POST /api/reporting-sync/sync/batch/{template_value}',
    extra: { template_value: PATH },
  },
  IntegrityIssue: { target: 'reporting-sync#IntegrityIssue' },
  IntegritySummary: { target: 'reporting-sync#IntegritySummary' },
  IntegrityCheckResult: { target: 'reporting-sync#AggregatedIntegrityResult' },
  SearchResult: { target: 'reporting-sync#SearchResult' },
  SearchResponse: { target: 'reporting-sync#SearchResponse' },
  ViewRowsParams: { target: 'reporting-sync#ViewRowsRequest' },

  // backup.ts
  NamespaceIntegrityIssue: { target: 'document-store#IntegrityIssue' },
  NamespaceIntegritySummary: { target: 'document-store#IntegritySummary' },
  ValidateNamespaceParams: { target: 'document-store POST /api/document-store/backup/namespaces/{namespace}/validate' },
  RestoreOptions: { target: 'document-store#RestoreFromJobRequest' },
  ListBackupJobsParams: { target: 'document-store GET /api/document-store/backup/jobs' },
  BackupRequest: {
    target: 'document-store#BackupRequest',
    omit: {
      include_inactive: RETIRED,
      skip_closure: RETIRED,
      skip_synonyms: RETIRED,
      latest_only: RETIRED,
      template_prefixes: RETIRED,
      dry_run: RETIRED,
    },
  },
}

const UNTYPED = 'the route answers an object the spec does not type, so there is nothing to compare with'
const FREE_FORM = 'it describes the contents of a field the spec types as a free-form object'

export const CLIENT_ONLY: Record<string, string> = {
  // common.ts
  BulkResponse: 'generic envelope: each bulk route answers its own component, compared through its item type',
  BulkResultItem: 'generic per-item result: each service has its own bulk item component',
  PaginatedResponse: 'generic list envelope: each list route answers its own component',

  // terminology.ts
  ExportedTerm: UNTYPED,
  ExportedTerminology: UNTYPED,
  ExportTerminologyResponse: UNTYPED,
  ImportTerminologyRequest: 'the import route reads a file or a JSON body the spec does not type',
  ImportTerminologyCsvRequest: 'the CSV import is the same untyped JSON body, with format=csv',
  ImportedTerminologySummary: UNTYPED,

  // template.ts
  CrossVersionView: FREE_FORM,
  TemplateUpdateResponse: 'no route answers with it: template writes answer TemplateBulkResponse',
  TemplateVersionImpact: FREE_FORM,
  TemplateMigrationOffer: FREE_FORM,
  TemplateVersionEventDetails: FREE_FORM,

  // document.ts
  TermReference: FREE_FORM,
  Reference: FREE_FORM,
  DocumentCreateResponse: 'deprecated: no route answers with it (document writes answer DocumentBulkResponse)',
  ImportPreviewResponse: UNTYPED,
  ImportDocumentResult: FREE_FORM,
  ImportDocumentError: FREE_FORM,
  ImportJobResult: FREE_FORM,

  // registry.ts
  RegistryItemResult: 'the shared base of the per-item results, each compared on its own',
  RegistryEntryListResponse: 'an alias of the generic PaginatedResponse<RegistryEntry>',
  NamespaceDeletionResult: UNTYPED,
  NamespaceDeletionJournal: UNTYPED,
  APIKeyRevokeResult: UNTYPED,
  RemoveAPIKeyNamespaceResult: UNTYPED,
  SystemRestoreOptions: 'client-side options, sent as the query parameters dry_run and include_user_grants under other names',

  // reporting.ts
  ReportQueryResult: UNTYPED,
  ReportTable: UNTYPED,
  ReportTableColumn: UNTYPED,
  ReportTableSchema: UNTYPED,
  ReportEntity: UNTYPED,
  ReportEntityVersion: UNTYPED,
  BatchEntitySyncResult: UNTYPED,
  BatchJobCancelResult: UNTYPED,
  BatchJobsCleared: UNTYPED,
  RegisteredView: UNTYPED,
  ListViewsResponse: UNTYPED,
  RegisterViewResult: UNTYPED,
  DeleteViewResult: UNTYPED,

  // backup.ts
  BackupJobResult: FREE_FORM,
  RestoreJobResult: FREE_FORM,
  RestoreReferents: FREE_FORM,
  UnresolvedReference: FREE_FORM,
  DroppedEdge: FREE_FORM,
  NamespaceIntegrityResult: "it describes a validation job's free-form `result` (the job record types it as an object)",
  BackupProgressMessage: 'sent over server-sent events, which the spec does not describe',
}
