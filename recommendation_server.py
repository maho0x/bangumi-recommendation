"""
Bangumi Recommendation API Server
FastAPI-based service for topic recommendations using vector similarity
"""
import logging
import os
import time
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional

import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, HTTPException, Depends, Response, BackgroundTasks, Header
from fastapi.responses import JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import httpx
from cachetools import TTLCache

from config import settings
from models import RecommendationResponse, HealthResponse, ErrorResponse, TrendingResponse
from vector_engine import VectorEngine
from trending_engine import get_hot_topics

# Configure logging
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL),
    format=settings.LOG_FORMAT
)
logger = logging.getLogger(__name__)


# ============================================
# Database Connection Pool
# ============================================
class Database:
    """Database connection pool manager"""
    _pool = None

    @classmethod
    def initialize(cls):
        """Initialize the connection pool"""
        try:
            cls._pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=settings.DB_MIN_CONNECTIONS,
                maxconn=settings.DB_MAX_CONNECTIONS,
                dbname=settings.DB_NAME,
                user=settings.DB_USER,
                password=settings.DB_PASSWORD,
                host=settings.DB_HOST,
                port=settings.DB_PORT
            )
            logger.info("🚀 Database connection pool initialized")
        except Exception as e:
            logger.error(f"❌ Database connection pool initialization failed: {e}")
            raise

    @classmethod
    def close(cls):
        """Close all connections in the pool"""
        if cls._pool:
            cls._pool.closeall()
            logger.info("💤 Database connection pool closed")

    @classmethod
    def get_connection(cls):
        """Get a connection from the pool"""
        if cls._pool is None:
            raise RuntimeError("Database pool not initialized")
        return cls._pool.getconn()

    @classmethod
    def return_connection(cls, conn):
        """Return a connection to the pool"""
        if cls._pool:
            cls._pool.putconn(conn)


# Global Vector Engine and in-process LRU cache
vector_engine: Optional[VectorEngine] = None
_lru_cache: Optional[TTLCache] = None          # recommendation cache (CACHE_TTL)
_trending_cache: Optional[TTLCache] = None     # trending cache (600s)

# Background task handle — module-level so lifespan shutdown can cancel it reliably.
_bg_task: Optional[asyncio.Task] = None

# Limit concurrent vectorization operations to avoid blocking the threadpool
_vectorize_semaphore = asyncio.Semaphore(3)

# Tracks topic IDs currently being auto-vectorized to prevent duplicate work.
_vectorizing_topics: set[int] = set()



# ============================================
# Lifespan Management
# ============================================


# ============================================
# Background Tasks
# ============================================
async def background_vector_update_loop():
    """
    Background loop to check for new topics and vectorize them.
    Runs in a separate thread to avoid blocking the async event loop.
    Content updates are handled by the scraper calling /internal/vectorize directly.
    """
    logger.info("🔄 Starting background vector update loop...")
    while True:
        try:
            count = await asyncio.to_thread(run_vector_update)
            if count > 0:
                logger.info(f"⚡ Vectorized {count} new topics")
                await asyncio.sleep(5)
            else:
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.info("🛑 Background vector update loop cancelled")
            break
        except Exception as e:
            logger.error(f"⚠️ Error in background vector update loop: {e}")
            await asyncio.sleep(5)

def run_vector_update() -> int:
    """Vectorize new topics (those with no vector yet). Runs in a thread pool."""
    if vector_engine is None:
        return 0
    conn = None
    try:
        conn = Database.get_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            count = vector_engine.initialize_vectors(cursor, limit=50)
            conn.commit()
            return count
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Vector update failed: {e}")
        return 0
    finally:
        if conn:
            Database.return_connection(conn)



def _sync_vectorize_topic(topic_id: int) -> bool:
    """
    Synchronous helper: fetch + encode + save a single topic.
    Used by _auto_vectorize (background fire-and-forget).
    Holds the DB connection during encoding — acceptable for background tasks.
    Returns True if the vector was updated.
    """
    conn = None
    try:
        conn = Database.get_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT t.id, t.title, t.content, "
                "COALESCE(g.title, t.group_slug) as group_name "
                "FROM topics t LEFT JOIN groups g ON t.group_slug = g.slug "
                "WHERE t.id = %s AND t.display = 1",
                (topic_id,),
            )
            topic = cursor.fetchone()
            if not topic:
                return False
            updated = vector_engine.upsert_topic_vector(
                cursor, topic['id'], topic['title'], topic['content'], topic.get('group_name')
            )
            if updated:
                conn.commit()
            return updated
    except Exception as e:
        if conn:
            conn.rollback()
        logger.warning(f"Auto-vectorization sync failed for topic {topic_id}: {e}")
        return False
    finally:
        if conn:
            Database.return_connection(conn)


