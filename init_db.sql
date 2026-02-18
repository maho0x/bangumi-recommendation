-- Bangumi Vector Recommendation System - Database Initialization
-- This script sets up the pgvector extension and creates the topic_vectors table

-- ============================================
-- 1. Install pgvector extension
-- ============================================
-- Note: pgvector must be installed on the PostgreSQL server first
-- Ubuntu/Debian: sudo apt install postgresql-15-pgvector
-- Or compile from source: https://github.com/pgvector/pgvector

CREATE EXTENSION IF NOT EXISTS vector;

-- Verify extension is installed
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_extension WHERE extname = 'vector'
    ) THEN
        RAISE EXCEPTION 'pgvector extension is not installed. Please install it first.';
    END IF;
END $$;

-- ============================================
-- 2. Create topic_vectors table
-- ============================================
CREATE TABLE IF NOT EXISTS topic_vectors (
    topic_id INTEGER PRIMARY KEY,
    embedding vector(1024) NOT NULL,  -- Qwen3-Embedding-0.6B outputs 1024-dimensional vectors
    text_hash TEXT NOT NULL,          -- MD5 hash of title + content for change detection
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    
    -- Foreign key constraint with cascade delete
    CONSTRAINT fk_topic
        FOREIGN KEY (topic_id) 
        REFERENCES topics(id)
        ON DELETE CASCADE
);

-- Add comments for documentation
COMMENT ON TABLE topic_vectors IS 'Stores vector embeddings for topic recommendations';
COMMENT ON COLUMN topic_vectors.topic_id IS 'Foreign key to topics table';
COMMENT ON COLUMN topic_vectors.embedding IS '1024-dimensional vector from Qwen3-Embedding-0.6B';
COMMENT ON COLUMN topic_vectors.text_hash IS 'MD5 hash of title + content to detect changes';

-- ============================================
-- 3. Create HNSW index for fast similarity search
-- ============================================
-- HNSW (Hierarchical Navigable Small World) is recommended for:
-- - High-dimensional vectors (384 dimensions)
-- - Fast approximate nearest neighbor search
-- - Good recall with reasonable build time

CREATE INDEX IF NOT EXISTS topic_vectors_embedding_idx 
ON topic_vectors 
USING hnsw (embedding vector_cosine_ops)
WITH (m = 24, ef_construction = 200);

-- Composite index for JOIN optimization on display filter
CREATE INDEX IF NOT EXISTS idx_topics_display_id ON topics(display, id);

-- Index parameters (optimized for 100k+ vectors):
-- m = 24: Number of connections per layer (higher for larger datasets)
-- ef_construction = 200: Size of dynamic candidate list (higher = better recall, slower build)

COMMENT ON INDEX topic_vectors_embedding_idx IS 'HNSW index for cosine similarity search';

-- ============================================
-- 4. Create trigger for automatic timestamp update
-- ============================================
CREATE OR REPLACE FUNCTION update_topic_vectors_timestamp()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS topic_vectors_update_timestamp ON topic_vectors;

CREATE TRIGGER topic_vectors_update_timestamp
BEFORE UPDATE ON topic_vectors
FOR EACH ROW
EXECUTE FUNCTION update_topic_vectors_timestamp();

COMMENT ON FUNCTION update_topic_vectors_timestamp() IS 'Automatically updates updated_at timestamp';

-- ============================================
-- 5. Create helper views (optional but useful)
-- ============================================

-- View to see topics without vectors
CREATE OR REPLACE VIEW topics_without_vectors AS
SELECT 
    t.id,
    t.title,
    t.group_slug,
    t.created_at,
    t.reply_count
FROM topics t
LEFT JOIN topic_vectors tv ON t.id = tv.topic_id
WHERE tv.topic_id IS NULL
    AND t.state = 0 
    AND t.display = 1
ORDER BY t.created_at DESC;

COMMENT ON VIEW topics_without_vectors IS 'Topics that need vectorization';

-- View to see vectorization statistics
CREATE OR REPLACE VIEW vectorization_stats AS
SELECT 
    COUNT(DISTINCT t.id) as total_topics,
    COUNT(DISTINCT tv.topic_id) as vectorized_topics,
    COUNT(DISTINCT t.id) - COUNT(DISTINCT tv.topic_id) as pending_topics,
    ROUND(100.0 * COUNT(DISTINCT tv.topic_id) / NULLIF(COUNT(DISTINCT t.id), 0), 2) as completion_percentage
FROM topics t
LEFT JOIN topic_vectors tv ON t.id = tv.topic_id
WHERE t.state = 0 AND t.display = 1;

COMMENT ON VIEW vectorization_stats IS 'Statistics on vectorization progress';

-- ============================================
-- 6. Grant permissions (adjust as needed)
-- ============================================
-- Uncomment and modify if you need specific user permissions
-- GRANT SELECT, INSERT, UPDATE, DELETE ON topic_vectors TO your_app_user;
-- GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO your_app_user;

-- ============================================
-- 7. Verification queries
-- ============================================
-- Run these to verify the setup

-- Check if pgvector is installed
SELECT * FROM pg_extension WHERE extname = 'vector';

-- Check table structure
\d topic_vectors

-- Check index
SELECT 
    indexname, 
    indexdef 
FROM pg_indexes 
WHERE tablename = 'topic_vectors';

-- Check vectorization progress
SELECT * FROM vectorization_stats;

-- Check topics without vectors (first 10)
SELECT * FROM topics_without_vectors LIMIT 10;

PRINT 'Database initialization completed successfully!';
PRINT 'Next steps:';
PRINT '1. Run the vector initialization script to populate topic_vectors';
PRINT '2. Start the recommendation API server';
PRINT '3. Set up the incremental update cron job';
