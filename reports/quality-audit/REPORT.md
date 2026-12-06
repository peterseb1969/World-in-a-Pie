# WIP Quality Audit Report
Generated: 2026-12-06 12:28 UTC | Commit: b6603098 | Mode: quick

## Summary

| Dimension | Status | Issues | Baseline | Delta |
|-----------|--------|--------|----------|-------|
| Ruff (Python lint) | PASS | 0 | — | — |
| mypy (Python types) | PASS | 0 | — | — |
| Vulture (dead Python code) | WARN | 1 | — | — |
| ShellCheck | PASS | 0 | — | — |
| ESLint (TS lint) | PASS | 0 | — | — |
| ts-prune (unused exports) | PASS | 0 | — | — |

## 1. Dead Code

### Python (vulture) — 1 issues

- `components/document-store/src/document_store/services/def_store_client.py:16: unused import 'set_def_store_transport' (90% confidence)`

### TypeScript (ts-prune) — 0 unused exports

No unused exports detected (or ts-prune not available).

## 2. Type Safety

### Python (mypy) — 0 errors

| Component | Errors |
|-----------|--------|
| auth-gateway | 0 |
| def-store | 0 |
| deployer | 0 |
| document-store | 0 |
| ingest-gateway | 0 |
| mcp-server | 0 |
| registry | 0 |
| reporting-sync | 0 |
| template-store | 0 |
| wip-auth | 0 |

### Vue/TypeScript (vue-tsc) — retired

No Vue UI lives in this repo (the legacy wip-console left with wip-deploy v2); the React console is checked in its own repo.

## 3. Linting

### Python (ruff) — 0 issues

No ruff issues.

### Vue/TypeScript (eslint) — 0 issues

No ESLint issues (or not available).

### Shell (shellcheck) — 0 issues

No shellcheck issues.

## 4. Test Coverage

*Skipped in quick mode. Run without `--quick` for coverage data.*

## 5. Complexity Hotspots

Top 20 functions by cyclomatic complexity (CC >= C):

| Rank | Function | CC | File:Line |
|------|----------|----|-----------|
| F | update_template | 48 | template-store/src/template_store/services/template_service.py:1982 |
| F | import_ontology | 42 | def-store/src/def_store/services/import_export.py:1143 |
| E | reconcile | 38 | def-store/src/def_store/services/term_reconcile.py:192 |
| E | _normalize_field_references | 38 | template-store/src/template_store/services/template_service.py:4364 |
| E | template_with_portable_refs | 34 | template-store/src/template_store/services/portable.py:83 |
| E | create_template | 33 | template-store/src/template_store/services/template_service.py:588 |
| D | create_templates_with_conflict_policy | 30 | template-store/src/template_store/services/template_service.py:2975 |
| D | _parse_obo_graph | 28 | def-store/src/def_store/services/import_export.py:963 |
| D | compute_template_compatibility | 27 | template-store/src/template_store/services/template_service.py:1847 |
| D | update_term | 24 | def-store/src/def_store/services/terminology_service.py:2066 |
| D | _validate_field_references | 24 | template-store/src/template_store/services/template_service.py:4708 |
| D | update_terminology | 23 | def-store/src/def_store/services/terminology_service.py:593 |
| D | update_table_schema | 23 | reporting-sync/src/reporting_sync/schema_manager.py:1177 |
| D | _build_data_model_markdown | 22 | mcp-server/src/wip_mcp/server.py:1468 |
| D | ensure_stream | 22 | libs/wip-auth/src/wip_auth/events.py:640 |
| D | TermReconcileService | 21 | def-store/src/def_store/services/term_reconcile.py:188 |
| D | _repair_endpoint_declarations | 21 | document-store/src/document_store/services/backup_engine.py:4153 |
| D | _validate_references | 21 | document-store/src/document_store/services/validation_service.py:2082 |
| D | _process_document_event | 21 | reporting-sync/src/reporting_sync/worker.py:145 |
| C | reserve_ids | 20 | registry/src/registry/api/entries.py:1427 |

## 6. API Consistency

All 167 endpoints across 26 files are compliant.

## 7. Dependency Health

### pip-audit — clean (or not installed)

### npm outdated — wip-client (9 packages)

| Package | Current | Wanted | Latest |
|---------|---------|--------|--------|
| @eslint/js | 9.39.4 | 9.39.5 | 10.0.1 |
| @types/node | 24.19.4 | 24.19.4 | 26.6.11 |
| @vitest/coverage-v8 | 3.2.4 | 3.2.7 | 5.1.2 |
| eslint | 9.39.4 | 9.39.5 | 10.16.0 |
| tsup | 8.5.1 | 8.5.1 | 9.0.0 |
| tsx | 4.21.0 | 4.23.15 | 4.23.15 |
| typescript | 5.9.3 | 5.9.3 | 7.0.2 |
| typescript-eslint | 8.57.1 | 8.74.0 | 8.74.0 |
| vitest | 3.2.4 | 3.2.7 | 5.1.2 |

### npm outdated — wip-react (14 packages)

| Package | Current | Wanted | Latest |
|---------|---------|--------|--------|
| @eslint/js | 9.39.4 | 9.39.5 | 10.0.1 |
| @tanstack/react-query | 5.90.21 | 5.108.6 | 5.108.6 |
| @testing-library/react | 16.3.2 | 16.3.3 | 16.3.3 |
| @types/node | 24.19.4 | 24.19.4 | 26.6.11 |
| @types/react | 18.3.28 | 18.3.32 | 19.3.3 |
| @vitest/coverage-v8 | 3.2.4 | 3.2.7 | 5.1.2 |
| eslint | 9.39.4 | 9.39.5 | 10.16.0 |
| jsdom | 28.1.0 | 28.1.0 | 31.0.1 |
| react | 18.3.1 | 18.3.1 | 19.3.1 |
| react-dom | 18.3.1 | 18.3.1 | 19.3.1 |
| tsup | 8.5.1 | 8.5.1 | 9.0.0 |
| typescript | 5.9.3 | 5.9.3 | 7.0.2 |
| typescript-eslint | 8.57.1 | 8.74.0 | 8.74.0 |
| vitest | 3.2.4 | 3.2.7 | 5.1.2 |


## 8. Security Audit

> Planned as a separate dedicated session.

