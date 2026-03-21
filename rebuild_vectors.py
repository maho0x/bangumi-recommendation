"""
Zero-downtime vector rebuild with shadow-table migration and dual-API parallelism.

Performance design:
  - Producer-consumer: DB fetch and API encoding run concurrently (no stall between pages)
  - Shared write connection pool: no per-batch connection creation overhead
  - WORKERS_PER_API workers per endpoint (round-robin batch assignment)
  - BATCH_SIZE texts per API call (larger = fewer round-trips)

Workflow (default):
  1. Create topic_vectors_new (shadow table) — live service keeps reading topic_vectors
  2. Re-encode all topics into topic_vectors_new using PRIMARY + FALLBACK APIs in parallel
  3. Delta-sync: copy vectors added to topic_vectors during the rebuild
  4. Build HNSW index on topic_vectors_new
  5. Atomic swap: topic_vectors ↔ topic_vectors_new  (< 1 ms DDL lock)
  6. Drop topic_vectors_old

Usage:
    python rebuild_vectors.py              # full shadow rebuild + auto-swap
    python rebuild_vectors.py --dry-run    # show stats + cost estimate only
    python rebuild_vectors.py --limit 100  # smoke-test (skips swap)
    python rebuild_vectors.py --resume     # skip rows already in shadow table
    python rebuild_vectors.py --no-swap    # build shadow but don't swap yet
    python rebuild_vectors.py --swap-only  # swap tables (shadow + index must exist)
    python rebuild_vectors.py --direct     # write directly to topic_vectors (old behaviour)
"""
import argparse
import hashlib
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from queue import Empty, Queue
from typing import Optional

import numpy as np
import psycopg2
import psycopg2.extras
import psycopg2.pool
from dotenv import load_dotenv
import httpx
from openai import OpenAI

load_dotenv()

from config import settings as app_settings
from vector_engine import VectorEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

def _strip_embeddings(url: str) -> str:
    return url[: -len("/embeddings")] if url.endswith("/embeddings") else url

# Primary API
API_KEY   = os.getenv("EMBEDDING_API_KEY") or os.getenv("OPENROUTER_API_KEY", "")
API_MODEL = os.getenv("EMBEDDING_MODEL") or os.getenv("OPENROUTER_MODEL", "qwen/qwen3-embedding-8b")
API_BASE  = (
    _strip_embeddings(os.getenv("EMBEDDING_API_URL") or "")
    or os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
)

# Fallback API
API_KEY_FB   = os.getenv("EMBEDDING_API_KEY_FALLBACK", "")
API_MODEL_FB = os.getenv("EMBEDDING_MODEL_FALLBACK") or API_MODEL
API_BASE_FB  = _strip_embeddings(os.getenv("EMBEDDING_API_URL_FALLBACK") or "")

VECTOR_DIM      = app_settings.VECTOR_DIM
BATCH_SIZE      = 100   # texts per API call (larger = fewer round-trips)
WORKERS_PER_API = 8     # concurrent workers per API endpoint
MAX_RETRIES     = 5
MODEL_TAG       = app_settings.MODEL_TAG
MAX_TEXT_CHARS  = app_settings.MAX_TEXT_LENGTH
PAGE_SIZE       = 2000  # rows fetched from DB per round-trip

# Rate limit: Nebius 600,000 TPM / (100 texts * ~67 tokens/text) ≈ 90 req/min
# Use 85 to leave a small safety margin.
RATE_LIMIT_RPM  = 85    # max API requests per minute (across all workers)

LIVE_TABLE   = "topic_vectors"
SHADOW_TABLE = "topic_vectors_new"

# ── Rate limiter ──────────────────────────────────────────────────────────────

class _RateLimiter:
    """Token-bucket rate limiter: enforces a max number of requests per minute."""
    def __init__(self, rpm: float):
        self._interval = 60.0 / rpm   # seconds between permits
        self._lock     = threading.Lock()
        self._next     = time.monotonic()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                if now >= self._next:
                    self._next = max(now, self._next) + self._interval
                    return
                wait = self._next - now
            time.sleep(min(wait, 0.05))

