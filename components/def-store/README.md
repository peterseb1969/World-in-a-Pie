# WIP Def-Store Service

Terminology and ontology management service for the World In a Pie ecosystem.

> **Note:** The curl examples below use direct service ports (e.g., `localhost:8002`) for local development and testing. In production and for application code, always use the Caddy reverse proxy at `https://<hostname>:8443/api/def-store/...` instead.

## Features

- **Terminology Management**: Create and manage controlled vocabularies
- **Term Management**: Add, update, deprecate terms within terminologies
- **Validation API**: Validate values against terminologies
- **Import/Export**: JSON and CSV support for bulk operations
- **Multi-language**: Translation support for internationalization
- **Hierarchical Terms**: Support for parent-child relationships
- **Registry Integration**: Automatic ID generation via WIP Registry
- **Ontology Relationships**: Create typed relationships between terms (`is_a`, `part_of`, `has_part`, `maps_to`, `related_to`, custom). Traverse hierarchies (ancestors, descendants, parents, children) with configurable depth. Cross-terminology relationships supported.

## Quick Start

### Development

```bash
# Ensure Registry service is running first
cd ../registry && podman-compose -f podman-compose.yml up -d --build

# Start Def-Store with hot reload
podman-compose -f podman-compose.yml up --build

# Access the API
curl http://localhost:8002/health

# View API documentation
open http://localhost:8002/docs
```

### Production

```bash
# Set environment variables
export API_KEY=$(openssl rand -hex 32)
export REGISTRY_API_KEY=your_registry_api_key

# Start services
podman-compose up -d
```

## Authentication

All endpoints require API key authentication via the `X-API-Key` header.

### Development API Key

For local development, the default API key is:
```
dev_master_key_for_testing
```

This is configured in `podman-compose.yml` via the `API_KEY` environment variable.

### Using the Swagger UI

1. Open http://localhost:8002/docs
2. Click the **"Authorize"** button (lock icon, top right)
3. Enter the API key: `dev_master_key_for_testing`
4. Click "Authorize" then "Close"
5. Now you can test any endpoint

## API Overview

### Terminologies

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/def-store/terminologies` | List terminologies |
| POST | `/api/def-store/terminologies` | Create terminologies (bulk) |
| PUT | `/api/def-store/terminologies` | Update terminologies (bulk) |
| DELETE | `/api/def-store/terminologies` | Delete terminologies (bulk) |
| GET | `/api/def-store/terminologies/{terminology_id}` | Get a terminology |
| GET | `/api/def-store/terminologies/by-value/{value}` | Get a terminology by value |
| GET | `/api/def-store/terminologies/{terminology_id}/dependencies` | Get terminology dependencies |
| POST | `/api/def-store/terminologies/{terminology_id}/reconcile` | Reconcile a terminology against a full desired term set |
| POST | `/api/def-store/terminologies/{terminology_id}/restore` | Restore a terminology |

### Terms

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/def-store/terminologies/{terminology_id}/terms` | List terms in a terminology |
| POST | `/api/def-store/terminologies/{terminology_id}/terms` | Create terms (bulk) |
| GET | `/api/def-store/terms/search` | Ranked term search (typeahead) |
| GET | `/api/def-store/terms/{term_id}` | Get a term by its id, `ns:terminology:value`, or (with `?terminology=`) its raw value; a value containing `/` is sent percent-encoded |
| PUT | `/api/def-store/terms` | Update terms (bulk) |
| DELETE | `/api/def-store/terms` | Delete terms (bulk) |
| POST | `/api/def-store/terms/deprecate` | Deprecate terms |
| POST | `/api/def-store/terms/merge` | Merge terms (absorb one term into another) |
| POST | `/api/def-store/validate` | Validate a value |
| POST | `/api/def-store/validate/bulk` | Validate multiple values |

### Import/Export

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/def-store/import-export/export/{terminology_id}` | Export terminology |
| GET | `/api/def-store/import-export/export` | Export all terminologies |
| POST | `/api/def-store/import-export/import` | Import terminology |
| POST | `/api/def-store/import-export/import/url` | Import from URL |
| POST | `/api/def-store/import-export/import-ontology` | Import OBO Graph JSON ontology |

### Ontology

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/def-store/ontology/term-relations` | Create term relations (bulk) |
| GET | `/api/def-store/ontology/term-relations` | List relations for a term |
| GET | `/api/def-store/ontology/term-relations/all` | List all relations (for batch sync) |
| DELETE | `/api/def-store/ontology/term-relations` | Delete term relations (bulk) |
| GET | `/api/def-store/ontology/terms/{term_id}/ancestors` | Get ancestors of a term |
| GET | `/api/def-store/ontology/terms/{term_id}/descendants` | Get descendants of a term |
| GET | `/api/def-store/ontology/terms/{term_id}/parents` | Get direct parents of a term |
| GET | `/api/def-store/ontology/terms/{term_id}/children` | Get direct children of a term |

