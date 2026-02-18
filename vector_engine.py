"""
Vector Engine - Core logic for text encoding and similarity search
"""
import hashlib
import logging
import os
import re
import threading
import unicodedata
import numpy as np
from typing import List, Dict, Optional, Tuple
import requests
import json
import time

# Heavy imports moved inside load_model for true lazy loading

from psycopg2.extensions import cursor as Cursor
from psycopg2.extras import execute_values, RealDictCursor

from config import RecommendationSettings

logger = logging.getLogger(__name__)


class VectorEngine:
    """
    Manages vector encoding and database operations for topic recommendations.
    
    This class handles:
    - Loading and caching the embedding model
    - Encoding text to vectors
    - Inserting/updating vectors in the database
    - Searching for similar topics
    """
    
    def __init__(self, settings: RecommendationSettings):
        """
        Initialize the vector engine.
        
        Args:
            settings: Configuration settings
        """
        self.settings = settings
        self.model: Optional[SentenceTransformer] = None
        self.vector_dim = 1024  # BGE-M3 output dimension
        self._model_lock = threading.Lock()
        self._remote_healthy = True  # Track remote service health

    @staticmethod
    def sanitize_text(text: str) -> str:
        """
        Sanitize text by removing problematic Unicode characters that can
        cause encoding timeouts or failures (e.g. Unicode tag characters,
        private use area, zero-width chars).
        """
        if not text:
            return text
        cleaned = []
        for ch in text:
            cp = ord(ch)
            # Skip: Unicode Tags (U+E0000-E01FF), Private Use Areas,
            # Variation Selectors Supplement, zero-width chars
            if 0xE0000 <= cp <= 0xE01FF:  # Unicode Tags
                continue
            if 0xE000 <= cp <= 0xF8FF:  # Private Use Area
                continue
            if 0xF0000 <= cp <= 0xFFFFF:  # Supplementary Private Use Area-A
                continue
            if 0x100000 <= cp <= 0x10FFFF:  # Supplementary Private Use Area-B
                continue
            if cp in (0xFEFF, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F,
                      0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
                      0x2060, 0x2061, 0x2062, 0x2063, 0x2064, 0x2066,
                      0x2067, 0x2068, 0x2069, 0x206A, 0x206B, 0x206C,
                      0x206D, 0x206E, 0x206F):
                continue
            cleaned.append(ch)
        return ''.join(cleaned)

    @staticmethod
    def is_zero_vector(vector: np.ndarray) -> bool:
        """Check if a vector is all zeros."""
        return np.all(vector == 0)

    def check_remote_health(self) -> bool:
        """
        Check if the remote vector service is reachable.
        Returns True if healthy, False otherwise.
        Updates internal _remote_healthy flag.
        """
        if not self.settings.REMOTE_VECTOR_URL:
            self._remote_healthy = False
            return False
        try:
            resp = requests.get(
                f"{self.settings.REMOTE_VECTOR_URL}/health",
                timeout=5.0
            )
            healthy = (resp.status_code == 200 and
                       resp.json().get('model_loaded', False))
            if healthy != self._remote_healthy:
                if healthy:
                    logger.info("✅ Remote vector service is back online")
                else:
                    logger.warning("⚠️ Remote vector service is unhealthy")
            self._remote_healthy = healthy
            return healthy
        except Exception as e:
            if self._remote_healthy:
                logger.error(f"❌ Remote vector service unreachable: {e}")
            self._remote_healthy = False
            return False
        
    def load_model(self) -> None:
        """
        Load the sentence-transformers model.
        
        Raises:
            RuntimeError: If model loading fails
        """
        with self._model_lock:
            if self.settings.DISABLE_LOCAL_MODEL:
                logger.warning("Local model loading is DISABLED by configuration.")
                return

            if self.model is not None:
                return

            try:
                # Heavy imports happen only when needed
                logger.info("Importing heavy ML libraries (torch, sentence_transformers)...")
                import torch
                from sentence_transformers import SentenceTransformer
                
                # Set thread limit for CPU inference to avoid saturating all cores
                torch.set_num_threads(2)
                
                logger.info(f"Loading embedding model: {self.settings.MODEL_NAME}")
                self.model = SentenceTransformer(
                    self.settings.MODEL_NAME,
                    cache_folder=self.settings.MODEL_CACHE_DIR,
                    device="cpu"
                )
                logger.info("Model loaded successfully")
            except Exception as e:
                logger.error(f"Failed to load embedding model: {e}")
                logger.warning("The service will start but text encoding features will be unavailable. Vector generation will fail.")
                self.model = None
                # Raise to let the trigger know it failed
                self.model = None
                # Raise to let the trigger know it failed
                raise RuntimeError("Model could not be loaded.") from e

    def _try_remote_encode(self, texts: List[str]) -> Optional[np.ndarray]:
        """
        Attempt to encode texts using the remote server.
        
        Args:
            texts: List of texts to encode
            
        Returns:
            Numpy array of vectors if successful, None if failed
        """
        if not self.settings.REMOTE_VECTOR_URL:
            return None
            
        try:
            url = f"{self.settings.REMOTE_VECTOR_URL}/encode"
            response = requests.post(
                url,
                json={"texts": texts},
                timeout=self.settings.REMOTE_TIMEOUT
            )
            
            if response.status_code == 200:
                data = response.json()
                vectors = np.array(data['vectors'], dtype=np.float32)
                logger.info(f"✨ Successfully encoded {len(texts)} texts using REMOTE server")
                return vectors
            else:
                logger.warning(f"Remote vector service returned status {response.status_code}: {response.text}")
                return None
                
        except Exception as e:
            logger.warning(f"Remote vector offloading failed: {e}")
            return None

    
    def encode_text(self, text: str) -> np.ndarray:
        """
        Encode a single text string to a vector.
        
        Args:
            text: Input text to encode
            
        Returns:
            384-dimensional numpy array
            
        Raises:
            RuntimeError: If model is not loaded
        """
        if self.model is None and not self.settings.REMOTE_VECTOR_URL and not self.settings.DISABLE_LOCAL_MODEL:
            self.load_model()
            
        if self.model is None and not self.settings.REMOTE_VECTOR_URL:
            if self.settings.DISABLE_LOCAL_MODEL:
                pass
            else:
                 raise RuntimeError("Model could not be loaded and remote URL is not set.")
        
        
        try:
            # Sanitize text to remove problematic Unicode chars
            text = self.sanitize_text(text)

            # Truncate text if too long
            if len(text) > self.settings.MAX_TEXT_LENGTH:
                text = text[:self.settings.MAX_TEXT_LENGTH]
                logger.debug(f"Text truncated to {self.settings.MAX_TEXT_LENGTH} characters")
            
            # Handle empty text
            if not text.strip():
                raise ValueError("Empty text after sanitization, cannot encode")
            
            # Encode
            # Try remote first
            remote_vectors = self._try_remote_encode([text])
            if remote_vectors is not None and len(remote_vectors) > 0:
                vector = remote_vectors[0]
            else:
                # Fallback to local
                if self.settings.DISABLE_LOCAL_MODEL:
                    raise RuntimeError("Remote vector service failed and local model is disabled")

                if self.model is None:
                    self.load_model()
                vector = self.model.encode(text, convert_to_numpy=True, show_progress_bar=False)

            
            # Validate output
            if vector.shape != (self.vector_dim,):
                raise ValueError(f"Unexpected vector shape: {vector.shape}")
            
            if not np.all(np.isfinite(vector)):
                raise ValueError("Vector contains non-finite values")

            if self.is_zero_vector(vector):
                raise ValueError("Encoding produced a zero vector")
            
            return vector.astype(np.float32)
            
        except Exception as e:
            logger.error(f"Text encoding failed: {e}")
            raise
    
    def encode_batch(self, texts: List[str]) -> np.ndarray:
        """
        Encode multiple texts in batch for better performance.
        
        Args:
            texts: List of texts to encode
            
        Returns:
            Array of shape (len(texts), 384)
        """
        if self.model is None and not self.settings.REMOTE_VECTOR_URL and not self.settings.DISABLE_LOCAL_MODEL:
            self.load_model()
            
        if self.model is None and not self.settings.REMOTE_VECTOR_URL:
            if self.settings.DISABLE_LOCAL_MODEL:
                pass
            else:
                 raise RuntimeError("Model could not be loaded and remote URL is not set.")
        
        
        try:
            # Sanitize and truncate texts
            truncated_texts = [
                self.sanitize_text(text)[:self.settings.MAX_TEXT_LENGTH]
                for text in texts
            ]
            
            # Encode batch
            # Try remote first
            remote_vectors = self._try_remote_encode(truncated_texts)
            if remote_vectors is not None:
                vectors = remote_vectors
            else:
                # Fallback to local
                if self.settings.DISABLE_LOCAL_MODEL:
                    raise RuntimeError("Remote vector service failed and local model is disabled")

                if self.model is None:
                    self.load_model()

                vectors = self.model.encode(
                    truncated_texts,
                    convert_to_numpy=True,
                    show_progress_bar=len(texts) > 100,
                    batch_size=self.settings.BATCH_SIZE
                )

            
            return vectors.astype(np.float32)
            
        except Exception as e:
            logger.error(f"Batch encoding failed: {e}")
            raise
    
    @staticmethod
    def compute_text_hash(text: str) -> str:
        """
        Compute MD5 hash of text for change detection.
        
        Args:
            text: Input text
            
        Returns:
            MD5 hash as hex string
        """
        return hashlib.md5(text.encode('utf-8')).hexdigest()
    
    def upsert_topic_vector(
        self,
        cursor: Cursor,
        topic_id: int,
        title: str,
        content: Optional[str]
    ) -> bool:
        """
        Insert or update a topic's vector in the database.
        
        Args:
            cursor: Database cursor
            topic_id: Topic ID
            title: Topic title
            content: Topic content (can be None)
            
        Returns:
            True if vector was inserted/updated, False if skipped (no change)
        """
        try:
            # Combine title and content
            combined_text = title
            if content:
                combined_text += " " + content
            
            # Compute hash
            text_hash = self.compute_text_hash(combined_text)
            
            # Check if vector already exists with same hash
            cursor.execute(
                "SELECT text_hash FROM topic_vectors WHERE topic_id = %s",
                (topic_id,)
            )
            result = cursor.fetchone()
            
            if result and result['text_hash'] == text_hash:
                logger.debug(f"Topic {topic_id} vector unchanged, skipping")
                return False
            
            # Encode text
            vector = self.encode_text(combined_text)
            
            # Reject zero vectors - never store them
            if self.is_zero_vector(vector):
                logger.error(f"Topic {topic_id}: encoding produced zero vector, refusing to store")
                return False
            
            # Convert numpy array to list for PostgreSQL
            vector_list = vector.tolist()
            
            # Upsert vector
            cursor.execute("""
                INSERT INTO topic_vectors (topic_id, embedding, text_hash)
                VALUES (%s, %s, %s)
                ON CONFLICT (topic_id) 
                DO UPDATE SET 
                    embedding = EXCLUDED.embedding,
                    text_hash = EXCLUDED.text_hash,
                    updated_at = NOW()
                WHERE topic_vectors.text_hash != EXCLUDED.text_hash
            """, (topic_id, vector_list, text_hash))
            
            logger.debug(f"Topic {topic_id} vector upserted")
            return True
            
        except Exception as e:
            logger.error(f"Failed to upsert vector for topic {topic_id}: {e}")
            raise

    def upsert_topic_vectors_batch(
        self,
        cursor: Cursor,
        topics: List[Dict]
    ) -> int:
        """
        Insert or update a batch of topic vectors in the database.
        
        Args:
            cursor: Database cursor
            topics: List of dicts with keys: id, title, content
            
        Returns:
            Number of vectors actually updated/inserted
        """
        if not topics:
            return 0
            
        try:
            # Prepare data for all topics
            topic_data = []
            
            for topic in topics:
                title = topic.get('title') or ""
                content = topic.get('content') or ""
                
                # Use common normalization/filtering if needed
                combined_text = (title + " " + content).strip()
                if not combined_text:
                    continue
                    
                text_hash = self.compute_text_hash(combined_text)
                
                topic_data.append({
                    'id': topic['id'],
                    'text': combined_text,
                    'hash': text_hash
                })

            if not topic_data:
                return 0

            # Bulk check existing hashes to skip unchanged ones
            topic_ids = [t['id'] for t in topic_data]
            cursor.execute(
                "SELECT topic_id, text_hash FROM topic_vectors WHERE topic_id = ANY(%s)",
                (topic_ids,)
            )
            existing = {row['topic_id']: row['text_hash'] for row in cursor.fetchall()}
            
            # Filter topics that need encoding
            to_encode_indices = []
            for i, t in enumerate(topic_data):
                if t['id'] not in existing or existing[t['id']] != t['hash']:
                    to_encode_indices.append(i)
            
            if not to_encode_indices:
                return 0
                
            # Perform batch encoding
            texts = [topic_data[i]['text'] for i in to_encode_indices]
            vectors = self.encode_batch(texts)
            
            # Prepare data for bulk upsert, filtering out zero vectors
            upsert_data = []
            skipped_zero = 0
            for i, idx in enumerate(to_encode_indices):
                t = topic_data[idx]
                if self.is_zero_vector(vectors[i]):
                    skipped_zero += 1
                    logger.warning(f"Topic {t['id']}: batch encoding produced zero vector, skipping")
                    continue
                upsert_data.append((
                    t['id'], 
                    vectors[i].tolist(), 
                    t['hash']
                ))
            
            if skipped_zero > 0:
                logger.warning(f"Batch: skipped {skipped_zero}/{len(to_encode_indices)} zero vectors")
            
            # Bulk upsert using execute_values
            execute_values(cursor, """
                INSERT INTO topic_vectors (topic_id, embedding, text_hash)
                VALUES %s
                ON CONFLICT (topic_id) 
                DO UPDATE SET 
                    embedding = EXCLUDED.embedding,
                    text_hash = EXCLUDED.text_hash,
                    updated_at = NOW()
                WHERE topic_vectors.text_hash != EXCLUDED.text_hash
            """, upsert_data)
            
            return len(upsert_data)
            
        except Exception as e:
            logger.error(f"Batch upsert failed: {e}")
            raise

    
    def search_similar(
        self,
        cursor: Cursor,
        topic_id: int,
        k: Optional[int] = None,
        offset: int = 0
    ) -> List[Dict]:
        """
        Search for similar topics using cosine similarity.
        
        Args:
            cursor: Database cursor
            topic_id: Query topic ID
            k: Number of results to return (default: settings.TOP_K)
            offset: Number of results to skip
            
        Returns:
            List of dicts with keys: id, title, similarity, url, group_slug, created_at
            
        Raises:
            ValueError: If topic_id not found in topic_vectors
        """
        if k is None:
            k = self.settings.TOP_K
        
        try:
            # Step 1: Fetch the query vector first
            cursor.execute(
                "SELECT embedding FROM topic_vectors WHERE topic_id = %s",
                (topic_id,)
            )
            query_result = cursor.fetchone()
            
            if not query_result:
                raise ValueError(f"Topic {topic_id} not found in topic_vectors")
                
            query_vector = query_result['embedding'] # This is a list or string suitable for vector usage

            # Detect zero vector queries - these produce meaningless similarity=1.0 results
            if isinstance(query_vector, (list, tuple)):
                if all(v == 0 for v in query_vector):
                    logger.warning(f"Topic {topic_id} has a zero vector, returning empty results")
                    return []
            elif isinstance(query_vector, str):
                if query_vector.replace('[', '').replace(']', '').replace(',', '').replace('0', '').strip() == '':
                    logger.warning(f"Topic {topic_id} has a zero vector, returning empty results")
                    return []

            # Step 2: Perform KNN search using the fetched vector
            # Set HNSW search parameter for better recall
            cursor.execute(f"SET hnsw.ef_search = {self.settings.HNSW_EF_SEARCH}")
            
            # Using <=> operator for cosine distance
            cursor.execute("""
                SELECT 
                    t.id,
                    t.title,
                    CONCAT('https://bgm.tv/group/topic/', t.id) as url,
                    t.group_slug,
                    t.created_at,
                    t.reply_count,
                    g.title as group_name,
                    u.uid as user_uid,
                    u.nickname as user_nickname,
                    u.avatar_url as user_avatar,
                    GREATEST(0, LEAST(1, COALESCE(1 - (tv.embedding <=> %s::vector), 0))) as similarity
                FROM topic_vectors tv
                JOIN topics t ON tv.topic_id = t.id
                LEFT JOIN groups g ON t.group_slug = g.slug
                LEFT JOIN users u ON t.creator_uid = u.uid
                WHERE tv.topic_id != %s
                    AND t.display = 1
                ORDER BY tv.embedding <=> %s::vector
                LIMIT %s OFFSET %s
            """, (query_vector, topic_id, query_vector, k, offset))
            
            results = cursor.fetchall()
            
            # Format results
            recommendations = []
            for row in results:
                # Filter by minimum similarity if configured
                if row['similarity'] < self.settings.MIN_SIMILARITY:
                    continue
                
                recommendations.append({
                    'id': row['id'],
                    'title': row['title'],
                    'similarity': float(row['similarity']),
                    'url': f"/group/topic/{row['id']}",
                    'group_slug': row['group_slug'],
                    'created_at': row['created_at'],
                    'reply_count': row['reply_count'] or 0,
                    'group_name': row['group_name'] or row['group_slug'],
                    'user_uid': row['user_uid'] or 0,
                    'user_nickname': row['user_nickname'] or 'Unknown',
                    'user_avatar': row['user_avatar'] or ''
                })
            
            return recommendations
            
        except Exception as e:
            logger.error(f"Similarity search failed for topic {topic_id}: {e}")
            raise
    
    def get_vector_count(self, cursor: Cursor) -> int:
        """
        Get the number of vectorized topics.
        
        Args:
            cursor: Database cursor
            
        Returns:
            Count of vectors in topic_vectors table
        """
        try:
            cursor.execute("SELECT COUNT(*) FROM topic_vectors")
            result = cursor.fetchone()
            return result['count'] if result else 0
        except Exception as e:
            logger.error(f"Failed to get vector count: {e}")
            return 0
    
    def initialize_vectors(self, cursor: Cursor, limit: Optional[int] = None) -> int:
        """
        Initialize vectors for all topics that don't have them yet.
        """
        try:
            # Use batch_size from settings or default to 100
            internal_batch_size = getattr(self.settings, 'BATCH_SIZE', 100)
            
            # Get topics without vectors
            query = """
                SELECT t.id, t.title, t.content
                FROM topics t
                LEFT JOIN topic_vectors tv ON t.id = tv.topic_id
                WHERE tv.topic_id IS NULL
                    AND t.display = 1
                ORDER BY t.id
            """
            
            if limit:
                query += f" LIMIT {limit}"
            
            cursor.execute(query)
            topics = cursor.fetchall()
            
            if not topics:
                logger.debug("No topics to vectorize")
                return 0
            
            logger.info(f"Vectorizing {len(topics)} topics in batches of {internal_batch_size}...")
            
            total_success = 0
            for i in range(0, len(topics), internal_batch_size):
                batch = topics[i:i + internal_batch_size]
                success = self.upsert_topic_vectors_batch(cursor, batch)
                total_success += success
                
                if (i + len(batch)) % (internal_batch_size * 10) == 0 or (i + len(batch)) == len(topics):
                    logger.info(f"Progress: {i + len(batch)}/{len(topics)} topics processed")
            
            logger.info(f"Vectorization complete: {total_success} new vectors created")
            return total_success
            
        except Exception as e:
            logger.error(f"Initialization failed: {e}")
            raise
