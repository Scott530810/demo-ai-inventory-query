# Changelog

## [3.0.0] - 2026-02-23

### Bug Fixes
- **`/tables` endpoint**: Fixed dict key access (was using index `row[0]` on `RealDictCursor` results)
- **`DatabaseClient.close()`**: Added missing method (was called by shutdown event but didn't exist)
- **Thread safety**: Removed unnecessary `QueryEngine` recreation on model switch; model is passed as parameter per-request

### Performance
- **Connection pool**: Replaced per-query connect/close with `ThreadedConnectionPool` (min=2, max=10)
- **SSE streaming**: New `/query/stream` endpoint pushes results progressively (SQL → results → LLM answer)

### Features
- **Query history**: Frontend localStorage + backend in-memory history (`GET /api/history`, `DELETE /api/history`)
- **Export**: CSV and JSON export buttons in Web UI
- **API key auth**: Optional `API_KEY` env var enables `X-API-Key` header authentication
- **Rate limiting**: 30 requests/minute per IP on query endpoints (via `slowapi`)
- **Keyboard shortcuts**: `Ctrl+Enter` send, `Ctrl+K` clear, `Ctrl+H` toggle history

### Improvements
- **Unified error handling**: Global exception handlers for consistent error responses
- **Environment variables**: Fixed default DB config to match docker-compose (`ambulance_db`/`ambulance`)
- **Docker health check**: Use Python `urllib` instead of `curl` for reliability in slim images
- **Frontend**: Loading skeleton animations, stream progress indicators, shortcut hints

## [2.4.0] - Previous

- Web UI with LLM/fast dual mode
- Model selector with recommended labels
- HTML table output
- Timing breakdown display
