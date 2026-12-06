import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createWipClient } from '../src/client'
import type { WipClient } from '../src/client'
import { WipBulkItemError, WipError, WipNetworkError, WipValidationError, wipErrorCode } from '../src/errors'
import type { BackupProgressMessage as BackupProgressMessageType } from '../src/types/backup'

describe('Service classes via createWipClient', () => {
  let client: WipClient
  let fetchMock: ReturnType<typeof vi.fn>

  beforeEach(() => {
    fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    client = createWipClient({
      baseUrl: 'http://localhost',
      auth: { type: 'api-key', key: 'test-key' },
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  function mockJsonResponse(data: unknown, status = 200) {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify(data), {
        status,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
  }

  describe('DefStoreService', () => {
    it('listTerminologies sends GET with params', async () => {
      mockJsonResponse({ items: [], total: 0, page: 1, page_size: 50, pages: 0 })

      const result = await client.defStore.listTerminologies({ page: 1, status: 'active' })

      expect(result.items).toEqual([])
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/def-store/terminologies')
      expect(url).toContain('page=1')
      expect(url).toContain('status=active')
    })

    it('createTerminology sends bulk POST and unwraps', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'created', id: '0190b000-0000-7000-0000-000000000001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      const result = await client.defStore.createTerminology({
        value: 'GENDER',
        label: 'Gender',
        namespace: 'wip',
      })

      expect(result.status).toBe('created')
      expect(result.id).toBe('0190b000-0000-7000-0000-000000000001')

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/def-store/terminologies')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ value: 'GENDER', label: 'Gender', namespace: 'wip' }])
    })

    it('createTerm carries error_code and details onto the thrown error', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'error', error: 'Term exists', error_code: 'already_exists', details: { value: 'GB' } }],
        total: 1, succeeded: 0, failed: 1,
      })

      const err = await client.defStore.createTerm('COUNTRY', { value: 'GB' }, { namespace: 'wip' }).catch((e) => e)

      expect(err).toBeInstanceOf(WipBulkItemError)
      expect(err.errorCode).toBe('already_exists')
      expect(err.details).toEqual({ value: 'GB' })
      expect(wipErrorCode(err)).toBe('already_exists')
      expect(fetchMock.mock.calls[0][0]).toContain('namespace=wip')
    })

    it('getTerminology scopes a value-form id by namespace when given one', async () => {
      mockJsonResponse({ terminology_id: 'T1' })
      await client.defStore.getTerminology('COUNTRY', { namespace: 'ns-a' })
      expect(fetchMock.mock.calls[0][0]).toContain('/terminologies/COUNTRY?namespace=ns-a')

      mockJsonResponse({ terminology_id: 'T1' })
      await client.defStore.getTerminology('COUNTRY')
      expect(fetchMock.mock.calls[1][0]).not.toContain('namespace=')
    })

    it('wipErrorCode reads a code nested under FastAPI\'s detail object', async () => {
      mockJsonResponse({ detail: { message: 'Ambiguous', error_code: 'ambiguous_reference' } }, 422)

      const err = await client.defStore.getTerminology('X').catch((e) => e)

      expect(wipErrorCode(err)).toBe('ambiguous_reference')
    })

    it('createTerminology throws WipBulkItemError on error result', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'error', error: 'Duplicate value' }],
        total: 1,
        succeeded: 0,
        failed: 1,
      })

      await expect(
        client.defStore.createTerminology({ value: 'GENDER', label: 'Gender', namespace: 'wip' }),
      ).rejects.toThrow(WipBulkItemError)
    })

    it('deleteTerminology sends DELETE with body', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'deleted', id: '0190b000-0000-7000-0000-000000000001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.defStore.deleteTerminology('0190b000-0000-7000-0000-000000000001')

      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('DELETE')
      expect(JSON.parse(options.body)).toEqual([{ id: '0190b000-0000-7000-0000-000000000001' }])
    })

    it('mergeTerms posts one item to /terms/merge with the terminology scope', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'updated', id: 'A', details: { names_added: ['BABBAGE'] } }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      const result = await client.defStore.mergeTerms('A', 'B', { reason: 'same person', terminology: 'PEOPLE' })

      expect(result.status).toBe('updated')
      const [rawUrl, options] = fetchMock.mock.calls[0]
      const url = new URL(rawUrl)
      expect(options.method).toBe('POST')
      expect(url.pathname).toBe('/api/def-store/terms/merge')
      expect(url.searchParams.get('terminology')).toBe('PEOPLE')
      expect(JSON.parse(options.body)).toEqual([{ survivor_term_id: 'A', absorbed_term_id: 'B', reason: 'same person' }])
    })

    it('getChildren forwards relation_type and namespace as query params', async () => {
      mockJsonResponse([])

      await client.defStore.getChildren('0190b000-0000-7000-0000-000000000002', {
        relation_type: 'part_of',
        namespace: 'wip',
      })

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/def-store/ontology/terms/0190b000-0000-7000-0000-000000000002/children')
      expect(url).toContain('relation_type=part_of')
      expect(url).toContain('namespace=wip')
    })

    it('getParents forwards relation_type as a query param', async () => {
      mockJsonResponse([])

      await client.defStore.getParents('0190b000-0000-7000-0000-000000000002', {
        relation_type: 'part_of',
        namespace: 'wip',
      })

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/def-store/ontology/terms/0190b000-0000-7000-0000-000000000002/parents')
      expect(url).toContain('relation_type=part_of')
    })

    // CASE-677: the return type and the request params must match the wire.
    // The backend's import-ontology handler returns the ontology-edge stats
    // under `relations` (not `relationships`) and reads `relation_batch_size`
    // as its query param; the export handler reads `include_relations`. These
    // assert against a recorded response body + the emitted query string so a
    // future rename drift on this endpoint fails here instead of at runtime.
    it('importOntology reads `relations` from the wire and sends relation_batch_size', async () => {
      // Recorded shape of POST /import-export/import-ontology (wip-local).
      mockJsonResponse({
        terminology: { terminology_id: 'LOV-1', value: 'HPO', label: 'HPO', status: 'active' },
        terms: { total: 3, created: 3, skipped: 0, errors: 0 },
        relations: {
          total: 2,
          created: 2,
          skipped: 0,
          errors: 0,
          predicate_distribution: { is_a: 2 },
          error_samples: [],
        },
        elapsed_seconds: 0.4,
      })

      const res = await client.defStore.importOntology(
        { graphs: [] },
        { namespace: 'wip', terminology_value: 'HPO', relation_batch_size: 250 },
      )

      // The field the case's crash was about — readable off the typed result.
      expect(res.relations.created).toBe(2)
      expect(res.relations.error_samples).toEqual([])

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/def-store/import-export/import-ontology')
      expect(options.method).toBe('POST')
      // The wire param is relation_batch_size; the old relationship_batch_size
      // was silently ignored by the backend.
      expect(url).toContain('relation_batch_size=250')
      expect(url).not.toContain('relationship_batch_size')
    })

    it('exportTerminology sends include_relations and reads the wire fields', async () => {
      // Recorded shape of _export_json (import_export.py): `format`/`version`
      // tags and a conditional `relations` block, NOT `export_format`.
      mockJsonResponse({
        terminology: { value: 'COUNTRY', label: 'Country' },
        terms: [],
        export_date: '2026-07-12T00:00:00Z',
        format: 'json',
        version: '2.0',
        relations: [
          { source_term_value: 'GB', target_term_value: 'EU', relation_type: 'part_of' },
        ],
      })

      const res = await client.defStore.exportTerminology('COUNTRY', { includeRelations: true })

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/def-store/import-export/export/COUNTRY')
      expect(url).toContain('include_relations=true')
      expect(url).not.toContain('include_relationships')
      // Typed reads of the wire fields the old type got wrong.
      if (typeof res !== 'string') {
        expect(res.format).toBe('json')
        expect(res.version).toBe('2.0')
        expect(res.relations?.[0].relation_type).toBe('part_of')
      }
    })


    it('exportTerminology returns CSV as text', async () => {
      fetchMock.mockResolvedValueOnce(
        new Response('value,label\nGB,United Kingdom\n', { status: 200, headers: { 'Content-Type': 'text/csv' } }),
      )

      const res = await client.defStore.exportTerminology('COUNTRY', { format: 'csv' })

      expect(res).toBe('value,label\nGB,United Kingdom\n')
      expect(fetchMock.mock.calls[0][0]).toContain('format=csv')
    })

    it('previewImport reads sample_rows and total_rows', async () => {
      mockJsonResponse({ format: 'csv', headers: ['name'], sample_rows: [{ name: 'a' }], total_rows: 40 })

      const res = await client.documents.previewImport(new Blob(['name\na\n']), 'x.csv')

      expect(res.sample_rows).toEqual([{ name: 'a' }])
      expect(res.total_rows).toBe(40)
    })

    it('importDocuments and previewImport throw the 200 {error} answer of an unusable file', async () => {
      mockJsonResponse({ error: 'Empty file' })
      await expect(client.documents.importDocuments(new Blob([]), 'x.csv', {
        template_id: 'T', column_mapping: {}, namespace: 'ns',
      })).rejects.toThrow('Empty file')

      mockJsonResponse({ error: 'Failed to parse file: bad header' })
      await expect(client.documents.previewImport(new Blob(['x']), 'x.csv')).rejects.toThrow('Failed to parse file')
    })
    it('importTerminology reads relation stats from `relations_result`', async () => {
      // Recorded shape of POST /import-export/import (import_export.py) when
      // the payload carried relations: the stats key is `relations_result`.
      mockJsonResponse({
        terminology: { terminology_id: 'LOV-1', value: 'COUNTRY', label: 'Country', status: 'created' },
        terms_result: { results: [], total: 0, succeeded: 0, skipped: 0, failed: 0 },
        relations_result: { total: 1, created: 1, skipped: 0, errors: 0, error_samples: [] },
      })

      const res = await client.defStore.importTerminology({
        terminology: { value: 'COUNTRY', label: 'Country', namespace: 'wip' },
        terms: [],
      })

      expect(res.relations_result?.created).toBe(1)
      expect(res.relations_result?.error_samples).toEqual([])
      expect(res.terminology.status).toBe('created')
    })

    it('importTerminology sends its options as query parameters, where the route reads them', async () => {
      mockJsonResponse({ terminology: {}, terms_result: { results: [] } })

      await client.defStore.importTerminology({
        terminology: { value: 'COUNTRY', label: 'Country', namespace: 'wip' },
        terms: [],
        options: { skip_duplicates: false, update_existing: true, registry_batch_size: 50 },
      })

      const [url, init] = fetchMock.mock.calls[0]
      expect(url).toContain('skip_duplicates=false')
      expect(url).toContain('update_existing=true')
      expect(url).toContain('registry_batch_size=50')
      expect('options' in JSON.parse(init.body)).toBe(false)
    })

    it('importTerminologyCsv sends format=csv and its options as query parameters, the CSV and column_mapping in the body', async () => {
      mockJsonResponse({ terminology: {}, terms_result: { results: [] } })

      await client.defStore.importTerminologyCsv({
        terminology_value: 'COUNTRY',
        csv_content: 'Name,Code\nGermany,DE\n',
        column_mapping: { Code: 'value', Name: 'label' },
        options: { namespace: 'geo', skip_duplicates: true },
      })

      const [url, init] = fetchMock.mock.calls[0]
      expect(url).toContain('/import-export/import')
      expect(url).toContain('format=csv')
      expect(url).toContain('namespace=geo')
      const body = JSON.parse(init.body)
      expect(body.column_mapping).toEqual({ Code: 'value', Name: 'label' })
      expect(body.csv_content).toContain('Germany,DE')
      expect('options' in body).toBe(false)
    })
  })

  describe('TemplateStoreService', () => {
    it('listTemplates sends GET with pagination params', async () => {
      mockJsonResponse({ items: [], total: 0, page: 1, page_size: 50, pages: 0 })

      const result = await client.templates.listTemplates({ page: 2, status: 'active', latest_only: true })

      expect(result.items).toEqual([])
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates')
      expect(url).toContain('page=2')
      expect(url).toContain('status=active')
      expect(url).toContain('latest_only=true')
    })

    it('getTemplate fetches by ID', async () => {
      mockJsonResponse({ template_id: '0190c000-0000-7000-0000-000000000001', value: 'TEST', version: 1 })

      const result = await client.templates.getTemplate('0190c000-0000-7000-0000-000000000001')

      expect(result.template_id).toBe('0190c000-0000-7000-0000-000000000001')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/0190c000-0000-7000-0000-000000000001')
    })

    it('getTemplate with version passes version param', async () => {
      mockJsonResponse({ template_id: '0190c000-0000-7000-0000-000000000001', value: 'TEST', version: 3 })

      await client.templates.getTemplate('0190c000-0000-7000-0000-000000000001', 3)

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/0190c000-0000-7000-0000-000000000001')
      expect(url).toContain('version=3')
    })

    it.each(['getChildren', 'getDescendants'] as const)('%s sends namespace to scope a value-form id', async (method) => {
      const page = { items: [], total: 0, page: 1, page_size: 50, pages: 0 }
      mockJsonResponse(page)
      await client.templates[method]('PATIENT', 'clinic')
      mockJsonResponse(page)
      await client.templates[method]('0190c000-0000-7000-0000-000000000001')

      expect(fetchMock.mock.calls[0][0]).toContain('/PATIENT/')
      expect(new URL(String(fetchMock.mock.calls[0][0])).searchParams.get('namespace')).toBe('clinic')
      expect(fetchMock.mock.calls[1][0]).not.toContain('namespace=')
    })

    it('getTemplateByValue fetches by value', async () => {
      mockJsonResponse({ template_id: '0190c000-0000-7000-0000-000000000001', value: 'PATIENT' })

      await client.templates.getTemplateByValue('PATIENT')

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/by-value/PATIENT')
    })

    it('createTemplate sends bulk POST and unwraps', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'created', id: '0190c000-0000-7000-0000-000000000001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      const result = await client.templates.createTemplate({
        value: 'PATIENT',
        label: 'Patient',
        namespace: 'wip',
        fields: [],
      })

      expect(result.status).toBe('created')
      expect(result.id).toBe('0190c000-0000-7000-0000-000000000001')

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ value: 'PATIENT', label: 'Patient', namespace: 'wip', fields: [] }])
    })

    it('createTemplates sends bulk POST with multiple items', async () => {
      mockJsonResponse({
        results: [
          { index: 0, status: 'created', id: '0190c000-0000-7000-0000-000000000001' },
          { index: 1, status: 'created', id: 'TPL-2' },
        ],
        total: 2,
        succeeded: 2,
        failed: 0,
      })

      const result = await client.templates.createTemplates([
        { value: 'PATIENT', label: 'Patient', namespace: 'wip', fields: [] },
        { value: 'VISIT', label: 'Visit', namespace: 'wip', fields: [] },
      ])

      expect(result.succeeded).toBe(2)
      expect(result.results).toHaveLength(2)
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body).toHaveLength(2)
      expect(body[0].value).toBe('PATIENT')
      expect(body[1].value).toBe('VISIT')
    })

    it('createTemplate throws WipBulkItemError on error result', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'error', error: 'Invalid fields' }],
        total: 1,
        succeeded: 0,
        failed: 1,
      })

      await expect(
        client.templates.createTemplate({ value: 'BAD', label: 'Bad', namespace: 'wip', fields: [] }),
      ).rejects.toThrow(WipBulkItemError)
    })

    it('updateTemplate sends PUT with template_id in body', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'updated', id: '0190c000-0000-7000-0000-000000000001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.templates.updateTemplate('0190c000-0000-7000-0000-000000000001', { label: 'Updated Patient' })

      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('PUT')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ label: 'Updated Patient', template_id: '0190c000-0000-7000-0000-000000000001' }])
    })

    it('deleteTemplate sends DELETE with body', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'deleted', id: '0190c000-0000-7000-0000-000000000001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.templates.deleteTemplate('0190c000-0000-7000-0000-000000000001', { version: 2, force: true })

      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('DELETE')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ id: '0190c000-0000-7000-0000-000000000001', version: 2, force: true, updated_by: undefined }])
    })

    it('validateTemplate sends POST', async () => {
      mockJsonResponse({ valid: true, errors: [] })

      const result = await client.templates.validateTemplate('0190c000-0000-7000-0000-000000000001', {})

      expect(result.valid).toBe(true)
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/0190c000-0000-7000-0000-000000000001/validate')
      expect(options.method).toBe('POST')
    })

    it('getChildren fetches child templates', async () => {
      mockJsonResponse({ items: [{ template_id: 'TPL-2' }], total: 1, page: 1, page_size: 50, pages: 1 })

      const result = await client.templates.getChildren('0190c000-0000-7000-0000-000000000001')

      expect(result.items).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/0190c000-0000-7000-0000-000000000001/children')
    })

    it('activateTemplate sends POST with options', async () => {
      mockJsonResponse({ activated: ['0190c000-0000-7000-0000-000000000001', 'TPL-2'] })

      const result = await client.templates.activateTemplate('0190c000-0000-7000-0000-000000000001', { namespace: 'wip', dry_run: true })

      expect(result.activated).toEqual(['0190c000-0000-7000-0000-000000000001', 'TPL-2'])
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/0190c000-0000-7000-0000-000000000001/activate')
      expect(url).toContain('dry_run=true')
      expect(options.method).toBe('POST')
    })

    it('reactivateTemplate sends POST with required namespace + version query params', async () => {
      mockJsonResponse({ template_id: '0190c000-0000-7000-0000-000000000001', value: 'PATIENT', version: 3, status: 'active' })

      const result = await client.templates.reactivateTemplate(
        '0190c000-0000-7000-0000-000000000001',
        3,
        { namespace: 'kb' },
      )

      expect(result.status).toBe('active')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/0190c000-0000-7000-0000-000000000001/reactivate')
      expect(url).toContain('namespace=kb')
      expect(url).toContain('version=3')
      expect(options.method).toBe('POST')
    })

    it('addEdgeTypeEndpoints POSTs the additions to /endpoints with namespace query (CASE-515)', async () => {
      mockJsonResponse({ template_id: '0190c000-0000-7000-0000-000000000002', value: 'REFERENCES', version: 1, status: 'active', usage: 'relationship' })

      const result = await client.templates.addEdgeTypeEndpoints(
        '0190c000-0000-7000-0000-000000000002',
        { namespace: 'kb', addTargetTemplates: ['YAC_MEMORY'] },
      )

      expect(result.usage).toBe('relationship')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/0190c000-0000-7000-0000-000000000002/endpoints')
      expect(url).toContain('namespace=kb')
      expect(options.method).toBe('POST')
      expect(JSON.parse(options.body)).toEqual({
        add_source_templates: [],
        add_target_templates: ['YAC_MEMORY'],
      })
    })

    it('getTemplateVersions fetches all versions by value', async () => {
      mockJsonResponse({ items: [{ version: 1 }, { version: 2 }], total: 2, page: 1, page_size: 50, pages: 1 })

      const result = await client.templates.getTemplateVersions('PATIENT')

      expect(result.items).toHaveLength(2)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/template-store/templates/by-value/PATIENT/versions')
    })
  })

  describe('DocumentStoreService', () => {
    it('listDocuments sends GET with pagination params', async () => {
      mockJsonResponse({ items: [], total: 0, page: 1, page_size: 50, pages: 0 })

      const result = await client.documents.listDocuments({ page: 1, status: 'active', template_id: '0190c000-0000-7000-0000-000000000001' })

      expect(result.items).toEqual([])
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents')
      expect(url).toContain('page=1')
      expect(url).toContain('status=active')
      expect(url).toContain('template_id=0190c000-0000-7000-0000-000000000001')
    })

    it('getTemplateFacets sends GET with namespace and status params', async () => {
      mockJsonResponse({
        namespace: 'lab',
        facets: [{
          template_id: '0190c000-0000-7000-0000-000000000001',
          template_value: 'SHARED_ASSET',
          template_namespace: 'other-ns',
          document_count: 2,
        }],
      })

      const result = await client.documents.getTemplateFacets({ namespace: 'lab', status: 'all' })

      expect(result.facets[0].template_namespace).toBe('other-ns')
      expect(result.facets[0].document_count).toBe(2)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/template-facets')
      expect(url).toContain('namespace=lab')
      expect(url).toContain('status=all')
    })

    it('getDocument fetches by ID', async () => {
      mockJsonResponse({ document_id: 'D-001', data: { name: 'Test' }, version: 1 })

      const result = await client.documents.getDocument('D-001')

      expect(result.document_id).toBe('D-001')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/D-001')
    })

    it('getDocument with version passes version param', async () => {
      mockJsonResponse({ document_id: 'D-001', version: 2 })

      await client.documents.getDocument('D-001', 2)

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/D-001')
      expect(url).toContain('version=2')
    })

    it('getDocument maps namespace to the query param (CASE-457)', async () => {
      mockJsonResponse({ document_id: 'D-001', version: 1 })

      await client.documents.getDocument('SONG_TRACK', undefined, 'dev-wip-song')

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/SONG_TRACK')
      expect(url).toContain('namespace=dev-wip-song')
      expect(url).not.toContain('version=')
    })

    it('createDocument sends bulk POST', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'created', document_id: 'D-001', is_new: true }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      const result = await client.documents.createDocument({
        template_id: '0190c000-0000-7000-0000-000000000001',
        namespace: 'wip',
        data: { name: 'Test' },
      })

      expect(result.document_id).toBe('D-001')

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ template_id: '0190c000-0000-7000-0000-000000000001', namespace: 'wip', data: { name: 'Test' } }])
    })

    it('createDocument throws WipBulkItemError on error result', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'error', error: 'Validation failed' }],
        total: 1,
        succeeded: 0,
        failed: 1,
      })

      await expect(
        client.documents.createDocument({ template_id: '0190c000-0000-7000-0000-000000000001', namespace: 'wip', data: {} }),
      ).rejects.toThrow(WipBulkItemError)
    })

    it('createDocuments sends bulk POST with multiple items', async () => {
      mockJsonResponse({
        results: [
          { index: 0, status: 'created', document_id: 'D-001' },
          { index: 1, status: 'created', document_id: 'D-002' },
        ],
        total: 2,
        succeeded: 2,
        failed: 0,
      })

      const result = await client.documents.createDocuments([
        { template_id: '0190c000-0000-7000-0000-000000000001', namespace: 'wip', data: { name: 'A' } },
        { template_id: '0190c000-0000-7000-0000-000000000001', namespace: 'wip', data: { name: 'B' } },
      ])

      expect(result.succeeded).toBe(2)
      expect(result.results).toHaveLength(2)

      const [, options] = fetchMock.mock.calls[0]
      const body = JSON.parse(options.body)
      expect(body).toHaveLength(2)
    })

    it('updateDocument sends bulk PATCH and unwraps single result', async () => {
      mockJsonResponse({
        results: [{
          index: 0,
          status: 'updated',
          document_id: 'D-001',
          identity_hash: 'abc',
          version: 4,
          is_new: false,
        }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      const result = await client.documents.updateDocument('D-001', { score: 92 })

      expect(result.status).toBe('updated')
      expect(result.version).toBe(4)

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents')
      expect(options.method).toBe('PATCH')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ document_id: 'D-001', patch: { score: 92 } }])
    })

    it('deleteDocument refuses version or force without hardDelete before sending', async () => {
      await expect(
        // @ts-expect-error version is only allowed with hardDelete, which this omits on purpose
        client.documents.deleteDocument('D-1', { version: 3 }),
      ).rejects.toThrow('only with hardDelete')
      await expect(
        // @ts-expect-error force is only allowed with hardDelete, which this omits on purpose
        client.documents.deleteDocument('D-1', { force: true }),
      ).rejects.toThrow('only with hardDelete')
      expect(fetchMock).not.toHaveBeenCalled()
    })

    it('PATCH and DELETE pass a namespace for synonym ids; POST never sends one', async () => {
      fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify({ results: [{ index: 0, status: 'updated', document_id: 'D-1' }] }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      })))

      await client.documents.updateDocument('my-doc', { a: 1 }, { namespace: 'kb' })
      await client.documents.deleteDocuments(['my-doc'], { namespace: 'kb' })
      await client.documents.createDocument({ template_id: 'T', namespace: 'kb', data: {} })

      expect(fetchMock.mock.calls[0][0]).toContain('namespace=kb')
      expect(fetchMock.mock.calls[1][0]).toContain('namespace=kb')
      // The service refuses an undeclared query parameter on POST /documents.
      expect(fetchMock.mock.calls[2][0]).not.toContain('namespace=')
    })

    it('updateDocument forwards ifMatch as if_match', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'updated', document_id: 'D-001', version: 5 }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.documents.updateDocument('D-001', { name: 'Jane' }, { ifMatch: 4 })

      const [, options] = fetchMock.mock.calls[0]
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ document_id: 'D-001', patch: { name: 'Jane' }, if_match: 4 }])
    })

    it('updateDocument forwards metadataPatch as metadata_patch', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'updated', document_id: 'D-001', version: 2 }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.documents.updateDocument(
        'D-001', {}, { metadataPatch: { reviewed_by: 'peter' } },
      )

      const [, options] = fetchMock.mock.calls[0]
      const body = JSON.parse(options.body)
      expect(body).toEqual([{
        document_id: 'D-001',
        patch: {},
        metadata_patch: { reviewed_by: 'peter' },
      }])
    })

    it('updateDocument throws WipBulkItemError carrying error_code', async () => {
      mockJsonResponse({
        results: [{
          index: 0,
          status: 'error',
          document_id: 'D-001',
          error: 'Cannot patch identity field',
          error_code: 'identity_field_change',
        }],
        total: 1,
        succeeded: 0,
        failed: 1,
      })

      try {
        await client.documents.updateDocument('D-001', { national_id: 'X' })
        throw new Error('expected throw')
      } catch (err) {
        expect(err).toBeInstanceOf(WipBulkItemError)
        expect((err as WipBulkItemError).errorCode).toBe('identity_field_change')
      }
    })

    it('updateDocuments sends bulk PATCH with multiple items', async () => {
      mockJsonResponse({
        results: [
          { index: 0, status: 'updated', document_id: 'D-001', version: 2 },
          { index: 1, status: 'error', document_id: 'D-002', error: 'not found', error_code: 'not_found' },
        ],
        total: 2,
        succeeded: 1,
        failed: 1,
      })

      const result = await client.documents.updateDocuments([
        { document_id: 'D-001', patch: { x: 1 } },
        { document_id: 'D-002', patch: { y: 2 } },
      ])

      expect(result.succeeded).toBe(1)
      expect(result.failed).toBe(1)
      expect(result.results[1].error_code).toBe('not_found')

      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('PATCH')
    })

    it('deleteDocument sends DELETE with body', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'deleted', id: 'D-001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.documents.deleteDocument('D-001', { updatedBy: 'admin' })

      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('DELETE')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ id: 'D-001', updated_by: 'admin' }])
    })

    it('deleteDocuments sends bulk DELETE', async () => {
      mockJsonResponse({
        results: [
          { index: 0, status: 'deleted', id: 'D-001' },
          { index: 1, status: 'deleted', id: 'D-002' },
        ],
        total: 2,
        succeeded: 2,
        failed: 0,
      })

      const result = await client.documents.deleteDocuments(['D-001', 'D-002'])

      expect(result.succeeded).toBe(2)
      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('DELETE')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ id: 'D-001' }, { id: 'D-002' }])
    })

    it('deleteDocuments forwards hard_delete on every item', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'deleted', id: 'D-001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.documents.deleteDocuments(['D-001'], { hardDelete: true })

      const [, options] = fetchMock.mock.calls[0]
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ id: 'D-001', hard_delete: true }])
    })

    it('deleteDocument forwards force with hard_delete', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'deleted', id: 'D-001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.documents.deleteDocument('D-001', { hardDelete: true, force: true })

      const [, options] = fetchMock.mock.calls[0]
      expect(JSON.parse(options.body)).toEqual([
        { id: 'D-001', hard_delete: true, force: true },
      ])
    })

    it('deleteDocuments forwards force on every item', async () => {
      mockJsonResponse({
        results: [
          { index: 0, status: 'deleted', id: 'D-001' },
          { index: 1, status: 'deleted', id: 'D-002' },
        ],
        total: 2,
        succeeded: 2,
        failed: 0,
      })

      await client.documents.deleteDocuments(['D-001', 'D-002'], { hardDelete: true, force: true })

      const [, options] = fetchMock.mock.calls[0]
      expect(JSON.parse(options.body)).toEqual([
        { id: 'D-001', hard_delete: true, force: true },
        { id: 'D-002', hard_delete: true, force: true },
      ])
    })

    it('getTableView sends GET with params', async () => {
      mockJsonResponse({
        template_id: '0190c000-0000-7000-0000-000000000001',
        columns: [],
        rows: [],
        total_documents: 0,
        total_rows: 0,
        page: 1,
        page_size: 50,
        pages: 0,
      })

      await client.documents.getTableView('0190c000-0000-7000-0000-000000000001', { status: 'active' })

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/table/0190c000-0000-7000-0000-000000000001')
      expect(url).toContain('status=active')
    })

    it('startReplay sends the namespace and returns it with any error', async () => {
      mockJsonResponse({
        session_id: 'r1', status: 'failed', namespace: 'clinic-a', total_count: 2,
        published: 1, throttle_ms: 10, message: '1/2 published', error: 'boom',
      })
      const result = await client.documents.startReplay({ filter: { namespace: 'clinic-a' } })
      const [, options] = fetchMock.mock.calls[0]
      expect(JSON.parse(options.body).filter.namespace).toBe('clinic-a')
      expect(result.namespace).toBe('clinic-a')
      expect(result.error).toBe('boom')
    })

    it('updateDocument sends the revision as if_match', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'updated', document_id: 'D-1', version: 1, revision: 3 }],
        total: 1, succeeded: 1, failed: 0,
      })
      const result = await client.documents.updateDocument('D-1', { body: 'x' }, { ifMatch: 2 })
      const [, options] = fetchMock.mock.calls[0]
      expect(JSON.parse(options.body)[0].if_match).toBe(2)
      expect(result.revision).toBe(3)
    })

    it('getTableView and exportTableCsv send namespace when given', async () => {
      mockJsonResponse({
        template_id: 'T-1', columns: [], rows: [], total_documents: 0,
        total_rows: 0, page: 1, page_size: 100, pages: 0,
      })
      await client.documents.getTableView('T-1', { namespace: 'clinic-a' })
      expect(new URL(fetchMock.mock.calls[0][0]).searchParams.get('namespace')).toBe('clinic-a')

      fetchMock.mockResolvedValue(new Response('a\r\n', { status: 200, headers: { 'Content-Type': 'text/csv' } }))
      await client.documents.exportTableCsv('T-1', { namespace: 'clinic-a' })
      const csvUrl = new URL(fetchMock.mock.calls[1][0])
      expect(csvUrl.pathname).toBe('/api/document-store/table/T-1/csv')
      expect(csvUrl.searchParams.get('namespace')).toBe('clinic-a')
    })

    it('queryDocuments sends POST with query body', async () => {
      mockJsonResponse({ items: [{ document_id: 'D-001' }], total: 1, page: 1, page_size: 50, pages: 1 })

      const result = await client.documents.queryDocuments({
        template_id: '0190c000-0000-7000-0000-000000000001',
        filters: [{ field: 'data.name', operator: 'eq', value: 'Test' }],
      })

      expect(result.items).toHaveLength(1)
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/query')
      expect(options.method).toBe('POST')
    })

    it('queryDocuments maps namespace to the query param, not the body (CASE-457)', async () => {
      mockJsonResponse({ items: [{ document_id: 'D-001' }], total: 1, page: 1, page_size: 50, pages: 1 })

      await client.documents.queryDocuments(
        { template_id: 'SONG_TRACK', filters: [] },
        'dev-wip-song',
      )

      const [url, options] = fetchMock.mock.calls[0]
      // namespace rides the query string (body namespace is extra_forbidden server-side)
      expect(url).toContain('namespace=dev-wip-song')
      expect(JSON.parse(options.body as string)).not.toHaveProperty('namespace')
    })

    it('getVersions fetches version history', async () => {
      mockJsonResponse({ versions: [{ version: 1 }, { version: 2 }] })

      const result = await client.documents.getVersions('D-001')

      expect(result.versions).toHaveLength(2)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/D-001/versions')
    })

    it('getVersion fetches specific version', async () => {
      mockJsonResponse({ document_id: 'D-001', version: 3 })

      const result = await client.documents.getVersion('D-001', 3)

      expect(result.version).toBe(3)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/D-001/versions/3')
    })

    it('getLatestDocument fetches latest version', async () => {
      mockJsonResponse({ document_id: 'D-001', version: 5 })

      const result = await client.documents.getLatestDocument('D-001')

      expect(result.version).toBe(5)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/D-001/latest')
    })

    it('getDocumentByIdentity fetches by identity hash', async () => {
      mockJsonResponse({ document_id: 'D-001', data: { email: 'a@b.com' } })

      await client.documents.getDocumentByIdentity('abc123hash')

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/by-identity/abc123hash')
    })

    it('validateDocument sends POST', async () => {
      mockJsonResponse({ valid: true, errors: [] })

      const result = await client.documents.validateDocument({
        template_id: '0190c000-0000-7000-0000-000000000001',
        namespace: 'wip',
        data: { name: 'Test' },
      })

      expect(result.valid).toBe(true)
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/validation/validate')
      expect(options.method).toBe('POST')
    })

    it('validateDocuments sends bulk POST to /validate-bulk (CASE-419)', async () => {
      mockJsonResponse({
        results: [
          { valid: true, errors: [] },
          { valid: false, errors: [{ field: 'data.name', code: 'required', message: 'required' }] },
        ],
      })

      const result = await client.documents.validateDocuments({
        template_id: 'PERSON',
        namespace: 'wip',
        items: [{ name: 'Ada' }, {}],
      })

      expect(result.results).toHaveLength(2)
      expect(result.results[0].valid).toBe(true)
      expect(result.results[1].valid).toBe(false)
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/validation/validate-bulk')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body).toEqual({ template_id: 'PERSON', namespace: 'wip', items: [{ name: 'Ada' }, {}] })
    })

    it('validateDocuments forwards template_version when given', async () => {
      mockJsonResponse({ results: [{ valid: true, errors: [] }] })

      await client.documents.validateDocuments({
        template_id: 'PERSON',
        namespace: 'wip',
        template_version: 2,
        items: [{ name: 'Ada' }],
      })

      const [, options] = fetchMock.mock.calls[0]
      const body = JSON.parse(options.body)
      expect(body.template_version).toBe(2)
    })

    // ---- Phase-4 relationship-graph queries (CASE-296) ----

    it('getDocumentRelationships fetches /relationships', async () => {
      mockJsonResponse({ items: [], total: 0, page: 1, page_size: 50 })

      await client.documents.getDocumentRelationships('D-001')

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/D-001/relationships')
    })

    it('getDocumentRelationships forwards filter params', async () => {
      mockJsonResponse({ items: [], total: 0, page: 2, page_size: 25 })

      await client.documents.getDocumentRelationships('D-001', {
        direction: 'incoming',
        template: 'IMPACTS,REFERENCES',
        active_only: false,
        page: 2,
        page_size: 25,
      })

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('direction=incoming')
      expect(url).toContain('template=IMPACTS')
      expect(url).toContain('active_only=false')
      expect(url).toContain('page=2')
      expect(url).toContain('page_size=25')
    })

    it('traverseDocuments fetches /traverse with depth + direction', async () => {
      mockJsonResponse({
        seed_document_id: 'D-001',
        direction: 'outgoing',
        depth: 3,
        types_filter: [],
        nodes: [],
        total_nodes: 0,
        truncated: false,
      })

      await client.documents.traverseDocuments('D-001', {
        depth: 3,
        direction: 'outgoing',
      })

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/D-001/traverse')
      expect(url).toContain('depth=3')
      expect(url).toContain('direction=outgoing')
    })

    it('traverseDocuments returns truncated flag from server', async () => {
      mockJsonResponse({
        seed_document_id: 'D-001',
        direction: 'both',
        depth: 10,
        types_filter: ['IMPACTS'],
        nodes: [],
        total_nodes: 1000,
        truncated: true,
      })

      const result = await client.documents.traverseDocuments('D-001', {
        depth: 10,
        types: 'IMPACTS',
        direction: 'both',
      })

      expect(result.truncated).toBe(true)
      expect(result.total_nodes).toBe(1000)
    })

    // ---- Backup / Restore (CASE-23 Phase 3 STEP 7) ----

    function backupSnapshot(overrides: Record<string, unknown> = {}) {
      return {
        job_id: 'bkp-abc123',
        kind: 'backup',
        namespace: 'aa',
        status: 'pending',
        phase: null,
        percent: null,
        message: null,
        error: null,
        created_at: '2026-04-08T18:30:00Z',
        started_at: null,
        completed_at: null,
        archive_size: null,
        options: {},
        created_by: 'apikey:legacy',
        ...overrides,
      }
    }

    it('startBackup POSTs the request body to the namespace endpoint', async () => {
      mockJsonResponse(backupSnapshot())

      const result = await client.documents.startBackup('aa', {
        include_files: false,
        skip_documents: true,
      })

      expect(result.job_id).toBe('bkp-abc123')
      expect(result.status).toBe('pending')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/backup/namespaces/aa/backup')
      expect(options.method).toBe('POST')
      expect(JSON.parse(options.body)).toEqual({
        include_files: false,
        skip_documents: true,
      })
    })

    it('startBackup defaults to an empty body', async () => {
      mockJsonResponse(backupSnapshot())

      await client.documents.startBackup('aa')

      const [, options] = fetchMock.mock.calls[0]
      expect(JSON.parse(options.body)).toEqual({})
    })

    it('startRestore uploads multipart form with the archive and options', async () => {
      mockJsonResponse(
        backupSnapshot({
          job_id: 'rst-xyz789',
          kind: 'restore',
          namespace: 'aa-restored',
        }),
      )

      const archive = new Blob([new Uint8Array([0x50, 0x4b, 0x03, 0x04])], {
        type: 'application/zip',
      })
      const result = await client.documents.startRestore(
        'aa-restored',
        archive,
        {
          mode: 'restore',
          batch_size: 100,
          dry_run: true,
          drop_stale_reporting: true,
          drop_unresolved_edges: true,
          allow_failed_verify: true,
          allow_missing_identity: true,
        },
        'aa-backup.zip',
      )

      expect(result.job_id).toBe('rst-xyz789')
      expect(result.kind).toBe('restore')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/backup/namespaces/aa-restored/restore')
      expect(options.method).toBe('POST')
      expect(options.body).toBeInstanceOf(FormData)
      const fd = options.body as FormData
      expect(fd.get('mode')).toBe('restore')
      expect(fd.get('batch_size')).toBe('100')
      expect(fd.get('dry_run')).toBe('true')
      expect(fd.get('drop_stale_reporting')).toBe('true')
      expect(fd.get('drop_unresolved_edges')).toBe('true')
      expect(fd.get('allow_failed_verify')).toBe('true')
      expect(fd.get('allow_missing_identity')).toBe('true')
      // Retired toolkit-era params must never be sent — the endpoint 400s them.
      expect(fd.get('target_namespace')).toBeNull()
      expect(fd.get('register_synonyms')).toBeNull()
      expect(fd.get('continue_on_error')).toBeNull()
      // Archive part is present and named.
      const archivePart = fd.get('archive')
      expect(archivePart).toBeInstanceOf(Blob)
      expect((archivePart as File).name).toBe('aa-backup.zip')
    })

    it('startRestore sends the merge clash policies', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'restore', namespace: 'aa' }))

      const archive = new Blob([new Uint8Array([0x50, 0x4b])], { type: 'application/zip' })
      await client.documents.startRestore('aa', archive, {
        mode: 'merge',
        on_clash: 'overwrite',
        older_versions: 'keep',
        add_missing: true,
      })

      const [, options] = fetchMock.mock.calls[0]
      const fd = options.body as FormData
      expect(fd.get('mode')).toBe('merge')
      expect(fd.get('on_clash')).toBe('overwrite')
      expect(fd.get('older_versions')).toBe('keep')
      expect(fd.get('add_missing')).toBe('true')
    })

    it('startRestore sends the definitions opt-ins', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'restore', namespace: 'aa' }))

      const archive = new Blob([new Uint8Array([0x50, 0x4b])], { type: 'application/zip' })
      await client.documents.startRestore('aa', archive, {
        mode: 'merge',
        extend_terminologies: true,
      })

      const [, options] = fetchMock.mock.calls[0]
      const fd = options.body as FormData
      expect(fd.get('extend_terminologies')).toBe('true')
    })

    it('importDocuments answers with the job and sends skip_errors whenever it is set, false included', async () => {
      // The route no longer waits for the rows: it starts a job. The report
      // comes back on that job's `result` once it is terminal.
      const job = {
        job_id: 'imp-abc123', kind: 'import', namespace: 'ns', namespaces: ['ns'],
        status: 'pending', phase: null, percent: null, message: null, error: null,
        created_at: '2026-11-15T09:00:00Z', started_at: null, completed_at: null,
        archive_size: null, options: { total_rows: 0 },
        result: {
          result_kind: 'import_report', total_rows: 0, succeeded: 0, failed: 0,
          skipped: 0, results: [], results_truncated: false, errors: [],
          errors_truncated: false,
        },
      }
      const file = new Blob(['a,b\n'], { type: 'text/csv' })
      const base = { template_id: 'T', column_mapping: { a: 'a' }, namespace: 'ns' }
      const sent: (string | null)[] = []
      for (const skip_errors of [false, true, undefined]) {
        fetchMock.mockClear()
        mockJsonResponse(job)
        const res = await client.documents.importDocuments(file, 'data.csv', { ...base, skip_errors })
        expect(res.kind).toBe('import')
        expect(res.status).toBe('pending')
        sent.push((fetchMock.mock.calls[0][1].body as FormData).get('skip_errors') as string | null)
      }
      // undefined leaves it out, so the server's default (go on) applies.
      expect(sent).toEqual(['false', 'true', null])
    })

    it('startRestore sends align_templates for a merge', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'restore', namespace: 'aa' }))

      const archive = new Blob([new Uint8Array([0x50, 0x4b])], { type: 'application/zip' })
      await client.documents.startRestore('aa', archive, {
        mode: 'merge',
        align_templates: true,
        dry_run: true,
      })

      const [, options] = fetchMock.mock.calls[0]
      const fd = options.body as FormData
      expect(fd.get('align_templates')).toBe('true')
    })

    it('startRestore leaves align_templates out unless asked', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'restore', namespace: 'aa' }))

      const archive = new Blob([new Uint8Array([0x50, 0x4b])], { type: 'application/zip' })
      await client.documents.startRestore('aa', archive, { mode: 'merge' })

      const [, options] = fetchMock.mock.calls[0]
      expect((options.body as FormData).has('align_templates')).toBe(false)
    })

    it('startRestore sends carry_retirements for a merge', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'restore', namespace: 'aa' }))

      const archive = new Blob([new Uint8Array([0x50, 0x4b])], { type: 'application/zip' })
      await client.documents.startRestore('aa', archive, {
        mode: 'merge',
        carry_retirements: true,
      })

      const [, options] = fetchMock.mock.calls[0]
      expect((options.body as FormData).get('carry_retirements')).toBe('true')
    })

    it('startRestore leaves carry_retirements out unless asked', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'restore', namespace: 'aa' }))

      const archive = new Blob([new Uint8Array([0x50, 0x4b])], { type: 'application/zip' })
      await client.documents.startRestore('aa', archive, { mode: 'merge' })

      const [, options] = fetchMock.mock.calls[0]
      expect((options.body as FormData).has('carry_retirements')).toBe(false)
    })

    it('startRestore sends the target for a fresh restore', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'restore', namespace: 'kb-copy' }))

      const archive = new Blob([new Uint8Array([0x50, 0x4b])], { type: 'application/zip' })
      await client.documents.startRestore('kb', archive, {
        mode: 'fresh',
        target_namespace: 'kb-copy',
      })

      const [, options] = fetchMock.mock.calls[0]
      const fd = options.body as FormData
      expect(fd.get('mode')).toBe('fresh')
      expect(fd.get('target_namespace')).toBe('kb-copy')
    })

    it('startRestore omits unset option fields', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'restore' }))

      const archive = new Blob([new Uint8Array([0])], { type: 'application/zip' })
      await client.documents.startRestore('aa', archive)

      const [, options] = fetchMock.mock.calls[0]
      const fd = options.body as FormData
      expect(fd.get('mode')).toBeNull()
      expect(fd.get('target_namespace')).toBeNull()
      expect(fd.get('batch_size')).toBeNull()
      expect(fd.get('archive')).toBeInstanceOf(Blob)
    })

    it('validateNamespace posts with its options as query params', async () => {
      mockJsonResponse(backupSnapshot({ kind: 'validate', namespace: 'kb' }))

      const result = await client.documents.validateNamespace('kb', {
        check_identity: false,
        limit: 25,
      })

      expect(result.kind).toBe('validate')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/backup/namespaces/kb/validate')
      expect(url).toContain('check_identity=false')
      expect(url).toContain('limit=25')
      expect(options.method).toBe('POST')
    })

    it('getBackupJob fetches by job_id', async () => {
      mockJsonResponse(backupSnapshot({ status: 'complete', percent: 100, archive_size: 90840 }))

      const result = await client.documents.getBackupJob('bkp-abc123')

      expect(result.status).toBe('complete')
      expect(result.archive_size).toBe(90840)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/backup/jobs/bkp-abc123')
    })

    it('listBackupJobs sends filter params', async () => {
      mockJsonResponse([backupSnapshot()])

      const result = await client.documents.listBackupJobs({
        namespace: 'aa',
        status: 'complete',
        limit: 10,
      })

      expect(result).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/backup/jobs')
      expect(url).toContain('namespace=aa')
      expect(url).toContain('status=complete')
      expect(url).toContain('limit=10')
    })

    it('downloadBackupArchive returns a Blob', async () => {
      const blob = new Blob([new Uint8Array([0x50, 0x4b])], { type: 'application/zip' })
      fetchMock.mockResolvedValue(
        new Response(blob, {
          status: 200,
          headers: { 'Content-Type': 'application/zip' },
        }),
      )

      const result = await client.documents.downloadBackupArchive('bkp-abc123')

      expect(result).toBeInstanceOf(Blob)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/backup/jobs/bkp-abc123/download')
    })

    it('deleteBackupJob sends DELETE', async () => {
      fetchMock.mockResolvedValue(new Response(null, { status: 204 }))

      await client.documents.deleteBackupJob('bkp-abc123')

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/backup/jobs/bkp-abc123')
      expect(options.method).toBe('DELETE')
    })

    it('streamBackupJobEvents yields parsed progress messages and stops on done', async () => {
      // Three SSE messages: a comment keep-alive, a progress event, then a
      // terminal complete event. The reader should yield exactly the two
      // progress payloads.
      const sse =
        ': connected\n\n' +
        'event: progress\n' +
        'data: {"job_id":"bkp-1","status":"running","phase":"phase_documents","percent":42,"message":"...","current":null,"total":null,"details":null}\n\n' +
        'event: progress\n' +
        'data: {"job_id":"bkp-1","status":"complete","phase":"complete","percent":100,"message":"done","current":null,"total":null,"details":null}\n\n'
      const encoder = new TextEncoder()
      const stream = new ReadableStream({
        start(controller) {
          controller.enqueue(encoder.encode(sse))
          controller.close()
        },
      })
      fetchMock.mockResolvedValue(
        new Response(stream, {
          status: 200,
          headers: { 'Content-Type': 'text/event-stream' },
        }),
      )

      const events: BackupProgressMessageType[] = []
      for await (const evt of client.documents.streamBackupJobEvents('bkp-1')) {
        events.push(evt)
      }

      expect(events).toHaveLength(2)
      expect(events[0].percent).toBe(42)
      expect(events[0].phase).toBe('phase_documents')
      expect(events[1].status).toBe('complete')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/backup/jobs/bkp-1/events')
    })

    it('streamBackupJobEvents skips malformed payloads without aborting', async () => {
      const sse =
        'event: progress\ndata: not-json\n\n' +
        'event: progress\ndata: {"job_id":"bkp-2","status":"running","phase":"x","percent":10,"message":null,"current":null,"total":null,"details":null}\n\n'
      const stream = new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(sse))
          controller.close()
        },
      })
      fetchMock.mockResolvedValue(
        new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
      )

      const events: BackupProgressMessageType[] = []
      for await (const evt of client.documents.streamBackupJobEvents('bkp-2')) {
        events.push(evt)
      }

      expect(events).toHaveLength(1)
      expect(events[0].percent).toBe(10)
    })

    it('migrateDocuments POSTs the request with namespace as a query param', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'updated', document_id: 'doc-1' }],
        total: 1,
        succeeded: 1,
        failed: 0,
        dry_run: true,
        template_id: '0190c000-0000-7000-0000-000000000001',
        from_version: 1,
        to_version: 2,
      })

      const result = await client.documents.migrateDocuments(
        { template_id: 'PATIENT_RECORD', from_version: 1, to_version: 2 },
        'clinic-a',
      )

      expect(result.dry_run).toBe(true)
      expect(result.failed).toBe(0)
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/documents/migrate')
      expect(url).toContain('namespace=clinic-a')
      expect(options.method).toBe('POST')
      expect(JSON.parse(options.body)).toEqual({
        template_id: 'PATIENT_RECORD',
        from_version: 1,
        to_version: 2,
      })
    })

    it('migrateDocuments omits the namespace param when not given', async () => {
      mockJsonResponse({
        results: [], total: 0, succeeded: 0, failed: 0,
        dry_run: false, template_id: 'T', from_version: 1, to_version: 2,
      })

      await client.documents.migrateDocuments({
        template_id: 'T', from_version: 1, to_version: 2, dry_run: false,
      })

      const [url] = fetchMock.mock.calls[0]
      expect(url).not.toContain('namespace=')
    })

    it('rehashIdentities POSTs the namespace in the body, not the query', async () => {
      mockJsonResponse({
        namespace: 'clinic-a',
        dry_run: true,
        scanned: 3,
        changed: 1,
        unchanged: 2,
        unresolved: 0,
        collisions: 0,
        errors: 0,
        applied: 0,
        items: [{
          document_id: 'doc-1',
          template_id: 'T',
          template_value: 'ROLE_ASSIGNMENT',
          status: 'changed',
          old_hash: 'a',
          new_hash: 'b',
          detail: null,
          versions_updated: 0,
          registry_status: null,
        }],
        collision_groups: [],
        reporting_note: 'replay',
      })

      const result = await client.documents.rehashIdentities({
        namespace: 'clinic-a',
        template_values: ['ROLE_ASSIGNMENT'],
      })

      expect(result.dry_run).toBe(true)
      expect(result.items[0].status).toBe('changed')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/maintenance/rehash-identities')
      expect(url).not.toContain('namespace=')
      expect(options.method).toBe('POST')
      expect(JSON.parse(options.body)).toEqual({
        namespace: 'clinic-a',
        template_values: ['ROLE_ASSIGNMENT'],
      })
    })

    it('rehashIdentities sends dry_run: false only when asked', async () => {
      mockJsonResponse({
        namespace: 'n', dry_run: false, scanned: 0, changed: 0, unchanged: 0,
        unresolved: 0, collisions: 0, errors: 0, applied: 0, items: [],
        collision_groups: [], reporting_note: '',
      })

      await client.documents.rehashIdentities({ namespace: 'n', dry_run: false })

      const [, options] = fetchMock.mock.calls[0]
      expect(JSON.parse(options.body)).toEqual({ namespace: 'n', dry_run: false })
    })
  })

  describe('RegistryService', () => {
    it.each([
      ['an empty body', ''],
      ['a body without results', '{}'],
    ])('a single-item call answered with %s throws "no result"', async (_label, body) => {
      const calls = [
        () => client.registry.addSynonym({ target_id: 'E1', synonym_composite_key: { k: 'v' } }),
        () => client.registry.removeSynonym({ target_id: 'E1', synonym_composite_key: { k: 'v' } }),
        () => client.registry.mergeEntries({ preferred_id: 'A', deprecated_id: 'B' }),
        () => client.registry.deactivateEntry('E1'),
        () => client.registry.lookupEntry('E1'),
        () => client.registry.searchEntries('term'),
      ]
      for (const call of calls) {
        fetchMock.mockResolvedValueOnce(new Response(body, { status: 200 }))
        const err = await call().catch((e: unknown) => e)
        expect(err).toBeInstanceOf(WipBulkItemError)
        expect((err as WipBulkItemError).itemStatus).toBe('missing')
      }
    })

    it('revokeAPIKey sends DELETE and returns the revoked grants', async () => {
      mockJsonResponse({ status: 'deleted', name: 'app-key', revoked_grants: ['aa', 'bb'] })

      const result = await client.registry.revokeAPIKey('app-key')

      expect(result.revoked_grants).toEqual(['aa', 'bb'])
      const [url, init] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/api-keys/app-key')
      expect(init.method).toBe('DELETE')
    })

    it('createAPIKey sends reserve with the key', async () => {
      mockJsonResponse({ name: 'ext', plaintext_key: 'k', reserved_namespaces: ['ext-ns'] })

      await client.registry.createAPIKey({
        name: 'ext', namespaces: ['ext-ns'],
        reserve: [{ prefix: 'ext-ns', settings: { deletion_mode: 'full' } }],
      })

      const [, init] = fetchMock.mock.calls[0]
      expect(JSON.parse(init.body).reserve).toEqual([{ prefix: 'ext-ns', settings: { deletion_mode: 'full' } }])
    })

    it('addAPIKeyNamespace sends PUT to the key namespace path', async () => {
      mockJsonResponse({ name: 'ext', reserved_namespaces: ['more'] })

      await client.registry.addAPIKeyNamespace('ext', 'more', { reserve: {} })

      const [url, init] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/api-keys/ext/namespaces/more')
      expect(init.method).toBe('PUT')
      expect(JSON.parse(init.body)).toEqual({ reserve: {} })
    })

    it('removeAPIKeyNamespace sends DELETE and returns the reservation outcome', async () => {
      mockJsonResponse({ name: 'ext', prefix: 'more', namespaces: [], reservation: 'kept' })

      const result = await client.registry.removeAPIKeyNamespace('ext', 'more')

      expect(result.reservation).toBe('kept')
      const [url, init] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/api-keys/ext/namespaces/more')
      expect(init.method).toBe('DELETE')
    })

    it('listReservations passes the source filter; releaseReservation sends DELETE', async () => {
      mockJsonResponse([])
      await client.registry.listReservations('runtime')
      expect(fetchMock.mock.calls[0][0]).toContain('/api/registry/reservations?source=runtime')

      mockJsonResponse({ status: 'released', prefix: 'p', app: 'ext' })
      await client.registry.releaseReservation('p')
      const [url, init] = fetchMock.mock.calls[1]
      expect(url).toContain('/api/registry/reservations/p')
      expect(init.method).toBe('DELETE')
    })

    it('getAPIKey carries shadowed_by for a shadowed runtime key', async () => {
      mockJsonResponse({ name: 'rt', source: 'runtime', shadowed_by: 'app-x' })

      const result = await client.registry.getAPIKey('rt')

      expect(result.shadowed_by).toBe('app-x')
    })

    it('listNamespaces sends GET', async () => {
      mockJsonResponse([{ prefix: 'wip-terms', status: 'active' }])

      const result = await client.registry.listNamespaces()

      expect(result).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/namespaces')
    })

    it('listNamespaces passes include_archived param', async () => {
      mockJsonResponse([])

      await client.registry.listNamespaces(true)

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('include_archived=true')
    })

    it('getNamespace fetches by prefix', async () => {
      mockJsonResponse({ prefix: 'wip-terms', status: 'active', description: 'Terms' })

      const result = await client.registry.getNamespace('wip-terms')

      expect(result.prefix).toBe('wip-terms')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/namespaces/wip-terms')
    })

    it('getNamespaceStats fetches stats', async () => {
      mockJsonResponse({ prefix: 'wip-terms', status: 'active', entity_counts: { terms: 95, documents: 5 } })

      const result = await client.registry.getNamespaceStats('wip-terms')

      expect(result.entity_counts.terms).toBe(95)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/namespaces/wip-terms/stats')
    })

    it('createNamespace sends POST', async () => {
      mockJsonResponse({ prefix: 'custom-ns', status: 'active' })

      const result = await client.registry.createNamespace({
        prefix: 'custom-ns',
        description: 'Custom namespace',
      })

      expect(result.prefix).toBe('custom-ns')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/namespaces')
      expect(options.method).toBe('POST')
    })

    it('updateNamespace sends PUT', async () => {
      mockJsonResponse({ prefix: 'wip-terms', description: 'Updated' })

      await client.registry.updateNamespace('wip-terms', { description: 'Updated' })

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/namespaces/wip-terms')
      expect(options.method).toBe('PUT')
    })

    it('lookupEntry unwraps results array', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'found', entry_id: 'E-001' }],
      })

      const result = await client.registry.lookupEntry('E-001')
      expect(result.entry_id).toBe('E-001')

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/entries/lookup/by-id')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ entry_id: 'E-001' }])
    })

    it('listEntries sends GET with params', async () => {
      mockJsonResponse({ items: [], total: 0, page: 1, page_size: 50, pages: 0 })

      await client.registry.listEntries({ page: 2, namespace: 'wip-terms' })

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/entries')
      expect(url).toContain('page=2')
      expect(url).toContain('namespace=wip-terms')
    })

    it('getEntry fetches by entry ID', async () => {
      mockJsonResponse({ entry_id: 'E-001', namespace: 'wip-terms', status: 'active' })

      const result = await client.registry.getEntry('E-001')

      expect(result.entry_id).toBe('E-001')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/entries/E-001')
    })

    it('searchEntries returns hits + total and threads limit (CASE-572)', async () => {
      mockJsonResponse({
        results: [{
          results: [
            { registry_id: 'E-001', matched_in: 'primary' },
            { registry_id: 'E-002', matched_in: 'synonym' },
          ],
          total_matches: 9124,
        }],
      })

      const result = await client.registry.searchEntries('test', {
        namespaces: ['wip-terms'],
        entityTypes: ['terms'],
        limit: 2,
      })

      expect(result.hits).toHaveLength(2)
      expect(result.hits[0].registry_id).toBe('E-001')
      expect(result.total).toBe(9124)
      const [url, options] = fetchMock.mock.calls[0]
      // CASE-568 follow-on: the real route has no /entries segment. The old
      // assertion pinned the wrong path — a mocked test verifying a 404.
      expect(url).toContain('/api/registry/search/by-term')
      expect(url).not.toContain('/entries/search/by-term')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body[0].limit).toBe(2)
    })

    it('searchEntries omits limit from the body when not given (strict backend model)', async () => {
      mockJsonResponse({ results: [{ results: [], total_matches: 0 }] })

      const result = await client.registry.searchEntries('nohit')

      expect(result.hits).toEqual([])
      expect(result.total).toBe(0)
      const [, options] = fetchMock.mock.calls[0]
      const body = JSON.parse(options.body)
      expect('limit' in body[0]).toBe(false)
    })

    it('searchEntries throws a per-item error instead of reporting no hits', async () => {
      // The Registry's answer to an unknown entity type ('term' is not one: the
      // types are plural): a 200 whose only item is an error.
      mockJsonResponse({
        results: [{
          status: 'error', error: "Invalid entity type 'term'", error_code: 'invalid_entity_type',
          results: [], total_matches: 0,
        }],
      })

      const err = await client.registry.searchEntries('x', { entityTypes: ['term'] }).catch((e) => e)

      expect(err).toBeInstanceOf(WipBulkItemError)
      expect(err.message).toBe("Invalid entity type 'term'")
      expect(err.errorCode).toBe('invalid_entity_type')
    })

    it('deleteNamespace returns the deletion status and sends no undeclared confirm', async () => {
      mockJsonResponse({ status: 'in_progress', namespace: 'old', steps_completed: 3, steps_total: 5 })

      const res = await client.registry.deleteNamespace('old', 'me', { force: true })

      expect(res.status).toBe('in_progress')
      expect(res.steps_total).toBe(5)
      const [url, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('DELETE')
      expect(url).toContain('/api/registry/namespaces/old')
      expect(url).toContain('deleted_by=me')
      expect(url).toContain('force=true')
      expect(url).not.toContain('confirm')
    })

    it('getDeletionStatus and resumeDeletion reach their routes', async () => {
      mockJsonResponse({ namespace: 'old', status: 'in_progress', steps: [] })
      await client.registry.getDeletionStatus('old')

      mockJsonResponse({ status: 'completed', namespace: 'old', summary: {} })
      const resumed = await client.registry.resumeDeletion('old')

      expect(fetchMock.mock.calls[0][0]).toContain('/api/registry/namespaces/old/deletion-status')
      expect(fetchMock.mock.calls[1][0]).toContain('/api/registry/namespaces/old/resume-delete')
      expect(fetchMock.mock.calls[1][1].method).toBe('POST')
      expect(resumed.status).toBe('completed')
    })

    it('unifiedSearch sends GET with params', async () => {
      mockJsonResponse({ items: [], total: 0 })

      await client.registry.unifiedSearch({ q: 'test', page_size: 10 })

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/entries/search')
      expect(url).toContain('q=test')
      expect(url).toContain('page_size=10')
    })

    it('addSynonym sends POST and unwraps result', async () => {
      mockJsonResponse({
        results: [{ status: 'added', registry_id: 'E-001' }],
      })

      const result = await client.registry.addSynonym({
        target_id: 'E-001',
        synonym_composite_key: { namespace: 'wip-terms', value: 'alias' },
      })

      expect(result.status).toBe('added')
      expect(result.registry_id).toBe('E-001')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/synonyms/add')
      expect(options.method).toBe('POST')
    })

    it('addSynonym resolves on already_exists (the entry holds the synonym)', async () => {
      mockJsonResponse({ results: [{ index: 0, status: 'already_exists', registry_id: 'E-001' }] })

      const result = await client.registry.addSynonym({
        target_id: 'E-001',
        synonym_composite_key: { namespace: 'wip-terms', value: 'alias' },
      })

      expect(result.status).toBe('already_exists')
    })

    it.each([
      ['addSynonym', 'target_not_found', (c: WipClient) => c.registry.addSynonym({ target_id: 'E-001', synonym_composite_key: { namespace: 'wip-terms', value: 'alias' } })],
      ['removeSynonym', 'not_found', (c: WipClient) => c.registry.removeSynonym({ target_id: 'E-001', synonym_composite_key: { namespace: 'wip-terms', value: 'alias' } })],
      ['mergeEntries', 'forbidden', (c: WipClient) => c.registry.mergeEntries({ preferred_id: 'E-001', deprecated_id: 'E-002' })],
      ['deactivateEntry', 'not_found', (c: WipClient) => c.registry.deactivateEntry('E-001')],
    ] as [string, string, (c: WipClient) => Promise<unknown>][])('%s throws a %s refusal with its error_code and details', async (method, status, call) => {
      mockJsonResponse({
        results: [{ index: 0, status, error: `refused: ${status}`, error_code: status, details: { why: 'x' } }],
      })

      const err = (await call(client).catch((e: unknown) => e)) as WipBulkItemError

      expect(err).toBeInstanceOf(WipBulkItemError)
      expect(err.message).toBe(`refused: ${status}`)
      expect(err.itemStatus).toBe(status)
      expect(err.errorCode).toBe(status)
      expect(err.details).toEqual({ why: 'x' })
    })

    it('removeSynonym sends POST and unwraps result', async () => {
      mockJsonResponse({
        results: [{ status: 'removed', registry_id: 'E-001' }],
      })

      const result = await client.registry.removeSynonym({
        target_id: 'E-001',
        synonym_composite_key: { namespace: 'wip-terms', value: 'alias' },
      })

      expect(result.status).toBe('removed')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/synonyms/remove')
      expect(options.method).toBe('POST')
    })

    it('mergeEntries sends POST and unwraps result', async () => {
      mockJsonResponse({
        results: [{ status: 'merged', preferred_id: 'E-001', deprecated_id: 'E-002' }],
      })

      const result = await client.registry.mergeEntries({
        preferred_id: 'E-001',
        deprecated_id: 'E-002',
      })

      expect(result.status).toBe('merged')
      expect(result.preferred_id).toBe('E-001')
      expect(result.deprecated_id).toBe('E-002')
    })

    it('deactivateEntry sends DELETE and unwraps result', async () => {
      mockJsonResponse({
        results: [{ status: 'deactivated' }],
      })

      const result = await client.registry.deactivateEntry('E-001', 'admin')

      expect(result.status).toBe('deactivated')
      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('DELETE')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ entry_id: 'E-001', updated_by: 'admin' }])
    })

    it('archiveNamespace sends POST', async () => {
      mockJsonResponse({ prefix: 'wip-terms', status: 'archived' })

      const result = await client.registry.archiveNamespace('wip-terms', 'admin')

      expect(result.status).toBe('archived')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/namespaces/wip-terms/archive')
      expect(url).toContain('archived_by=admin')
      expect(options.method).toBe('POST')
    })

    it('initializeWipNamespace sends POST', async () => {
      mockJsonResponse({ prefix: 'wip', status: 'active' })

      await client.registry.initializeWipNamespace()

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/registry/namespaces/initialize-wip')
      expect(options.method).toBe('POST')
    })
  })

  describe('FileStoreService', () => {
    it('listFiles sends GET with params', async () => {
      mockJsonResponse({ items: [], total: 0, page: 1, page_size: 50, pages: 0 })

      const result = await client.files.listFiles({ page: 1, status: 'active' })

      expect(result.items).toEqual([])
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files')
      expect(url).toContain('page=1')
      expect(url).toContain('status=active')
    })

    it('getFile fetches by ID', async () => {
      mockJsonResponse({ file_id: 'F-001', filename: 'test.pdf', status: 'active' })

      const result = await client.files.getFile('F-001')

      expect(result.file_id).toBe('F-001')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files/F-001')
    })

    it('uploadFile refuses a missing namespace before sending (the service requires it)', async () => {
      await expect(
        client.files.uploadFile(new Blob(['x']), 'x.txt', undefined, ''),
      ).rejects.toThrow('uploadFile needs the namespace')
      expect(fetchMock).not.toHaveBeenCalled()
    })

    it('file reads and writes pass the namespace that resolves a synonym id', async () => {
      fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify({ results: [{ index: 0, status: 'deleted', id: 'F-1' }] }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      })))
      await client.files.deleteFile('photo-1', 'media')
      await client.files.reactivateFiles(['photo-1'], 'media')
      await client.files.updateMetadata('photo-1', { description: 'd' }, 'media')
      await client.files.getFile('photo-1', 'media')
      await client.files.getDownloadUrl('photo-1', 60, 'media')

      for (const [url] of fetchMock.mock.calls) expect(url).toContain('namespace=media')
      expect(fetchMock.mock.calls[4][0]).toContain('expires_in=60')
    })

    it('uploadFile sends POST with FormData', async () => {
      mockJsonResponse({ file_id: 'F-001', filename: 'test.pdf' })

      const blob = new Blob(['test content'], { type: 'application/pdf' })
      await client.files.uploadFile(blob, 'test.pdf', {
        description: 'A test file',
        tags: ['test', 'pdf'],
        category: 'reports',
      }, 'docs')

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files')
      expect(options.method).toBe('POST')
      expect(options.body).toBeInstanceOf(FormData)
      const formData = options.body as FormData
      expect(formData.get('file')).toBeInstanceOf(Blob)
      expect(formData.get('description')).toBe('A test file')
      expect(formData.get('namespace')).toBe('docs')
      expect(formData.get('tags')).toBe('test,pdf')
      expect(formData.get('category')).toBe('reports')
    })

    it('getDownloadUrl fetches presigned URL', async () => {
      mockJsonResponse({
        file_id: 'F-001', filename: 'a.pdf', content_type: 'application/pdf', size_bytes: 10,
        download_url: 'https://minio.local/files/F-001', expires_in: 3600,
      })

      const result = await client.files.getDownloadUrl('F-001', 3600)

      expect(result.download_url).toContain('minio.local')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files/F-001/download')
      expect(url).toContain('expires_in=3600')
    })

    it('updateMetadata sends PATCH with file_id in body', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'updated', id: 'F-001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.files.updateMetadata('F-001', { description: 'Updated desc' })

      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('PATCH')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ description: 'Updated desc', file_id: 'F-001' }])
    })

    it('deleteFile and deleteFiles send force in each item when asked', async () => {
      fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify({
        results: [{ index: 0, status: 'deleted', id: 'F-1' }],
      }), { status: 200, headers: { 'Content-Type': 'application/json' } })))

      await client.files.deleteFile('F-1', undefined, { force: true })
      await client.files.deleteFiles(['F-1', 'F-2'], 'media', { force: true })
      await client.files.deleteFile('F-1')

      expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual([{ id: 'F-1', force: true }])
      expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual([{ id: 'F-1', force: true }, { id: 'F-2', force: true }])
      expect(fetchMock.mock.calls[1][0]).toContain('namespace=media')
      expect(JSON.parse(fetchMock.mock.calls[2][1].body)).toEqual([{ id: 'F-1' }])
    })

    it('uploadFile sends custom metadata as JSON and an empty description', async () => {
      mockJsonResponse({ file_id: 'F-1' })

      await client.files.uploadFile(new Blob(['x']), 'x.txt', { description: '', custom: { source: 'scanner' } }, 'docs')

      const form = fetchMock.mock.calls[0][1].body as FormData
      expect(form.get('description')).toBe('')
      expect(JSON.parse(form.get('custom') as string)).toEqual({ source: 'scanner' })
    })

    it('deleteFile sends DELETE with body', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'deleted', id: 'F-001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      await client.files.deleteFile('F-001')

      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('DELETE')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ id: 'F-001' }])
    })

    it('deleteFiles sends bulk DELETE', async () => {
      mockJsonResponse({
        results: [
          { index: 0, status: 'deleted', id: 'F-001' },
          { index: 1, status: 'deleted', id: 'F-002' },
        ],
        total: 2,
        succeeded: 2,
        failed: 0,
      })

      const result = await client.files.deleteFiles(['F-001', 'F-002'])

      expect(result.succeeded).toBe(2)
      const [, options] = fetchMock.mock.calls[0]
      expect(options.method).toBe('DELETE')
      const body = JSON.parse(options.body)
      expect(body).toEqual([{ id: 'F-001' }, { id: 'F-002' }])
    })

    it('reactivateFile sends bulk POST to /reactivate', async () => {
      mockJsonResponse({
        results: [{ index: 0, status: 'reactivated', id: 'F-001' }],
        total: 1,
        succeeded: 1,
        failed: 0,
      })

      const result = await client.files.reactivateFile('F-001')

      expect(result.status).toBe('reactivated')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files/reactivate')
      expect(options.method).toBe('POST')
      expect(JSON.parse(options.body)).toEqual([{ id: 'F-001' }])
    })

    it('reactivateFiles sends every id', async () => {
      mockJsonResponse({
        results: [
          { index: 0, status: 'reactivated', id: 'F-001' },
          { index: 1, status: 'unchanged', id: 'F-002' },
        ],
        total: 2,
        succeeded: 2,
        failed: 0,
      })

      const result = await client.files.reactivateFiles(['F-001', 'F-002'])

      expect(result.succeeded).toBe(2)
      const [, options] = fetchMock.mock.calls[0]
      expect(JSON.parse(options.body)).toEqual([{ id: 'F-001' }, { id: 'F-002' }])
    })

    it('hardDeleteFile sends DELETE to /hard endpoint', async () => {
      mockJsonResponse(undefined)

      await client.files.hardDeleteFile('F-001')

      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files/F-001/hard')
      expect(options.method).toBe('DELETE')
    })

    it('listOrphans sends GET with params', async () => {
      mockJsonResponse([{ file_id: 'F-003', filename: 'orphan.txt' }])

      const result = await client.files.listOrphans({ older_than_hours: 24, limit: 10 })

      expect(result).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files/orphans/list')
      expect(url).toContain('older_than_hours=24')
      expect(url).toContain('limit=10')
    })

    it('findByChecksum sends GET', async () => {
      mockJsonResponse([{ file_id: 'F-001' }])

      const result = await client.files.findByChecksum('sha256abc')

      expect(result).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files/by-checksum/sha256abc')
    })

    it('checkIntegrity sends GET', async () => {
      mockJsonResponse({ status: 'healthy', checked_at: '2026-01-01T00:00:00Z', summary: { storage_checked: 50 }, issues: [] })

      const result = await client.files.checkIntegrity()

      expect(result.summary.storage_checked).toBe(50)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files/health/integrity')
    })

    it('getFileDocuments sends GET with pagination', async () => {
      mockJsonResponse({ items: [], total: 0, page: 1, page_size: 10, pages: 0 })

      const result = await client.files.getFileDocuments('F-001', 2, 20)

      expect(result.total).toBe(0)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/document-store/files/F-001/documents')
      expect(url).toContain('page=2')
      expect(url).toContain('page_size=20')
    })
  })

  describe('ReportingSyncService', () => {
    it('triggerBatchSync reaches a template valued like a definition sync', async () => {
      // /sync/batch/terms is the term sync; a template valued "terms" is
      // only reachable under /sync/batch/template/.
      // A fresh response per call: a body can be read once.
      fetchMock.mockImplementation(async () => new Response(
        JSON.stringify({ job_id: 'j1', template_value: 'terms', status: 'pending' }), { status: 200 },
      ))

      await client.reporting.triggerBatchSync('terms', { namespace: 'ns-a' })
      await client.reporting.triggerBatchSync('a/b')

      expect(fetchMock.mock.calls[0][0]).toContain(
        '/api/reporting-sync/sync/batch/template/terms?namespace=ns-a',
      )
      expect(fetchMock.mock.calls[1][0]).toContain('/sync/batch/template/a%2Fb')
      expect(fetchMock.mock.calls[0][1]?.method).toBe('POST')
    })

    it('registerView sends POST with the request vocabulary (name, sql)', async () => {
      mockJsonResponse(
        {
          namespace: 'clintrial',
          name: 'v_study_search',
          schema_qualified: '"clintrial"."v_study_search"',
          created: true,
        },
        201,
      )

      const result = await client.reporting.registerView('clintrial', {
        name: 'v_study_search',
        sql: 'SELECT 1 AS a',
        registered_by: 'bootstrap',
      })

      expect(result.created).toBe(true)
      expect(result.schema_qualified).toBe('"clintrial"."v_study_search"')
      const [url, init] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/namespace/clintrial/views')
      expect(init?.method).toBe('POST')
      const body = JSON.parse(init?.body as string)
      expect(body).toEqual({
        name: 'v_study_search',
        sql: 'SELECT 1 AS a',
        registered_by: 'bootstrap',
      })
    })

    it('listViews sends GET and returns the views array', async () => {
      mockJsonResponse({
        namespace: 'clintrial',
        views: [
          {
            namespace: 'clintrial',
            name: 'v_study_search',
            sql: 'SELECT 1 AS a',
            registered_at: '2026-10-12T00:00:00Z',
            registered_by: 'bootstrap',
          },
        ],
      })

      const result = await client.reporting.listViews('clintrial')

      expect(result.views).toHaveLength(1)
      expect(result.views[0].name).toBe('v_study_search')
      expect(result.views[0].sql).toBe('SELECT 1 AS a')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/namespace/clintrial/views')
    })

    it('deleteView sends DELETE to the named view', async () => {
      mockJsonResponse({ namespace: 'clintrial', name: 'v_study_search', dropped: true })

      const result = await client.reporting.deleteView('clintrial', 'v_study_search')

      expect(result.dropped).toBe(true)
      expect(result.name).toBe('v_study_search')
      const [url, init] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/namespace/clintrial/views/v_study_search')
      expect(init?.method).toBe('DELETE')
    })

    it('getIntegrityCheck sends GET with params', async () => {
      mockJsonResponse({ status: 'ok', mismatches: [] })

      const result = await client.reporting.getIntegrityCheck({
        template_status: 'active',
        document_status: 'active',
        check_term_refs: true,
      })

      expect(result.status).toBe('ok')
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/health/integrity')
      expect(url).toContain('template_status=active')
      expect(url).toContain('document_status=active')
      expect(url).toContain('check_term_refs=true')
    })

    it('search sends POST with query', async () => {
      mockJsonResponse({ results: [{ id: 'D-001', type: 'document' }], total: 1 })

      const result = await client.reporting.search({
        query: 'patient',
        types: ['document'],
        limit: 10,
      })

      expect(result.results).toHaveLength(1)
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/search')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body.query).toBe('patient')
      expect(body.types).toEqual(['document'])
      expect(body.limit).toBe(10)
    })

    it('getRecentActivity sends GET', async () => {
      mockJsonResponse({ activities: [{ type: 'document', action: 'created' }] })

      const result = await client.reporting.getRecentActivity({ types: 'document', limit: 5 })

      expect(result.activities).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/activity/recent')
      expect(url).toContain('types=document')
      expect(url).toContain('limit=5')
    })

    it('getTermDocuments sends GET', async () => {
      mockJsonResponse({ documents: [{ document_id: 'D-001' }], total: 1 })

      const result = await client.reporting.getTermDocuments('0190b000-0000-7000-0000-000000000001', 50)

      expect(result.documents).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/references/term/0190b000-0000-7000-0000-000000000001/documents')
      expect(url).toContain('limit=50')
    })

    it('getEntityReferences sends GET', async () => {
      mockJsonResponse({
        entity: {
          entity_type: 'document', entity_id: 'D-001', entity_value: null, entity_label: null,
          entity_status: 'active', version: 1, created_at: null, updated_at: null, data: null,
          references: [{ ref_type: 'term', ref_id: '0190b000-0000-7000-0000-000000000001', ref_value: 'GB', ref_label: null, field_path: 'country', status: 'valid', error: null }],
          valid_refs: 1, broken_refs: 0, inactive_refs: 0,
        },
        error: null,
      })

      const result = await client.reporting.getEntityReferences('document', 'D-001')

      expect(result.entity?.references).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/entity/document/D-001/references')
    })

    it('getReferencedBy sends GET with limit', async () => {
      mockJsonResponse({ referenced_by: [{ type: 'document', id: 'D-001' }] })

      const result = await client.reporting.getReferencedBy('term', '0190b000-0000-7000-0000-000000000001', 50)

      expect(result.referenced_by).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/entity/term/0190b000-0000-7000-0000-000000000001/referenced-by')
      expect(url).toContain('limit=50')
    })

    it('healthCheck reads the routed /api/reporting-sync/health and is true only when healthy', async () => {
      mockJsonResponse({ status: 'healthy' })

      const result = await client.reporting.healthCheck()

      expect(result).toBe(true)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/health')
    })

    it('healthCheck is false for a degraded service (a 200 answer)', async () => {
      mockJsonResponse({ status: 'degraded' })

      expect(await client.reporting.healthCheck()).toBe(false)
    })

    it('healthCheck throws an authentication failure instead of reading it as down', async () => {
      mockJsonResponse({ detail: 'Invalid API key' }, 401)

      await expect(client.reporting.healthCheck()).rejects.toThrow('Invalid API key')
    })

    it('healthCheck returns false on failure', async () => {
      fetchMock.mockRejectedValue(new Error('Connection refused'))

      const result = await client.reporting.healthCheck()

      expect(result).toBe(false)
    })

    it('getSyncStatus sends GET', async () => {
      mockJsonResponse({
        running: true,
        connected_to_nats: true,
        connected_to_postgres: true,
        last_event_processed: '2026-03-29T12:00:00Z',
        events_processed: 42,
        events_failed: 0,
        tables_managed: 5,
      })

      const result = await client.reporting.getSyncStatus()

      expect(result.running).toBe(true)
      expect(result.events_processed).toBe(42)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/status')
    })

    it('runQuery sends POST with SQL and params', async () => {
      mockJsonResponse({
        columns: ['id', 'name'],
        rows: [['D-001', 'Test']],
        row_count: 1,
        truncated: false,
      })

      const result = await client.reporting.runQuery(
        'SELECT * FROM dnd_monster WHERE document_id = $1',
        ['D-001'],
        { timeout_seconds: 10, max_rows: 100 },
      )

      expect(result.columns).toEqual(['id', 'name'])
      expect(result.row_count).toBe(1)
      expect(result.truncated).toBe(false)
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/query')
      expect(options.method).toBe('POST')
      const body = JSON.parse(options.body)
      expect(body.sql).toBe('SELECT * FROM dnd_monster WHERE document_id = $1')
      expect(body.params).toEqual(['D-001'])
      expect(body.timeout_seconds).toBe(10)
      expect(body.max_rows).toBe(100)
    })

    it('runQuery sends POST with defaults when no options', async () => {
      mockJsonResponse({ columns: [], rows: [], row_count: 0, truncated: false })

      await client.reporting.runQuery('SELECT 1')

      const [, options] = fetchMock.mock.calls[0]
      const body = JSON.parse(options.body)
      expect(body.sql).toBe('SELECT 1')
      expect(body.params).toEqual([])
      expect(body.timeout_seconds).toBeUndefined()
      expect(body.max_rows).toBeUndefined()
      expect(body.namespace).toBeUndefined()
    })

    it('runQuery forwards namespace in the POST body', async () => {
      mockJsonResponse({ columns: [], rows: [], row_count: 0, truncated: false })

      await client.reporting.runQuery('SELECT * FROM doc_monster', undefined, {
        namespace: 'dnd-app',
      })

      const [, options] = fetchMock.mock.calls[0]
      const body = JSON.parse(options.body)
      expect(body.namespace).toBe('dnd-app')
    })

    it('getParity sends GET /parity with namespace, include_counts only when given', async () => {
      const parity = {
        namespace: 'kb', schema_name: 'kb', schema_present: true, table_count: 3,
        bookkeeping_tables_ok: true, bookkeeping_error: null, templates: [],
        templates_skipped_sync_disabled: 0, structural_issues: 0, count_mismatches: 0, ok: true,
      }
      mockJsonResponse(parity)
      const result = await client.reporting.getParity('kb')
      expect(result.ok).toBe(true)
      const url = new URL(fetchMock.mock.calls[0][0])
      expect(url.pathname).toBe('/api/reporting-sync/parity')
      expect(url.searchParams.get('namespace')).toBe('kb')
      expect(url.searchParams.has('include_counts')).toBe(false)

      mockJsonResponse(parity)
      await client.reporting.getParity('kb', { includeCounts: false })
      expect(new URL(fetchMock.mock.calls[1][0]).searchParams.get('include_counts')).toBe('false')
    })

    it('exportTableCsv sends GET /export/csv with table and namespace, returns a Blob', async () => {
      fetchMock.mockResolvedValue(new Response('id\r\n1\r\n', { status: 200, headers: { 'Content-Type': 'text/csv' } }))

      const blob = await client.reporting.exportTableCsv('doc_patient', 'clinic-a', { timeoutSeconds: 30 })

      expect(blob).toBeInstanceOf(Blob)
      expect(await blob.text()).toBe('id\r\n1\r\n')
      const [rawUrl, options] = fetchMock.mock.calls[0]
      const url = new URL(rawUrl)
      expect(options.method).toBe('GET')
      expect(url.pathname).toBe('/api/reporting-sync/export/csv')
      expect(url.searchParams.get('table')).toBe('doc_patient')
      expect(url.searchParams.get('namespace')).toBe('clinic-a')
      expect(url.searchParams.get('timeout_seconds')).toBe('30')
    })

    it('exportQueryCsv sends POST /export/csv; namespace only when given', async () => {
      fetchMock.mockImplementation(async () => new Response('n\r\n1\r\n', { status: 200 }))

      const blob = await client.reporting.exportQueryCsv('SELECT 1 AS n', { namespace: 'clinic-a', params: [7] })
      await client.reporting.exportQueryCsv('SELECT 1 AS n')

      expect(await blob.text()).toBe('n\r\n1\r\n')
      const [url, options] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/export/csv')
      expect(options.method).toBe('POST')
      expect(JSON.parse(options.body)).toEqual({ sql: 'SELECT 1 AS n', params: [7], namespace: 'clinic-a' })
      expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ sql: 'SELECT 1 AS n', params: [] })
    })

    it('listTables sends GET without filter', async () => {
      mockJsonResponse({ tables: [{ table_name: 'dnd_monster', row_count: 100 }] })

      const result = await client.reporting.listTables()

      expect(result.tables).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/tables')
      expect(url).not.toContain('table_name')
    })

    it('listTables sends GET with table name filter', async () => {
      mockJsonResponse({ tables: [{ table_name: 'dnd_monster', row_count: 100 }] })

      await client.reporting.listTables('dnd_monster')

      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/tables')
      expect(url).toContain('table_name=dnd_monster')
    })

    it('getTableSchema sends GET with template value', async () => {
      mockJsonResponse({
        template_value: 'DND_MONSTER',
        table_name: 'dnd_monster',
        columns: [{ name: 'document_id', type: 'text', nullable: false }],
        row_count: 100,
      })

      const result = await client.reporting.getTableSchema('DND_MONSTER', 'wip')

      expect(result.template_value).toBe('DND_MONSTER')
      expect(result.columns).toHaveLength(1)
      const [url] = fetchMock.mock.calls[0]
      expect(url).toContain('/api/reporting-sync/schema/DND_MONSTER')
    })

    it('activity and reference reads pass the namespace a multi-namespace key needs', async () => {
      fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify({ activities: [], documents: [], referencing_documents: [] }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      })))

      await client.reporting.getRecentActivity({ limit: 5, namespace: 'kb' })
      await client.reporting.getTermDocuments('T-1', 10, 'kb')
      await client.reporting.getReferencedBy('term', 'T-1', 20, 'kb')

      for (const [url] of fetchMock.mock.calls) expect(url).toContain('namespace=kb')
    })

    it('awaitSync passes the namespace to the query', async () => {
      mockJsonResponse({ columns: ['id'], rows: [['D-001']], row_count: 1, truncated: false })

      await client.reporting.awaitSync({ query: 'SELECT 1 FROM doc_monster', namespace: 'dnd' })

      const [, init] = fetchMock.mock.calls[0]
      expect(JSON.parse(init.body)).toMatchObject({ namespace: 'dnd', max_rows: 1 })
    })

    it('awaitSync outlives a table that does not exist yet and a 503', async () => {
      fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({
        detail: 'Query error: relation "dnd.doc_monster" does not exist',
      }), { status: 400, headers: { 'Content-Type': 'application/json' } }))
      fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'PostgreSQL unavailable' }),
        { status: 503, headers: { 'Content-Type': 'application/json' } }))
      fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({
        columns: ['id'], rows: [['D-001']], row_count: 1, truncated: false,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } }))

      await client.reporting.awaitSync({ query: 'SELECT 1 FROM doc_monster', timeout: 2000, interval: 10 })

      expect(fetchMock).toHaveBeenCalledTimes(3)
    })

    it('awaitSync throws an SQL mistake at once instead of waiting it out', async () => {
      fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify({
        detail: 'SQL syntax error: syntax error at or near "SELEC"',
      }), { status: 400, headers: { 'Content-Type': 'application/json' } })))

      await expect(
        client.reporting.awaitSync({ query: 'SELEC 1', timeout: 2000, interval: 10 }),
      ).rejects.toThrow('SQL syntax error')
      expect(fetchMock).toHaveBeenCalledTimes(1)
    })

    it('awaitSync names the last transient error when it times out', async () => {
      fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify({
        detail: 'Query error: relation "doc_monster" does not exist',
      }), { status: 400, headers: { 'Content-Type': 'application/json' } })))

      const err = await client.reporting.awaitSync({
        query: 'SELECT 1 FROM doc_monster', timeout: 100, interval: 20,
      }).catch((e: unknown) => e)
      expect(err).toBeInstanceOf(WipError)
      expect((err as WipError).detail).toBeInstanceOf(WipValidationError)
    })

    it('awaitSync throws a missing column at once: only a missing table or schema is waited out', async () => {
      fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify({
        detail: 'Query error: column "nme" does not exist',
      }), { status: 400, headers: { 'Content-Type': 'application/json' } })))

      await expect(
        client.reporting.awaitSync({ query: 'SELECT nme FROM doc_monster', timeout: 2000, interval: 10 }),
      ).rejects.toBeInstanceOf(WipValidationError)
      expect(fetchMock).toHaveBeenCalledTimes(1)
    })

    it('awaitSync does not blame an error a later poll got past', async () => {
      fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'PostgreSQL unavailable' }),
        { status: 503, headers: { 'Content-Type': 'application/json' } }))
      fetchMock.mockImplementation(() => Promise.resolve(new Response(JSON.stringify({
        columns: ['id'], rows: [], row_count: 0, truncated: false,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } })))

      const err = await client.reporting.awaitSync({
        query: 'SELECT 1 FROM doc_monster', timeout: 150, interval: 20,
      }).catch((e: unknown) => e)
      expect(err).toBeInstanceOf(WipError)
      expect((err as WipError).detail).toBeUndefined()
    })

    it('awaitSync asks the server to stop at the time left, and ends the wait when a 408 lands at the deadline', async () => {
      vi.useFakeTimers()
      try {
        // The server answers 408 once the wait's deadline has passed, so the
        // 408 ends the wait rather than sending it round again.
        fetchMock.mockImplementation(() => new Promise<Response>((resolve) => {
          setTimeout(() => resolve(new Response(JSON.stringify({
            detail: 'Query timed out after 3 seconds',
          }), { status: 408, headers: { 'Content-Type': 'application/json' } })), 3_000)
        }))

        const err = client.reporting.awaitSync({
          query: 'SELECT 1 FROM doc_monster', timeout: 2_500, interval: 10,
        }).catch((e: unknown) => e)
        await vi.runAllTimersAsync()
        const caught = await err
        expect(((caught as WipError).detail as WipError).statusCode).toBe(408)
        expect(fetchMock).toHaveBeenCalledTimes(1)
        const [, init] = fetchMock.mock.calls[0]
        expect(JSON.parse(init.body).timeout_seconds).toBe(3)
      } finally {
        vi.useRealTimers()
      }
    })

    it('awaitSync gives a hung poll the time left plus the grace, not the 30 s client default', async () => {
      vi.useFakeTimers()
      try {
        // A poll whose server never answers is cut off at the time left (2 s)
        // plus the 10 s response grace, not at the client's 30 s default.
        fetchMock.mockImplementation((_url: string, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
        }))

        let settled: unknown = 'pending'
        client.reporting.awaitSync({
          query: 'SELECT 1 FROM doc_monster', timeout: 2_000, interval: 10,
        }).catch((e: unknown) => { settled = e })
        await vi.advanceTimersByTimeAsync(20_000)

        expect(settled).toBeInstanceOf(WipError)
        expect((settled as WipError).detail).toBeInstanceOf(WipNetworkError)
        expect((settled as WipError).detail).toHaveProperty('message', 'Request timed out after 12000ms')
      } finally {
        vi.useRealTimers()
      }
    })

    it('awaitSync polls again after a 408 from a poll the 300 s maximum cut short', async () => {
      // A wait longer than the route's 300 s maximum caps each poll's time left
      // at 300 s. The first such poll answers 408 while the wait still has time,
      // so the wait polls again rather than ending.
      fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({
        detail: 'Query timed out after 300 seconds',
      }), { status: 408, headers: { 'Content-Type': 'application/json' } }))
      fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({
        columns: ['id'], rows: [['D-001']], row_count: 1, truncated: false,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } }))

      await client.reporting.awaitSync({
        query: 'SELECT 1 FROM doc_monster', timeout: 400_000, interval: 10,
      })
      expect(fetchMock).toHaveBeenCalledTimes(2)
      const [, firstInit] = fetchMock.mock.calls[0]
      expect(JSON.parse(firstInit.body).timeout_seconds).toBe(300)
    })

    it('awaitSync query mode resolves when row found', async () => {
      // First query: no rows
      fetchMock.mockResolvedValueOnce(
        new Response(JSON.stringify({
          columns: ['id'], rows: [], row_count: 0, truncated: false,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }),
      )
      // Second query: row found
      fetchMock.mockResolvedValueOnce(
        new Response(JSON.stringify({
          columns: ['id'], rows: [['D-001']], row_count: 1, truncated: false,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }),
      )

      await client.reporting.awaitSync({
        query: 'SELECT 1 FROM dnd_monster WHERE document_id = $1',
        params: ['D-001'],
        timeout: 2000,
        interval: 50,
      })

      expect(fetchMock).toHaveBeenCalledTimes(2)
    })

    it('awaitSync query mode throws on timeout when row not found', async () => {
      // Always return empty result (fresh Response each call)
      fetchMock.mockImplementation(() => Promise.resolve(
        new Response(JSON.stringify({
          columns: ['id'], rows: [], row_count: 0, truncated: false,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } }),
      ))

      await expect(
        client.reporting.awaitSync({
          query: 'SELECT 1 FROM missing_table',
          timeout: 200,
          interval: 50,
        }),
      ).rejects.toThrow('Sync timeout: expected data not found')
    })
  })

  describe('Auth header injection', () => {
    it('includes X-API-Key header', async () => {
      mockJsonResponse({})
      await client.defStore.listTerminologies()

      const [, options] = fetchMock.mock.calls[0]
      expect(options.headers['X-API-Key']).toBe('test-key')
    })

    it('setAuth changes auth provider', async () => {
      mockJsonResponse({})
      client.setAuth({ getHeaders: () => ({ Authorization: 'Bearer token123' }) })
      await client.defStore.listTerminologies()

      const [, options] = fetchMock.mock.calls[0]
      expect(options.headers['Authorization']).toBe('Bearer token123')
      expect(options.headers['X-API-Key']).toBeUndefined()
    })
  })
})
