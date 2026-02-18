#!/usr/bin/env python3
"""
Incremental Vector Update Script
Vectorizes new topics that don't have embeddings yet
"""
import argparse
import logging
import sys
import time
from contextlib import contextmanager

import psycopg2
from psycopg2.extras import RealDictCursor

from config import settings
from vector_engine import VectorEngine

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


@contextmanager
def get_db_connection():
    """Context manager for database connection"""
    conn = None
    try:
        conn = psycopg2.connect(
            dbname=settings.DB_NAME,
            user=settings.DB_USER,
            password=settings.DB_PASSWORD,
            host=settings.DB_HOST,
            port=settings.DB_PORT
        )
        yield conn
        conn.commit()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Database error: {e}")
        raise
    finally:
        if conn:
            conn.close()


def update_vectors(limit: int = None, batch_size: int = None) -> int:
    """
    Update vectors for topics that don't have them yet.
    """
    logger.info("🚀 Starting high-performance vector update...")
    
    # Initialize vector engine
    engine = VectorEngine(settings)
    engine.load_model()
    logger.info("✓ Model loaded")
    
    target_batch_size = batch_size or settings.BATCH_SIZE
    logger.info(f"Using batch size: {target_batch_size}")
    
    total_success_count = 0
    chunk_limit = 2000  # Fetch 2000 topics at a time to save RAM
    
    while True:
        with get_db_connection() as conn:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            
            # Fetch a chunk of topics that need vectorization
            # We fetch in chunks to avoid memory issues with 100k+ rows
            query = """
                SELECT t.id, t.title, t.content
                FROM topics t
                LEFT JOIN topic_vectors tv ON t.id = tv.topic_id
                WHERE tv.topic_id IS NULL
                    AND t.display = 1
                ORDER BY t.created_at DESC
                LIMIT %s
            """
            
            # If a global limit was set, don't exceed it
            current_limit = chunk_limit
            if limit:
                remaining_total = limit - total_success_count
                if remaining_total <= 0:
                    break
                current_limit = min(chunk_limit, remaining_total)
            
            cursor.execute(query, (current_limit,))
            topics = cursor.fetchall()
            
            if not topics:
                break
                
            logger.info(f"📦 Processing chunk of {len(topics)} topics...")
            
            # Process the chunk in smaller batches for the GPU
            for i in range(0, len(topics), target_batch_size):
                batch = topics[i:i + target_batch_size]
                try:
                    count = engine.upsert_topic_vectors_batch(cursor, batch)
                    total_success_count += count
                    
                    # Commit every batch for safety and progress visibility
                    conn.commit()
                    
                except Exception as e:
                    logger.error(f"Batch processing failed: {e}")
                    conn.rollback()
                    continue
            
            logger.info(f"📈 Total Progress: {total_success_count} topics vectorized")
            
            # If we fetched fewer than chunk_limit, we're done
            if len(topics) < chunk_limit:
                break
                
            # If we reached the user-provided limit, we're done
            if limit and total_success_count >= limit:
                break

    logger.info(f"✅ Update complete: {total_success_count} new vectors created")
    return total_success_count


def check_status():
    """Check vectorization status"""
    logger.info("📊 Checking vectorization status...")
    
    with get_db_connection() as conn:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Get statistics
        cursor.execute("""
            SELECT 
                COUNT(DISTINCT t.id) as total_topics,
                COUNT(DISTINCT tv.topic_id) as vectorized_topics,
                COUNT(DISTINCT t.id) - COUNT(DISTINCT tv.topic_id) as pending_topics
            FROM topics t
            LEFT JOIN topic_vectors tv ON t.id = tv.topic_id
            WHERE t.state = 0 AND t.display = 1
        """)
        
        stats = cursor.fetchone()
        
        if stats:
            total = stats['total_topics']
            vectorized = stats['vectorized_topics']
            pending = stats['pending_topics']
            percentage = (vectorized / total * 100) if total > 0 else 0
            
            logger.info(f"Total topics: {total}")
            logger.info(f"Vectorized: {vectorized} ({percentage:.1f}%)")
            logger.info(f"Pending: {pending}")
        else:
            logger.warning("No statistics available")


def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(
        description="Update topic vectors incrementally"
    )
    parser.add_argument(
        '--limit',
        type=int,
        default=None,
        help='Maximum number of topics to process (default: all)'
    )
    parser.add_argument(
        '--batch-size',
        type=int,
        default=None,
        help=f'Batch size for encoding (default: {settings.BATCH_SIZE})'
    )
    parser.add_argument(
        '--status',
        action='store_true',
        help='Check vectorization status and exit'
    )
    
    args = parser.parse_args()
    
    try:
        if args.status:
            check_status()
        else:
            count = update_vectors(limit=args.limit, batch_size=args.batch_size)
            sys.exit(0 if count >= 0 else 1)
            
    except KeyboardInterrupt:
        logger.info("\n⚠️  Interrupted by user")
        sys.exit(130)
    except Exception as e:
        logger.error(f"❌ Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