The `{term_id}` of these routes and of `GET /terms/{term_id}` and
`GET /audit/terms/{term_id}` may be a value containing `/`.

### Audit

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/def-store/audit` | Get recent audit log entries |
| GET | `/api/def-store/audit/terminologies/{terminology_id}` | Get audit log for a terminology |
| GET | `/api/def-store/audit/terms/{term_id}` | Get audit log for a term |

### Maintenance

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/def-store/maintenance/reconcile-synonym-lifecycle` | Release the Registry synonyms of retired terminologies and terms (namespace admin) |
| POST | `/api/def-store/maintenance/registry-ghosts` | Find (and remove) Registry entries left behind by hard deletes (namespace admin) |

## Example Usage

### Create a terminology

```bash
curl -X POST http://localhost:8002/api/def-store/terminologies \
  -H "X-API-Key: dev_master_key_for_testing" \
  -H "Content-Type: application/json" \
  -d '[{
    "value": "DOC_STATUS",
    "label": "Document Status",
    "description": "Status codes for documents in the system"
  }]'
```

### Add terms

```bash
curl -X POST http://localhost:8002/api/def-store/terminologies/<terminology_id>/terms \
  -H "X-API-Key: dev_master_key_for_testing" \
  -H "Content-Type: application/json" \
  -d '[{
    "value": "draft",
    "label": "Draft",
    "description": "Document is in draft state",
    "sort_order": 1
  }]'
```

### Validate a value

```bash
curl -X POST "http://localhost:8002/api/def-store/validate?namespace=wip" \
  -H "X-API-Key: dev_master_key_for_testing" \
  -H "Content-Type: application/json" \
  -d '{
    "terminology_id": "DOC_STATUS",
    "value": "draft"
  }'
```

### Export a terminology

```bash
curl http://localhost:8002/api/def-store/import-export/export/DOC_STATUS?format=json \
  -H "X-API-Key: dev_master_key_for_testing"
```

### Import a terminology

```bash
curl -X POST "http://localhost:8002/api/def-store/import-export/import?format=json" \
  -H "X-API-Key: dev_master_key_for_testing" \
  -H "Content-Type: application/json" \
  -d '{
    "terminology": {
      "value": "PRIORITY",
      "label": "Priority Levels",
      "description": "Task priority levels"
    },
    "terms": [
      {"value": "low", "label": "Low", "sort_order": 1},
      {"value": "medium", "label": "Medium", "sort_order": 2},
      {"value": "high", "label": "High", "sort_order": 3}
    ]
  }'
```

## Data Model

### Terminology

| Field | Type | Description |
|-------|------|-------------|
| `terminology_id` | string | Unique ID from Registry (UUID7) |
| `value` | string | Unique code (e.g., DOC_STATUS) |
| `label` | string | Display name |
| `description` | string | Description |
| `status` | string | active, inactive |
| `namespace` | string | Namespace scope |

### Term

| Field | Type | Description |
|-------|------|-------------|
| `term_id` | string | Unique ID from Registry (UUID7) |
| `terminology_id` | string | Parent terminology ID |
| `value` | string | The canonical value stored/used |
| `label` | string | Display label |
| `aliases` | array | Alternative values that resolve to this term |
| `description` | string | Description |
| `sort_order` | integer | Display order |
| `parent_term_id` | string | Parent term for hierarchies |
| `translations` | array | Labels in other languages |
| `status` | string | active, inactive, deprecated |

## Project Structure

```
def-store/
├── src/def_store/
│   ├── api/                  # API endpoints
│   │   ├── terminologies.py
│   │   ├── terms.py
│   │   ├── import_export.py
│   │   └── auth.py
│   ├── models/               # Data models
│   │   ├── terminology.py
│   │   ├── term.py
│   │   └── api_models.py
│   ├── services/             # Business logic
│   │   ├── registry_client.py
│   │   ├── terminology_service.py
│   │   └── import_export.py
│   └── main.py               # FastAPI application
├── tests/                    # Test suite
├── podman-compose.yml        # Compose configuration
├── podman-compose.override.yml  # Dev overrides (auto-generated)
├── Dockerfile
└── requirements.txt
```

## Registry Integration

Def-Store uses the WIP Registry for ID generation:

| Entity | Namespace | ID Format | Example |
|--------|-----------|-----------|---------|
| Terminology | `wip-terminologies` | UUID7 (default) | `019def01-aaa1-7abc-...` |
| Term | `wip-terms` | UUID7 (default) | `019abc42-def3-7abc-...` |

Ensure the Registry service is running and WIP namespaces are initialized:
```bash
curl -X POST http://localhost:8001/api/registry/namespaces/initialize-wip \
  -H "X-API-Key: dev_master_key_for_testing"
```

## Testing

```bash
# Install test dependencies
pip install pytest pytest-asyncio httpx

# Run tests (requires MongoDB and Registry)
pytest tests/ -v
```

## License

Part of the World In a Pie project.