# ============================================
# Auto-vectorization (fire-and-forget, triggered by 404 on /recommend)
# ============================================
async def _auto_vectorize(topic_id: int) -> None:
    """
    Triggered when a topic is requested but not yet vectorized.
    Runs in the background so the 202 response is returned immediately.
    _vectorizing_topics prevents duplicate concurrent work for the same topic.
    """
    if topic_id in _vectorizing_topics:
        return
    _vectorizing_topics.add(topic_id)
    try:
        async with _vectorize_semaphore:
            updated = await asyncio.to_thread(_sync_vectorize_topic, topic_id)
        if updated:
            logger.info(f"⚡ [Auto] Vectorized topic {topic_id}")
    except Exception as e:
        logger.warning(f"⚠️ [Auto] Vectorization failed for topic {topic_id}: {e}")
    finally:
        _vectorizing_topics.discard(topic_id)


# ============================================
# Cloudflare Integration
# ============================================
async def purge_cloudflare_cache(topic_id: int):
    """
    Purge Cloudflare cache for a specific topic ID.
    """
    if not settings.CF_API_TOKEN or not settings.CF_ZONE_ID:
        logger.warning(f"⚠️ Cloudflare credentials missing, skipping purge for topic {topic_id}")
        return

    try:
        url = f"https://api.cloudflare.com/client/v4/zones/{settings.CF_ZONE_ID}/purge_cache"
        topic_url = f"https://bgm.ry.mk/recommend/topics/{topic_id}"
        
        headers = {
            "Authorization": f"Bearer {settings.CF_API_TOKEN}",
            "Content-Type": "application/json"
        }
        
        payload = {
            "files": [topic_url]
        }
        
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, json=payload, headers=headers, timeout=10.0)
            
            if resp.status_code == 200 and resp.json().get("success"):
                logger.info(f"🧹 [Purge] Cloudflare cache cleared for {topic_url}")
            else:
                logger.error(f"❌ [Purge] Failed for {topic_url}: {resp.text}")
                
    except Exception as e:
        logger.error(f"❌ [Purge] Error purging topic {topic_id}: {e}")


# ============================================
# Lifespan Management
# ============================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application startup and shutdown"""
    global vector_engine
    
    # Startup
    logger.info("🚀 Starting Bangumi Recommendation Service...")
    
    try:
        # Validate settings
        settings.validate_settings()
        logger.info("✓ Configuration validated")
        
        # Initialize database
        Database.initialize()
        logger.info("✓ Database connection pool ready")
        
        # Verify pgvector extension
        conn = Database.get_connection()
        try:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute("SELECT * FROM pg_extension WHERE extname = 'vector'")
            if not cursor.fetchone():
                raise RuntimeError("pgvector extension not installed")
            logger.info("✓ pgvector extension verified")
        finally:
            Database.return_connection(conn)
        
        # Initialize vector engine
        vector_engine = VectorEngine(settings)
        # We no longer load the model at startup to save RAM and CPU.
        # It will be loaded lazily when /internal/vectorize is called.
        logger.info("✓ Vector engine initialized (lazy loading)")
        
        # Initialize in-process LRU caches
        if settings.ENABLE_CACHE:
            global _lru_cache, _trending_cache
            _lru_cache = TTLCache(maxsize=settings.CACHE_MAX_SIZE, ttl=settings.CACHE_TTL)
            _trending_cache = TTLCache(maxsize=256, ttl=600)
            logger.info(f"✓ LRU cache initialized (maxsize={settings.CACHE_MAX_SIZE}, ttl={settings.CACHE_TTL}s)")
            logger.info("✓ Trending cache initialized (maxsize=256, ttl=600s)")
        
        # Start background task if enabled
        if settings.ENABLE_BACKGROUND_UPDATE:
            global _bg_task
            _bg_task = asyncio.create_task(background_vector_update_loop())
            logger.info("✓ Background vector update loop started")
        else:
            logger.info("ℹ️ Background vector update loop is disabled")
        
        logger.info("✅ Service started successfully")
        logger.info(f"📡 API available at http://{settings.API_HOST}:{settings.API_PORT}")
        logger.info(f"📚 Docs available at http://{settings.API_HOST}:{settings.API_PORT}/docs")
        
    except Exception as e:
        logger.error(f"❌ Startup failed: {e}")
        raise
    
    yield
    
    # Shutdown
    logger.info("🛑 Shutting down...")
    
    # Cancel background task
    if _bg_task is not None:
        _bg_task.cancel()
        try:
            await _bg_task
        except asyncio.CancelledError:
            pass
            
    Database.close()
    logger.info("✅ Shutdown complete")


