<!-- Generated: 2026-12-03 | Files scanned: 531 | Token estimate: ~400 -->

# Dependencies — Reasoner

> Cut down in audit 8 (WS11-6): the hand-written per-file bodies had drifted (27 named files did not exist). This keeps only structure that `tests/unit/test_doc_paths.py` checks against the tree. For per-file detail load the folder map skill named below.

## Internal
The dependency rule and its two enforcement points are in `.importlinter` and `tests/architecture/test_layer_boundaries.py`. The remaining exceptions are listed in `.importlinter` under `# retire:` headers; `scripts/count_importlinter_exceptions.py` counts them.

## External Services
- LLM routing: OpenRouter (primary) plus direct provider adapters in `src/reasoner/infrastructure/llm/providers/direct.py`.
- Web search: Perplexity Sonar, Brave Search API, Tavily (`src/reasoner/infrastructure/search/`).
- Storage: SQLite or PostgreSQL; Valkey or Redis for distributed rate limiting (optional).
- Environment variables: `docs/ENVIRONMENT.md`.

## Frontend
`ui-next/package.json` is the source for frontend dependencies and their versions. Backend dependencies: `requirements.txt`.
