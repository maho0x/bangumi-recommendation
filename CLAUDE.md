# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

The shared virtualenv is at `/mnt1/docker/bangumi_search/venv/`. Activate it or prefix commands with its Python path.

```bash
# Start the API server (development)
python recommendation_server.py

# Start/manage via PM2 (production)
pm2 start ecosystem.config.js
pm2 restart bangumi-recommendation
pm2 logs bangumi-recommendation

# Incremental vectorization — only encodes topics missing vectors
python update_vectors.py

# Check vectorization progress
python update_vectors.py --status

# Vectorize only a subset (testing)
python update_vectors.py --limit 100

# Full rebuild with schema migration + concurrent API calls (use when switching models)
python rebuild_vectors.py              # re-encodes all topics (--force by default)
python rebuild_vectors.py --dry-run    # show stats and token cost estimate
python rebuild_vectors.py --no-force   # only encode missing vectors
python rebuild_vectors.py --limit 100  # test with first 100 topics

# Run tests
pytest tests/

# Run a single test file
pytest tests/test_config.py -v
```

## Architecture

### Data Flow

The system has two parallel flows:

1. **Real-time recommendation**: Browser userscript (`recommendation.user.js`) calls `GET /recommend/topics/{id}` → `recommendation_server.py` → `VectorEngine.search_similar()` → pgvector 2-phase HNSW cosine similarity search → returns top-K similar topics.

2. **Background vectorization**: `background_vector_update_loop()` in the server polls for un-embedded topics every 60 s (or 5 s when there is a backlog) and calls `VectorEngine.initialize_vectors()` → `upsert_topic_vectors_batch()`. The standalone `update_vectors.py` script does the same thing but runs to completion (for initial bulk load or cron jobs).

### Embedding Model

`VectorEngine` (in `vector_engine.py`) handles all ML inference via an **external OpenAI-compatible embedding API** (e.g. SiliconFlow, OpenRouter). No local model/torch is loaded. The active model is `Qwen/Qwen3-Embedding-8B` (4096-dim vectors).

Encoding pipeline: primary `EMBEDDING_API_URL` → `EMBEDDING_API_URL_FALLBACK` on failure. Each call retries up to 3× with exponential backoff on transient errors (429, 502–504).

Optional reranking: if `RERANKER_ENABLED=True` and `RERANKER_API_URL` is set, the first page of results (`offset=0`) fetches `RERANKER_CANDIDATE_SIZE` candidates and reranks them via a Cohere/SiliconFlow-compatible `/rerank` endpoint.

### Database Schema

PostgreSQL + pgvector. The system adds one table to an existing database it does not own:

| Table | Ownership | Purpose |
|---|---|---|
| `topics` | read-only | Source of title/content to embed |
| `users` | read-only | Creator info for API responses |
| `groups` | read-only | Group metadata for API responses |
| `replies` | read-only | Used by trending score calculation |
| `topic_vectors` | writable | Stores `topic_id`, `embedding vector(4096)`, `text_hash` (MD5) |

The `text_hash` guards against re-encoding unchanged topics. It is computed as `MD5(MODEL_TAG + ":" + raw_text)` — changing `MODEL_TAG` in `.env` auto-invalidates all cached vectors and forces a full rebuild.

**HNSW index**: pgvector HNSW supports a maximum of 2000 dims for `vector` and 4000 dims for `halfvec`. At 4096 dims, the index uses binary quantization:
```sql
CREATE INDEX USING hnsw ((binary_quantize(embedding)::bit(4096)) bit_hamming_ops)
WITH (m = 24, ef_construction = 200)
```
Queries use 2-phase retrieval: ANN via bit hamming distance → exact cosine rerank on the candidate set. `HNSW_EF_SEARCH` is set per-query via `SET hnsw.ef_search = N`. `ANN_OVERSAMPLE_FACTOR` (default 4) controls how many ANN candidates are fetched before exact reranking.

### Caching

Optional in-process TTL cache (`ENABLE_CACHE=True`, from `cachetools.TTLCache`). Recommendation results cached under `rec:{topic_id}:{limit}:{offset}`, trending under `hot_topics:{group}:{limit}:{offset}`, both for `CACHE_TTL` seconds (up to `CACHE_MAX_SIZE` entries). The `/internal/vectorize` endpoint evicts matching in-process cache entries then triggers a Cloudflare cache purge (`CF_API_TOKEN`, `CF_ZONE_ID`).

### Key Configuration

All settings live in `config.py` (`RecommendationSettings`, pydantic-settings). Loaded from `.env` file. Required: `DB_PASSWORD`. Notable:
- `EMBEDDING_API_URL` / `EMBEDDING_API_KEY` / `EMBEDDING_MODEL` — primary embedding backend
- `EMBEDDING_API_URL_FALLBACK` / `EMBEDDING_API_KEY_FALLBACK` / `EMBEDDING_MODEL_FALLBACK` — fallback
- `RERANKER_ENABLED` / `RERANKER_API_URL` / `RERANKER_API_KEY` / `RERANKER_MODEL` — optional reranking
- `MODEL_TAG` — included in `text_hash`; change to force re-encode all vectors
- `VECTOR_DIM` — must match the embedding model output (currently 4096)
- `ENABLE_BACKGROUND_UPDATE` — disable to save API quota in low-traffic environments
- `TOP_K`, `HNSW_EF_SEARCH`, `ANN_OVERSAMPLE_FACTOR` — quality vs. speed tuning
- `SAME_AUTHOR_BOOST` (default 0.05) — similarity bonus for results by the same creator as the query topic
- `EMBEDDING_INSTRUCTION` — optional instruction prefix for Qwen3 instruction-tuned embedding (prepended as `Instruct: ...\nQuery: ...`); not included in `text_hash`, so changing it won't trigger a rebuild
- `INTERNAL_API_TOKEN` — bearer token required for `/internal/vectorize`; if unset, endpoint is open

### API Endpoints

| Method | Path | Notes |
|---|---|---|
| `GET` | `/recommend/topics/{topic_id}` | Main recommendation endpoint; returns **202** with `"pending": true` if topic has no vector yet (fires background auto-vectorization) |
| `GET` | `/recommend/trending` | Hot topics by `unique_participants * ln(1 + reply_count) * exp(-0.5 * age_days)` |
| `POST` | `/internal/vectorize?topic_id=N` | Manual trigger; 3-phase: fetch → encode (semaphore-limited) → save |
| `GET` | `/health` | Service health + vector count |

The `/internal/vectorize` endpoint deliberately releases the DB connection between the slow encode phase and the save phase to avoid exhausting the connection pool.

### Notable Utilities

- `check_topic_status.py` — one-off debug script to check if a topic exists in `topics` and has a vector in `topic_vectors`. Edit the hardcoded topic ID at the bottom before running.
- `test_api_providers.py` — manual test script for checking embedding API connectivity.