_rate_limiter = _RateLimiter(RATE_LIMIT_RPM)

# ── API clients ───────────────────────────────────────────────────────────────

@dataclass
class EmbedAPI:
    client: OpenAI
    model: str
    label: str

_timeout = httpx.Timeout(connect=60.0, read=120.0, write=30.0, pool=5.0)

_apis: list[EmbedAPI] = [
    EmbedAPI(
        client=OpenAI(api_key=API_KEY, base_url=API_BASE, timeout=_timeout),
        model=API_MODEL,
        label="primary",
    )
]

if API_KEY_FB and API_BASE_FB:
    _apis.append(EmbedAPI(
        client=OpenAI(api_key=API_KEY_FB, base_url=API_BASE_FB, timeout=_timeout),
        model=API_MODEL_FB,
        label="fallback",
    ))
    log.info(f"Dual-API mode: primary={API_BASE}  fallback={API_BASE_FB}")
else:
    log.info(f"Single-API mode: {API_BASE}")

TOTAL_WORKERS = WORKERS_PER_API * len(_apis)

# ── DB connection pool (shared by all worker threads for writes) ──────────────
# Created lazily in main so env vars are loaded first.
_write_pool: Optional[psycopg2.pool.ThreadedConnectionPool] = None

def init_write_pool() -> None:
    global _write_pool
    _write_pool = psycopg2.pool.ThreadedConnectionPool(
        minconn=5,
        maxconn=TOTAL_WORKERS + 10,
        dbname=os.getenv("DB_NAME", "bangumi_search"),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD"),
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=os.getenv("DB_PORT", "5432"),
        cursor_factory=psycopg2.extras.RealDictCursor,
    )

def get_conn() -> psycopg2.extensions.connection:
    """Get a standalone (non-pooled) connection for admin operations."""
    return psycopg2.connect(
        dbname=os.getenv("DB_NAME", "bangumi_search"),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD"),
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=os.getenv("DB_PORT", "5432"),
        cursor_factory=psycopg2.extras.RealDictCursor,
    )

# ── Text helpers ──────────────────────────────────────────────────────────────

def build_text(title: str, content: Optional[str], group_name: Optional[str] = None) -> str:
    raw_text, _ = VectorEngine.build_embed_text(title, content, group_name)
    return raw_text

def text_hash(text: str) -> str:
    return hashlib.md5(f"{MODEL_TAG}:{text}".encode()).hexdigest()

# ── Shadow table management ───────────────────────────────────────────────────