# ============================================
# FastAPI Application
# ============================================
app = FastAPI(
    title="Bangumi Recommendation API",
    description="Vector-based topic recommendation system for Bangumi",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json"
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# Serve static files (search UI)
_static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


# ============================================
# Dependency Injection
# ============================================
def get_db_cursor():
    """Dependency to get a database cursor"""
    conn = Database.get_connection()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        yield cursor
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error(f"Database operation failed: {e.__class__.__name__}: {e}")
        raise
    finally:
        cursor.close()
        Database.return_connection(conn)


# ============================================
# Sync DB helpers (run via asyncio.to_thread to avoid blocking the event loop)
# ============================================

def _sync_search_similar(topic_id: int, limit, offset: int):
    """Run vector similarity search in a thread pool with its own DB connection."""
    conn = Database.get_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            result = vector_engine.search_similar(cursor, topic_id, k=limit, offset=offset)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        Database.return_connection(conn)


def _sync_hot_topics(limit: int, offset: int, group):
    """Fetch trending topics in a thread pool with its own DB connection."""
    conn = Database.get_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            result = get_hot_topics(cursor, settings, limit=limit, offset=offset, group_slug=group)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        Database.return_connection(conn)


# ============================================
# API Endpoints
# ============================================

@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "service": "Bangumi Recommendation API",
        "version": "1.0.0",
        "status": "running",
        "docs": "/docs"
    }


@app.get(
    "/health",
    response_model=HealthResponse,
    summary="Health Check",
    description="Check service health and status"
)
def health_check(cursor = Depends(get_db_cursor)):
    """Health check endpoint"""
    try:
        # Check database connection
        cursor.execute("SELECT 1")
        database_connected = cursor.fetchone() is not None
        
        # Check pgvector extension
        cursor.execute("SELECT * FROM pg_extension WHERE extname = 'vector'")
        pgvector_installed = cursor.fetchone() is not None
        
        # Get vector count
        vector_count = vector_engine.get_vector_count(cursor) if vector_engine else 0
        
        # Check embedding API is configured
        model_loaded = vector_engine is not None and bool(settings.EMBEDDING_API_URL)

        status = "healthy" if all([
            database_connected,
            pgvector_installed,
            model_loaded
        ]) else "degraded"
        
        return HealthResponse(
            status=status,
            vector_count=vector_count,
            model_loaded=model_loaded,
            pgvector_installed=pgvector_installed,
            database_connected=database_connected
        )
        
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        return HealthResponse(
            status="unhealthy",
            vector_count=0,
            model_loaded=False,
            pgvector_installed=False,
            database_connected=False
        )


