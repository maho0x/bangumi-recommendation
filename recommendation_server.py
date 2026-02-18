"""
Bangumi Recommendation API Server
FastAPI-based service for topic recommendations using vector similarity
"""
import logging
import time
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional

import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, HTTPException, Depends, Response, BackgroundTasks
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import json
import httpx
import redis.asyncio as redis

from config import settings
from models import RecommendationResponse, HealthResponse, ErrorResponse
from vector_engine import VectorEngine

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


# Global Vector Engine and Redis client
vector_engine: Optional[VectorEngine] = None
redis_client: Optional[redis.Redis] = None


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
    """
    logger.info("🔄 Starting background vector update loop...")
    health_check_counter = 0
    
    while True:
        try:
            # Periodic health check every 5 iterations (~5 min when idle)
            health_check_counter += 1
            if health_check_counter % 5 == 1 and vector_engine:
                healthy = await asyncio.to_thread(vector_engine.check_remote_health)
                if not healthy:
                    logger.warning("⏭️ Skipping vectorization: remote service unhealthy")
                    await asyncio.sleep(30)
                    continue

            # Run blocking update logic in a thread
            count = await asyncio.to_thread(run_vector_update)
            
            if count > 0:
                logger.info(f"⚡ Vectorized {count} new topics")
                # If we found work, check again soon
                await asyncio.sleep(5)
            else:
                # If no work, sleep longer
                await asyncio.sleep(60)
                
        except asyncio.CancelledError:
            logger.info("🛑 Background vector update loop cancelled")
            break
        except Exception as e:
            logger.error(f"⚠️ Error in background vector update loop: {e}")
            await asyncio.sleep(5)

def run_vector_update() -> int:
    """
    Synchronous function to perform vector update.
    This runs in a thread pool.
    """
    if vector_engine is None:
        return 0
        
    conn = None
    try:
        conn = Database.get_connection()
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            # Process up to 50 topics at a time to keep it responsive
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
        
        # Initialize Redis cache
        if settings.ENABLE_CACHE and settings.REDIS_URL:
            try:
                global redis_client
                redis_client = redis.from_url(
                    settings.REDIS_URL, 
                    encoding="utf-8", 
                    decode_responses=True
                )
                await redis_client.ping()
                logger.info("✓ Redis cache initialized")
            except Exception as e:
                logger.error(f"❌ Redis cache initialization failed: {e}")
                redis_client = None
        
        # Start background task if enabled
        if settings.ENABLE_BACKGROUND_UPDATE:
            bg_task = asyncio.create_task(background_vector_update_loop())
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
    if 'bg_task' in locals():
        bg_task.cancel()
        try:
            await bg_task
        except asyncio.CancelledError:
            pass
            
    if redis_client:
        await redis_client.close()
            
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
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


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
async def health_check(cursor = Depends(get_db_cursor)):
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
        
        # Check model loaded
        model_loaded = vector_engine is not None and vector_engine.model is not None
        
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
    cursor = Depends(get_db_cursor)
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
        try:
            # Check cache first
            cache_key = f"rec:{topic_id}:{limit}:{offset}"
            if redis_client and settings.ENABLE_CACHE:
                try:
                    cached_data = await redis_client.get(cache_key)
                    if cached_data:
                        logger.info(f"🎯 Cache hit for topic {topic_id}")
                        cached_recommendations = json.loads(cached_data)
                        execution_time_ms = (time.time() - start_time) * 1000
                        return RecommendationResponse(
                            topic_id=topic_id,
                            recommendations=cached_recommendations,
                            execution_time_ms=execution_time_ms
                        )
                except Exception as e:
                    logger.warning(f"⚠️ Redis cache read failed: {e}")

            recommendations = vector_engine.search_similar(cursor, topic_id, k=limit, offset=offset)
            
            # Save to cache
            if redis_client and settings.ENABLE_CACHE and recommendations:
                try:
                    await redis_client.setex(
                        cache_key,
                        settings.CACHE_TTL,
                        json.dumps(recommendations)
                    )
                except Exception as e:
                    logger.warning(f"⚠️ Redis cache write failed: {e}")
        except ValueError as e:
            # Topic not found in topic_vectors
            return JSONResponse(
                status_code=404,
                content={"detail": f"Topic {topic_id} not found or not vectorized"},
                headers={"Cache-Control": "no-store"}
            )
        
        # Calculate execution time
        execution_time_ms = (time.time() - start_time) * 1000
        
        logger.info(
            f"Recommendations for topic {topic_id}: "
            f"{len(recommendations)} results in {execution_time_ms:.2f}ms"
        )
        
        # Cache for 1 hour (3600 seconds)
        response.headers["Cache-Control"] = "public, max-age=3600"
        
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
    cursor = Depends(get_db_cursor)
):
    """
    Manually trigger vectorization for a topic.
    """
    if vector_engine is None:
        raise HTTPException(status_code=503, detail="Vector engine not initialized")
        
    # Never cache internal trigger endpoints
    response.headers["Cache-Control"] = "no-store"
        
    try:
        # Check if topic exists and needs vectorization
        cursor.execute("SELECT id, title, content FROM topics WHERE id = %s", (topic_id,))
        topic = cursor.fetchone()
        
        if not topic:
            raise HTTPException(status_code=404, detail="Topic not found")
            
        # Get content
        title = topic['title']
        content = topic['content']
        
        # If force=True, reset the hash so upsert_topic_vector won't skip
        if force:
            cursor.execute(
                "UPDATE topic_vectors SET text_hash = 'force_regenerate' WHERE topic_id = %s",
                (topic_id,)
            )
            cursor.connection.commit()
        
        # Determine if we should update
        # upsert_topic_vector handles hash checking internally, so just call it
        # Run in threadpool to avoid blocking the event loop
        from fastapi.concurrency import run_in_threadpool
        updated = await run_in_threadpool(
            vector_engine.upsert_topic_vector, 
            cursor, 
            topic_id, 
            title, 
            content
        )
        
        if updated:
            conn = cursor.connection
            conn.commit()
            logger.info(f"⚡ [Trigger] Vectorized topic {topic_id}")
            
            # Clear Redis cache for this topic (all limit/offset variants)
            if redis_client and settings.ENABLE_CACHE:
                try:
                    keys = await redis_client.keys(f"rec:{topic_id}:*")
                    if keys:
                        await redis_client.delete(*keys)
                        logger.info(f"🧹 [Cache] Cleared {len(keys)} Redis cache entries for topic {topic_id}")
                except Exception as e:
                    logger.warning(f"⚠️ [Cache] Failed to clear Redis cache for topic {topic_id}: {e}")
            
            # Use BackgroundTasks for non-blocking purge
            background_tasks.add_task(purge_cloudflare_cache, topic_id)
            
            return {"status": "updated", "topic_id": topic_id}
        else:
            return {"status": "skipped", "message": "No changes detected"}
            
    except HTTPException:
        # Re-raise HTTP exceptions directly
        raise
    except Exception as e:
        logger.error(f"Manual vectorization failed: {e.__class__.__name__}: {e}")
        raise HTTPException(status_code=500, detail=str(e))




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