def create_shadow_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {SHADOW_TABLE} (
                topic_id  INTEGER PRIMARY KEY,
                embedding vector({VECTOR_DIM}),
                text_hash VARCHAR(32),
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            )
        """)
        conn.commit()
    log.info(f"Shadow table {SHADOW_TABLE} ready")

def get_shadow_max_id(conn) -> int:
    with conn.cursor() as cur:
        cur.execute(f"SELECT COALESCE(MAX(topic_id), 0) AS m FROM {SHADOW_TABLE}")
        return cur.fetchone()["m"]

def delta_sync(conn) -> int:
    """Copy live-table vectors for topics created while the rebuild was running."""
    with conn.cursor() as cur:
        cur.execute(f"""
            INSERT INTO {SHADOW_TABLE} (topic_id, embedding, text_hash, updated_at)
            SELECT topic_id, embedding, text_hash, updated_at
            FROM   {LIVE_TABLE}
            WHERE  topic_id NOT IN (SELECT topic_id FROM {SHADOW_TABLE})
            ON CONFLICT (topic_id) DO NOTHING
        """)
        copied = cur.rowcount
        conn.commit()
    return copied

def build_hnsw_index(conn, table: str) -> None:
    log.info(f"Building HNSW index on {table} (this may take a while)…")
    with conn.cursor() as cur:
        cur.execute(f"DROP INDEX IF EXISTS {table}_embedding_idx")
        conn.commit()
        cur.execute("SET statement_timeout = 0")
        cur.execute(f"""
            CREATE INDEX {table}_embedding_idx
            ON {table}
            USING hnsw ((binary_quantize(embedding)::bit({VECTOR_DIM})) bit_hamming_ops)
            WITH (m = 24, ef_construction = 200)
        """)
        conn.commit()
    log.info(f"✅ HNSW index built on {table}")

def swap_tables(conn) -> None:
    log.info("⚙️  Swapping tables…")
    with conn.cursor() as cur:
        cur.execute("BEGIN")
        cur.execute(f"ALTER TABLE {LIVE_TABLE}   RENAME TO topic_vectors_old")
        cur.execute(f"ALTER TABLE {SHADOW_TABLE} RENAME TO {LIVE_TABLE}")
        conn.commit()
    log.info("✅ Swap complete: topic_vectors_new → topic_vectors")
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS topic_vectors_old")
        conn.commit()
    log.info("🗑  Dropped topic_vectors_old")

# ── Embedding ─────────────────────────────────────────────────────────────────

def api_embed(texts: list[str], api: EmbedAPI) -> np.ndarray:
    texts = [t[:MAX_TEXT_CHARS] for t in texts]
    for attempt in range(MAX_RETRIES):
        try:
            _rate_limiter.acquire()
            resp = api.client.embeddings.create(model=api.model, input=texts)
            if not resp.data:
                raise ValueError("No embedding data received")
            vecs = np.array([d.embedding for d in resp.data], dtype=np.float32)
            if vecs.shape != (len(texts), VECTOR_DIM):
                raise ValueError(f"Unexpected shape: {vecs.shape}")
            return vecs
        except Exception as e:
            if attempt == MAX_RETRIES - 1:
                raise
            wait = 5 * (2 ** attempt)   # 5s, 10s, 20s, 40s
            log.warning(
                f"[{api.label}] attempt {attempt+1}/{MAX_RETRIES}: {e} — retrying in {wait}s"
            )
            time.sleep(wait)

def api_embed_safe(texts: list[str], api: EmbedAPI) -> list[Optional[np.ndarray]]:
    try:
        return list(api_embed(texts, api))
    except Exception as e:
        log.warning(f"[{api.label}] Batch of {len(texts)} failed ({e}), retrying one-by-one")
        results = []
        for text in texts:
            try:
                results.append(api_embed([text], api)[0])
            except Exception as e2:
                log.error(f"[{api.label}] Single item failed ({text[:60]!r}): {e2}")
                results.append(None)
        return results

# ── Core rebuild ──────────────────────────────────────────────────────────────

def upsert_rows(rows: list[tuple], table: str) -> None:
    """Upsert rows using a connection from the shared pool."""
    if not rows:
        return
    conn = _write_pool.getconn()
    try:
        with conn.cursor() as cur:
            psycopg2.extras.execute_values(cur, f"""
                INSERT INTO {table} (topic_id, embedding, text_hash)
                VALUES %s
                ON CONFLICT (topic_id) DO UPDATE SET
                    embedding  = EXCLUDED.embedding,
                    text_hash  = EXCLUDED.text_hash,
                    updated_at = NOW()
            """, rows)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        _write_pool.putconn(conn)

def process_batch(batch: list[dict], table: str, api: EmbedAPI) -> tuple[int, int]:
    """Encode and upsert one batch. Returns (ok, skipped)."""
    texts  = [build_text(t["title"], t["content"], t.get("group_name")) for t in batch]
    hashes = [text_hash(txt) for txt in texts]
    vecs   = api_embed_safe(texts, api)

    rows = []
    for topic, vec, h in zip(batch, vecs, hashes):
        if vec is None:
            log.warning(f"Topic {topic['id']}: skipped (API failed)")
            continue
        if np.all(vec == 0) or not np.all(np.isfinite(vec)):
            log.warning(f"Topic {topic['id']}: bad vector, skipping")
            continue
        rows.append((topic["id"], vec.tolist(), h))

    upsert_rows(rows, table)
    return len(rows), len(batch) - len(rows)

def fetch_page(conn, after_id: int, page_size: int, resume: bool, table: str) -> list:
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        if resume:
            cur.execute(f"""
                SELECT t.id, t.title, t.content,
                       COALESCE(g.title, t.group_slug) AS group_name
                FROM topics t
                LEFT JOIN groups g ON t.group_slug = g.slug
                LEFT JOIN {table} tv ON t.id = tv.topic_id
                WHERE t.display = 1
                  AND t.id > %s
                  AND tv.topic_id IS NULL
                ORDER BY t.id
                LIMIT %s
            """, (after_id, page_size))
        else:
            cur.execute("""
                SELECT t.id, t.title, t.content,
                       COALESCE(g.title, t.group_slug) AS group_name
                FROM topics t
                LEFT JOIN groups g ON t.group_slug = g.slug
                WHERE t.display = 1
                  AND t.id > %s
                ORDER BY t.id
                LIMIT %s
            """, (after_id, page_size))
        return cur.fetchall()


def run_rebuild(
    total: int,
    limit: Optional[int],
    target_table: str,
    resume: bool,
) -> None:
    """
    Producer-consumer rebuild:
      - One producer thread fetches pages from DB and queues individual batches.
      - TOTAL_WORKERS consumer threads encode + upsert, assigned to APIs round-robin.
    The queue has bounded depth (backpressure) so the producer doesn't race too far ahead.
    """
    if total == 0:
        log.info("Nothing to encode.")
        return

    # Bounded queue: backpressure keeps memory usage under control
    QUEUE_DEPTH = TOTAL_WORKERS * 4
    q: Queue = Queue(maxsize=QUEUE_DEPTH)

    # Shared counters (protected by lock)
    counters = {"ok": 0, "skip": 0, "err": 0, "topics_done": 0}
    lock = threading.Lock()
    t0 = time.time()

    # ── Producer ──────────────────────────────────────────────────────────────
    def producer() -> None:
        conn = get_conn()
        after_id = 0
        if resume:
            with conn.cursor() as _cur:
                _cur.execute(f"SELECT COALESCE(MAX(topic_id), 0) AS m FROM {target_table}")
                after_id = _cur.fetchone()["m"]
            log.info(f"Resuming from topic_id > {after_id} (table={target_table})")
        enqueued = 0
        try:
            while True:
                fs = min(PAGE_SIZE, limit - enqueued) if limit else PAGE_SIZE
                if fs <= 0:
                    break
                page = fetch_page(conn, after_id, fs, resume, target_table)
                if not page:
                    break
                after_id = page[-1]["id"]
                for i in range(0, len(page), BATCH_SIZE):
                    q.put(page[i : i + BATCH_SIZE])
                enqueued += len(page)
        finally:
            conn.close()
            # Poison pills — one per worker
            for _ in range(TOTAL_WORKERS):
                q.put(None)

    # ── Consumers ─────────────────────────────────────────────────────────────
    # Assign workers to APIs round-robin: worker 0→primary, 1→fallback, 2→primary…
    worker_apis = [_apis[i % len(_apis)] for i in range(TOTAL_WORKERS)]

    def worker(api: EmbedAPI) -> None:
        while True:
            batch = q.get()
            if batch is None:
                break
            try:
                ok, skip = process_batch(batch, target_table, api)
                with lock:
                    counters["ok"] += ok
                    counters["skip"] += skip
                    counters["topics_done"] += len(batch)
            except Exception as e:
                with lock:
                    counters["err"] += len(batch)
                    counters["topics_done"] += len(batch)
                log.error(f"[{api.label}] Batch failed: {e}")

    # ── Launch threads ────────────────────────────────────────────────────────
    producer_thread = threading.Thread(target=producer, name="producer", daemon=True)
    worker_threads = [
        threading.Thread(target=worker, args=(api,), name=f"worker-{i}", daemon=True)
        for i, api in enumerate(worker_apis)
    ]

    producer_thread.start()
    for t in worker_threads:
        t.start()

    # ── Progress reporting ────────────────────────────────────────────────────
    while producer_thread.is_alive() or not q.empty():
        time.sleep(10)
        with lock:
            done = counters["topics_done"]
        elapsed = time.time() - t0
        rate = done / elapsed if elapsed else 0
        eta  = (total - done) / rate if rate and done < total else 0
        log.info(
            f"Progress: {done}/{total} ({100*done/total:.1f}%) | "
            f"{rate:.1f} topics/s | ETA {eta:.0f}s | "
            f"ok={counters['ok']} skip={counters['skip']} err={counters['err']} | "
            f"queue={q.qsize()}"
        )

    producer_thread.join()
    for t in worker_threads:
        t.join()

    elapsed = time.time() - t0
    log.info(
        f"✅ Encoding done in {elapsed:.0f}s — "
        f"ok={counters['ok']} skip={counters['skip']} err={counters['err']}"
    )

# ── Main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not API_KEY:
        log.error("No API key. Set EMBEDDING_API_KEY in .env.")
        sys.exit(1)

    parser = argparse.ArgumentParser(
        description="Zero-downtime vector rebuild via shadow table."
    )
    parser.add_argument("--dry-run",   action="store_true", help="Show stats only, no changes")
    parser.add_argument("--limit",     type=int,            help="Only process first N topics (skips swap)")
    parser.add_argument("--resume",    action="store_true", help="Skip topics already in shadow table")
    parser.add_argument("--no-swap",   action="store_true", help="Build shadow but do not swap")
    parser.add_argument("--swap-only", action="store_true", help="Swap tables only (shadow + index must exist)")
    parser.add_argument("--direct",    action="store_true", help="Write directly to topic_vectors (no shadow)")
    args = parser.parse_args()

    # ── dry-run ───────────────────────────────────────────────────────────────
    if args.dry_run:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM topics WHERE display=1")
            total = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM topic_vectors")
            vecs = cur.fetchone()["n"]
            cur.execute(
                "SELECT COALESCE(SUM(LENGTH(COALESCE(title,'')) + LENGTH(COALESCE(content,''))), 0) AS c "
                "FROM topics WHERE display=1"
            )
            chars = cur.fetchone()["c"]
        conn.close()
        est_tokens = chars / 1.2
        rate_est   = BATCH_SIZE * WORKERS_PER_API * len(_apis) / 3  # ~3s per call
        eta_min    = total / rate_est / 60
        log.info(f"Topics: {total}  Vectors: {vecs}  Missing: {total - vecs}")
        log.info(f"Est. tokens: {est_tokens/1e6:.1f}M")
        log.info(
            f"Throughput estimate: {rate_est:.0f} topics/s with {TOTAL_WORKERS} workers "
            f"→ ETA ~{eta_min:.0f} min"
        )
        sys.exit(0)

    # ── swap-only ─────────────────────────────────────────────────────────────
    if args.swap_only:
        conn = get_conn()
        swap_tables(conn)
        conn.close()
        sys.exit(0)

    # ── determine target table ────────────────────────────────────────────────
    target  = LIVE_TABLE if args.direct else SHADOW_TABLE
    do_swap = not args.direct and not args.no_swap and not args.limit

    if not args.direct:
        conn = get_conn()
        create_shadow_table(conn)
        conn.close()

    # Count total topics for progress display
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM topics WHERE display=1")
        total = cur.fetchone()["n"]
    conn.close()
    if args.limit:
        total = min(total, args.limit)

    # ── encode ────────────────────────────────────────────────────────────────
    init_write_pool()
    try:
        run_rebuild(total=total, limit=args.limit, target_table=target, resume=args.resume)
    finally:
        if _write_pool:
            _write_pool.closeall()

    # ── post-encode steps (shadow mode, full run only) ────────────────────────
    if not args.direct and not args.limit:
        conn = get_conn()

        copied = delta_sync(conn)
        if copied:
            log.info(f"Delta sync: copied {copied} rows from live table")

        build_hnsw_index(conn, SHADOW_TABLE)
        conn.close()

        if do_swap:
            conn = get_conn()
            swap_tables(conn)
            conn.close()
        else:
            log.info(f"{SHADOW_TABLE} is ready. Run --swap-only to cut over.")

    elif args.direct and not args.limit:
        conn = get_conn()
        build_hnsw_index(conn, LIVE_TABLE)
        conn.close()
    else:
        log.info("Skipping index rebuild and swap (--limit mode)")