@app.get(
    "/recommend/topics/{topic_id}",
    response_model=RecommendationResponse,
    responses={
        404: {"model": ErrorResponse, "description": "Topic not found"},
        400: {"model": ErrorResponse, "description": "Invalid topic ID"},
        500: {"model": ErrorResponse, "description": "Internal server error"}
    },
    summary="Get Topic Recommendations",
    description="Get similar topics based on vector similarity"
)
async def get_recommendations(
    topic_id: int,
    response: Response,
    limit: Optional[int] = None,
    offset: int = 0,
):
    """
    Get recommendations for a specific topic.
    
    Args:
        topic_id: The topic ID to get recommendations for
        limit: Maximum number of recommendations (default: configured TOP_K)
        offset: Number of items to skip
        
    Returns:
        RecommendationResponse with similar topics
        
    Raises:
        HTTPException: 400 for invalid ID, 404 if topic not found, 500 for errors
    """
    start_time = time.time()
    
    try:
        # Validate topic_id
        if topic_id <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid topic ID: must be positive integer"
            )
        
        if vector_engine is None:
            raise HTTPException(
                status_code=500,
                detail="Vector engine not initialized"
            )
        
        # Validate limit
        if limit is not None:
            if limit < 1:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid limit: must be at least 1"
                )
            if limit > 100:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid limit: maximum is 100"
                )
        
        # Validate offset
        if offset < 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid offset: must be non-negative"
            )
        
        # Search for similar topics
        # Check cache first
        cache_key = f"rec:{topic_id}:{limit}:{offset}"
        if _lru_cache is not None:
            cached = _lru_cache.get(cache_key)
            if cached is not None:
                logger.info(f"🎯 Cache hit for topic {topic_id}")
                response.headers["Cache-Control"] = f"public, max-age={settings.CACHE_TTL}"
                return RecommendationResponse(
                    topic_id=topic_id,
                    recommendations=cached,
                    execution_time_ms=(time.time() - start_time) * 1000
                )

        try:
            # Run blocking DB search in a thread pool to avoid blocking the event loop
            recommendations = await asyncio.to_thread(
                _sync_search_similar, topic_id, limit, offset
            )
        except ValueError:
            # Topic not yet vectorized — trigger background vectorization and return pending
            asyncio.create_task(_auto_vectorize(topic_id))
            return JSONResponse(
                status_code=202,
                content={
                    "topic_id": topic_id,
                    "recommendations": [],
                    "pending": True,
                    "execution_time_ms": (time.time() - start_time) * 1000,
                },
                headers={"Cache-Control": "no-store"},
            )

        # Save to cache
        if _lru_cache is not None and recommendations:
            _lru_cache[cache_key] = recommendations
        
        # Calculate execution time
        execution_time_ms = (time.time() - start_time) * 1000
        
        logger.info(
            f"Recommendations for topic {topic_id}: "
            f"{len(recommendations)} results in {execution_time_ms:.2f}ms"
        )
        
        response.headers["Cache-Control"] = f"public, max-age={settings.CACHE_TTL}"
        
        return RecommendationResponse(
            topic_id=topic_id,
            recommendations=recommendations,
            execution_time_ms=execution_time_ms
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Recommendation failed for topic {topic_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Internal server error: {str(e)}"
        )


@app.post(
    "/internal/vectorize",
    summary="Trigger Vectorization",
    description="Internal endpoint to manually trigger vectorization for a topic",
    include_in_schema=False  # Hide from public docs
)
async def trigger_vectorization(
    topic_id: int,
    response: Response,
    background_tasks: BackgroundTasks,
    force: bool = False,
    x_internal_token: Optional[str] = Header(None),
):
    """
    Manually trigger vectorization for a topic.
    Manages DB connections manually to release the connection during the slow
    remote encoding step, preventing connection pool exhaustion.
    """
    if settings.INTERNAL_API_TOKEN and x_internal_token != settings.INTERNAL_API_TOKEN:
        raise HTTPException(status_code=403, detail="Unauthorized")

    if vector_engine is None:
        raise HTTPException(status_code=503, detail="Vector engine not initialized")

    # Never cache internal trigger endpoints
    response.headers["Cache-Control"] = "no-store"

    from fastapi.concurrency import run_in_threadpool

    # ── Phase 1: fetch topic data, then release connection ───────────────
    try:
        conn = Database.get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT t.id, t.title, t.content, "
                    "COALESCE(g.title, t.group_slug) as group_name "
                    "FROM topics t LEFT JOIN groups g ON t.group_slug = g.slug "
                    "WHERE t.id = %s",
                    (topic_id,),
                )
                topic = cursor.fetchone()

                if not topic:
                    raise HTTPException(status_code=404, detail="Topic not found")

                # Build text using the same format as the batch vectorizer
                raw_text, embed_text = vector_engine.build_embed_text(
                    topic['title'], topic['content'], topic['group_name'],
                    settings.EMBEDDING_INSTRUCTION,
                )
                text_hash = vector_engine.compute_text_hash(raw_text)

                cursor.execute(
                    "SELECT text_hash FROM topic_vectors WHERE topic_id = %s",
                    (topic_id,)
                )
                existing = cursor.fetchone()

                if not force and existing and existing['text_hash'] == text_hash:
                    return {"status": "skipped", "message": "No changes detected"}

                if force and existing:
                    cursor.execute(
                        "UPDATE topic_vectors SET text_hash = 'force_regenerate' WHERE topic_id = %s",
                        (topic_id,)
                    )
                    conn.commit()
        finally:
            Database.return_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Manual vectorization failed (fetch): {e.__class__.__name__}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # ── Phase 2: encode (slow, no DB connection held) ────────────────────
    try:
        async with _vectorize_semaphore:
            vector = await run_in_threadpool(vector_engine.encode_text, embed_text)
        if vector_engine.is_zero_vector(vector):
            raise ValueError("Encoding produced zero vector")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Manual vectorization failed (encode): {e.__class__.__name__}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # ── Phase 3: save vector, release connection ──────────────────────────
    try:
        conn = Database.get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("""
                    INSERT INTO topic_vectors (topic_id, embedding, text_hash)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (topic_id)
                    DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        text_hash = EXCLUDED.text_hash,
                        updated_at = NOW()
                    WHERE topic_vectors.text_hash != EXCLUDED.text_hash
                """, (topic_id, vector.tolist(), text_hash))
                conn.commit()
        finally:
            Database.return_connection(conn)
    except Exception as e:
        logger.error(f"Manual vectorization failed (save): {e.__class__.__name__}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    logger.info(f"⚡ [Trigger] Vectorized topic {topic_id}")

    # Clear in-process cache for this topic
    if _lru_cache is not None:
        keys = [k for k in list(_lru_cache) if k.startswith(f"rec:{topic_id}:")]
        for k in keys:
            _lru_cache.pop(k, None)
        if keys:
            logger.info(f"🧹 [Cache] Cleared {len(keys)} cache entries for topic {topic_id}")

    background_tasks.add_task(purge_cloudflare_cache, topic_id)
    return {"status": "updated", "topic_id": topic_id}


@app.get(
    "/recommend/trending",
    response_model=TrendingResponse,
    responses={
        500: {"model": ErrorResponse, "description": "Internal server error"}
    },
    summary="Get Trending Topics",
    description="Get current hot topics globally or for a specific group"
)
async def get_trending_topics(
    response: Response,
    limit: Optional[int] = None,
    offset: int = 0,
    group: Optional[str] = None,
):
    """
    Get recent hot topics based on reply count.
    """
    start_time = time.time()
    query_limit = limit or settings.TRENDING_TOP_K
    
    # Validate limit
    if query_limit < 1 or query_limit > 50:
        raise HTTPException(
            status_code=400,
            detail="Invalid limit: must be between 1 and 50"
        )
        
    try:
        # Check cache first
        cache_key = f"hot_topics:{group or 'global'}:{query_limit}:{offset}"
        if _trending_cache is not None:
            cached = _trending_cache.get(cache_key)
            if cached is not None:
                response.headers["Cache-Control"] = "public, max-age=600"
                return TrendingResponse(
                    trends=cached,
                    execution_time_ms=(time.time() - start_time) * 1000
                )

        # Fetch from DB in thread pool to avoid blocking the event loop
        trends = await asyncio.to_thread(_sync_hot_topics, query_limit, offset, group)
        
        execution_time_ms = (time.time() - start_time) * 1000
        
        resp = TrendingResponse(
            trends=trends,
            execution_time_ms=execution_time_ms
        )
        
        if _trending_cache is not None and trends:
            _trending_cache[cache_key] = trends
                
        # Cache header for client
        response.headers["Cache-Control"] = "public, max-age=600"
        
        return resp
        
    except Exception as e:
        logger.error(f"Failed to fetch hot topics: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Internal server error: {str(e)}"
        )

def _rrf_merge(list_a: list, list_b: list, k: int = 60, limit: int = 20) -> list:
    """
    Reciprocal Rank Fusion: blends two ranked lists into one.
    score(d) = Σ 1 / (k + rank_i)   (rank is 1-based)
    Items from list_a (keyword) are preferred on tie via insertion order.
    """
    scores: dict[int, float] = {}
    items:  dict[int, dict]  = {}

    for rank, item in enumerate(list_a, start=1):
        id_ = item['id']
        scores[id_] = scores.get(id_, 0.0) + 1.0 / (k + rank)
        items[id_] = item

    for rank, item in enumerate(list_b, start=1):
        id_ = item['id']
        scores[id_] = scores.get(id_, 0.0) + 1.0 / (k + rank)
        if id_ not in items:
            items[id_] = item

    sorted_ids = sorted(scores, key=lambda x: scores[x], reverse=True)
    return [items[i] for i in sorted_ids[:limit]]


def _sync_search_by_text(embed_text: str, raw_query: str, limit: int, offset: int):
    """
    Hybrid search: vector similarity + keyword match on title/content.
    First page (offset=0) uses RRF to merge both arms.
    Subsequent pages fall back to vector-only.
    """
    if vector_engine is None:
        raise RuntimeError("Vector engine not initialized")

    vector = vector_engine.encode_text(embed_text)
    conn = Database.get_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            if offset == 0:
                # Fetch more candidates so RRF has material to work with
                vec_results = vector_engine.search_by_vector(
                    cursor, vector, k=max(limit * 3, 30), offset=0
                )
                kw_results = vector_engine.keyword_search(cursor, raw_query, k=20)
                conn.commit()
                return _rrf_merge(kw_results, vec_results, k=60, limit=limit)
            else:
                result = vector_engine.search_by_vector(cursor, vector, k=limit, offset=offset)
                conn.commit()
                return result
    except Exception:
        conn.rollback()
        raise
    finally:
        Database.return_connection(conn)


@app.get(
    "/search/topics",
    summary="Search Topics by Text",
    description="Encode a free-text query and return semantically similar topics"
)
async def search_topics(
    q: str,
    limit: Optional[int] = None,
    offset: int = 0,
):
    """
    Semantic text search: encode query → vector → cosine similarity search.
    Returns topics sorted by similarity to the query.
    """
    start_time = time.time()

    q = q.strip()
    if not q:
        raise HTTPException(status_code=400, detail="Query cannot be empty")
    if len(q) > 500:
        raise HTTPException(status_code=400, detail="Query too long (max 500 characters)")

    if vector_engine is None:
        raise HTTPException(status_code=503, detail="Vector engine not initialized")

    query_limit = limit or settings.TOP_K
    if query_limit < 1 or query_limit > 50:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 50")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset must be non-negative")

    # Apply instruction prefix when configured (same as topic encoding)
    if settings.EMBEDDING_INSTRUCTION:
        embed_text = f"Instruct: {settings.EMBEDDING_INSTRUCTION}\nQuery: {q}"
    else:
        embed_text = q

    try:
        results = await asyncio.to_thread(_sync_search_by_text, embed_text, q, query_limit, offset)
    except Exception as e:
        logger.error(f"Text search failed for query '{q[:60]}': {e}")
        raise HTTPException(status_code=500, detail=str(e))

    execution_time_ms = (time.time() - start_time) * 1000
    logger.info(f"Text search '{q[:50]}': {len(results)} results in {execution_time_ms:.2f}ms")

    return {
        "query": q,
        "results": results,
        "execution_time_ms": execution_time_ms,
    }


@app.get("/recommend/health", include_in_schema=False)
async def health_alias(cursor=Depends(get_db_cursor)):
    """Alias of /health for reverse-proxy deployments under /recommend."""
    return health_check(cursor)


@app.get("/search", include_in_schema=False)
@app.get("/recommend/search", include_in_schema=False)
async def search_page():
    """Serve the vector search UI."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html")
    return FileResponse(path, media_type="text/html")


@app.get("/recommend/search/topics", include_in_schema=False)
async def search_topics_alias(
    q: str,
    limit: Optional[int] = None,
    offset: int = 0,
):
    """Alias of /search/topics for reverse-proxy deployments under /recommend."""
    return await search_topics(q=q, limit=limit, offset=offset)


# ============================================
# Main Entry Point
# ============================================
if __name__ == "__main__":
    import uvicorn
    
    uvicorn.run(
        "recommendation_server:app",
        host=settings.API_HOST,
        port=settings.API_PORT,
        reload=settings.API_RELOAD,
        log_level=settings.LOG_LEVEL.lower()
    )
