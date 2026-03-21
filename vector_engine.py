"""
Vector Engine - Core logic for text encoding and similarity search
"""
import hashlib
import html
import logging
import re
import threading
import numpy as np
from typing import List, Dict, Optional
import requests
import time

from psycopg2.extensions import cursor as Cursor
from psycopg2.extras import execute_values, RealDictCursor

from config import RecommendationSettings

logger = logging.getLogger(__name__)

# BBCode / HTML cleaning regexes (module-level compile for reuse)
_IMG_RE   = re.compile(r'\[img[^\]]*\].*?\[/img\]', re.IGNORECASE | re.DOTALL)
_URL_RE   = re.compile(r'\[url[^\]]*\](.*?)\[/url\]', re.IGNORECASE | re.DOTALL)
_TAG_RE   = re.compile(r'\[[^\]]+\]')
_SPACE_RE = re.compile(r'\s+')

# Characters removed by sanitize_text, compiled once for performance:
#   Private Use Area (BMP), Tags block, Supplementary Private Use Areas A+B,
#   BOM, zero-width chars, directional formatting, invisible operators.
_SANITIZE_RE = re.compile(
    '[\uE000-\uF8FF'
    '\U000E0000-\U000E01FF'
    '\U000F0000-\U0010FFFF'
    '\uFEFF'
    '\u200B-\u200F'
    '\u202A-\u202E'
    '\u2060-\u206F'
    ']'
)

# Thread-local storage for reusable HTTP sessions (requests.Session is not
# officially thread-safe, so each thread gets its own instance).
_tls = threading.local()


class VectorEngine:
    """
    Manages vector encoding and database operations for topic recommendations.

    Encoding: EMBEDDING_API_URL (primary) → EMBEDDING_API_URL_FALLBACK.
    """

    def __init__(self, settings: RecommendationSettings):
        self.settings = settings
        self.vector_dim = settings.VECTOR_DIM

    # ── Text cleaning ─────────────────────────────────────────────────────────

    @staticmethod
    def clean_bbcode(text: str) -> str:
        """Strip BBCode/HTML, decode entities, collapse whitespace."""
        if not text:
            return ""
        text = html.unescape(text)
        text = _IMG_RE.sub('', text)
        text = _URL_RE.sub(r'\1', text)
        text = _TAG_RE.sub(' ', text)
        text = _SPACE_RE.sub(' ', text)
        return text.strip()

    @staticmethod
    def sanitize_text(text: str) -> str:
        """
        Remove Unicode characters that can cause encoding issues:
        Tags (U+E0000-E01FF), Private Use Areas, zero-width chars.
        """
        if not text:
            return text
        return _SANITIZE_RE.sub('', text)

    @staticmethod
    def build_embed_text(
        title: str,
        content: Optional[str],
        group_name: Optional[str] = None,
        instruction: str = "",
    ) -> tuple[str, str]:
        """
        Build structured text for embedding.

        Returns:
            raw_text   – cleaned content WITHOUT instruction prefix; used for
                         change-detection hashing so instruction tweaks don't
                         force a full rebuild.
            embed_text – final text passed to the encoder (instruction + raw_text).
        """
        t = VectorEngine.clean_bbcode(title or "")
        c = VectorEngine.clean_bbcode(content or "")

        parts = [f"标题：{t}"]
        if c:
            parts.append(f"内容：{c}")
        raw_text = "\n".join(parts)

        if instruction:
            embed_text = f"Instruct: {instruction}\nQuery: {raw_text}"
        else:
            embed_text = raw_text

        return raw_text, embed_text

    @staticmethod
    def is_zero_vector(vector: np.ndarray) -> bool:
        return np.all(vector == 0)

    # ── HTTP session ──────────────────────────────────────────────────────────

    @staticmethod
    def _get_http_session() -> requests.Session:
        """Return a thread-local requests.Session, creating it on first access."""
        if not hasattr(_tls, 'session') or _tls.session is None:
            _tls.session = requests.Session()
            _tls.session.trust_env = False
        return _tls.session

    @staticmethod
    def _reset_http_session() -> None:
        """Discard the current thread-local session so next call gets a fresh one."""
        _tls.session = None

    # ── Encoding internals ────────────────────────────────────────────────────

    def _call_embedding_api(
        self,
        texts: List[str],
        url: Optional[str] = None,
        key: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[np.ndarray]:
        """
        Call an OpenAI-compatible embedding API (SiliconFlow, OpenRouter, etc.).
        Accepts optional url/key/model overrides for fallback use.
        Retries up to 3 times with exponential backoff on transient errors.
        Returns None on failure so callers can fall back to the next option.
        """
        api_url   = url   or self.settings.EMBEDDING_API_URL
        api_key   = key   or self.settings.EMBEDDING_API_KEY
        api_model = model or self.settings.EMBEDDING_MODEL

        if not api_url or not api_key:
            return None

        max_retries = 3
        for attempt in range(max_retries):
            try:
                session = self._get_http_session()
                resp = session.post(
                    api_url,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model":            api_model,
                        "input":            texts,
                        "encoding_format":  "float",
                    },
                    timeout=self.settings.API_TIMEOUT,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    embeddings = sorted(data["data"], key=lambda x: x["index"])
                    vectors = np.array([e["embedding"] for e in embeddings], dtype=np.float32)
                    logger.info(f"✨ Embedding API encoded {len(texts)} texts")
                    return vectors
                elif resp.status_code in (429, 502, 503, 504):
                    # Rate limit or transient server error — retry
                    wait = 2 ** attempt
                    logger.warning(
                        f"Embedding API transient error {resp.status_code} "
                        f"(attempt {attempt+1}/{max_retries}), retrying in {wait}s"
                    )
                    time.sleep(wait)
                else:
                    logger.warning(f"Embedding API error {resp.status_code}: {resp.text[:200]}")
                    return None
            except Exception as e:
                # Reset session on connection errors so the next attempt starts fresh.
                self._reset_http_session()
                wait = 2 ** attempt
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Embedding API call failed (attempt {attempt+1}/{max_retries}): {e}, "
                        f"retrying in {wait}s"
                    )
                    time.sleep(wait)
                else:
                    logger.warning(f"Embedding API call failed after {max_retries} attempts: {e}")
                    return None

        return None

    def _encode_texts(self, texts: List[str]) -> np.ndarray:
        """Sanitize → truncate → encode via primary API, then fallback API."""
        texts = [
            self.sanitize_text(t)[:self.settings.MAX_TEXT_LENGTH]
            for t in texts
        ]

        vecs = self._call_embedding_api(texts)
        if vecs is not None:
            return vecs

        if self.settings.EMBEDDING_API_URL_FALLBACK:
            logger.warning("Primary Embedding API failed, trying fallback API...")
            vecs = self._call_embedding_api(
                texts,
                url=self.settings.EMBEDDING_API_URL_FALLBACK,
                key=self.settings.EMBEDDING_API_KEY_FALLBACK,
                model=self.settings.EMBEDDING_MODEL_FALLBACK,
            )
            if vecs is not None:
                logger.info("✨ Fallback Embedding API succeeded")
                return vecs

        raise RuntimeError("All embedding API backends failed")

    def encode_text(self, text: str) -> np.ndarray:
        """Encode a single pre-formatted text string."""
        if not text.strip():
            raise ValueError("Empty text, cannot encode")
        try:
            vector = self._encode_texts([text])[0]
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
        """Encode multiple pre-formatted texts in batch."""
        try:
            return self._encode_texts(texts).astype(np.float32)
        except Exception as e:
            logger.error(f"Batch encoding failed: {e}")
            raise

    # ── Hash ──────────────────────────────────────────────────────────────────

    def compute_text_hash(self, raw_text: str) -> str:
        """
        MD5 of MODEL_TAG + raw_text.
        Changing MODEL_TAG auto-invalidates all cached vectors.
        """
        tag = getattr(self.settings, 'MODEL_TAG', '')
        key = f"{tag}:{raw_text}" if tag else raw_text
        return hashlib.md5(key.encode('utf-8')).hexdigest()

    # ── Database upserts ──────────────────────────────────────────────────────

    def upsert_topic_vector(
        self,
        cursor: Cursor,
        topic_id: int,
        title: str,
        content: Optional[str],
        group_name: Optional[str] = None,
    ) -> bool:
        """Insert or update a single topic's vector. Returns True if updated."""
        try:
            raw_text, embed_text = self.build_embed_text(
                title, content, group_name, self.settings.EMBEDDING_INSTRUCTION
            )
            if not raw_text.strip():
                logger.warning(f"Topic {topic_id}: empty text, skipping")
                return False

            text_hash = self.compute_text_hash(raw_text)

            cursor.execute(
                "SELECT text_hash FROM topic_vectors WHERE topic_id = %s",
                (topic_id,),
            )
            result = cursor.fetchone()
            if result and result['text_hash'] == text_hash:
                logger.debug(f"Topic {topic_id} unchanged, skipping")
                return False

            vector = self.encode_text(embed_text)
            if self.is_zero_vector(vector):
                logger.error(f"Topic {topic_id}: zero vector, refusing to store")
                return False

            cursor.execute("""
                INSERT INTO topic_vectors (topic_id, embedding, text_hash)
                VALUES (%s, %s, %s)
                ON CONFLICT (topic_id)
                DO UPDATE SET
                    embedding  = EXCLUDED.embedding,
                    text_hash  = EXCLUDED.text_hash,
                    updated_at = NOW()
                WHERE topic_vectors.text_hash != EXCLUDED.text_hash
            """, (topic_id, vector.tolist(), text_hash))
            logger.debug(f"Topic {topic_id} vector upserted")
            return True
        except Exception as e:
            logger.error(f"Failed to upsert vector for topic {topic_id}: {e}")
            raise

    def upsert_topic_vectors_batch(
        self,
        cursor: Cursor,
        topics: List[Dict],
    ) -> int:
        """
        Insert or update a batch of topic vectors.
        Each topic dict must have: id, title, content.
        Optionally: group_name.
        Returns the number of vectors actually written.
        """
        if not topics:
            return 0
        try:
            topic_data = []
            for topic in topics:
                raw_text, embed_text = self.build_embed_text(
                    topic.get('title') or "",
                    topic.get('content'),
                    topic.get('group_name'),
                    self.settings.EMBEDDING_INSTRUCTION,
                )
                if not raw_text.strip():
                    continue
                topic_data.append({
                    'id':         topic['id'],
                    'raw_text':   raw_text,
                    'embed_text': embed_text,
                    'hash':       self.compute_text_hash(raw_text),
                })

            if not topic_data:
                return 0

            # Bulk skip topics whose content hasn't changed
            topic_ids = [t['id'] for t in topic_data]
            cursor.execute(
                "SELECT topic_id, text_hash FROM topic_vectors WHERE topic_id = ANY(%s)",
                (topic_ids,),
            )
            existing = {row['topic_id']: row['text_hash'] for row in cursor.fetchall()}
            to_encode = [
                t for t in topic_data
                if t['id'] not in existing or existing[t['id']] != t['hash']
            ]
            if not to_encode:
                return 0

            vectors = self.encode_batch([t['embed_text'] for t in to_encode])

            upsert_data = []
            skipped_zero = 0
            for i, t in enumerate(to_encode):
                if self.is_zero_vector(vectors[i]):
                    skipped_zero += 1
                    logger.warning(f"Topic {t['id']}: zero vector, skipping")
                    continue
                upsert_data.append((t['id'], vectors[i].tolist(), t['hash']))

            if skipped_zero:
                logger.warning(f"Batch: skipped {skipped_zero}/{len(to_encode)} zero vectors")

            execute_values(cursor, """
                INSERT INTO topic_vectors (topic_id, embedding, text_hash)
                VALUES %s
                ON CONFLICT (topic_id)
                DO UPDATE SET
                    embedding  = EXCLUDED.embedding,
                    text_hash  = EXCLUDED.text_hash,
                    updated_at = NOW()
                WHERE topic_vectors.text_hash != EXCLUDED.text_hash
            """, upsert_data)

            return len(upsert_data)
        except Exception as e:
            logger.error(f"Batch upsert failed: {e}")
            raise

    # ── Reranker ──────────────────────────────────────────────────────────────

    def _rerank(
        self,
        query_text: str,
        documents: List[str],
        top_n: int,
    ) -> Optional[List[int]]:
        """
        Call a Cohere/SiliconFlow-compatible /rerank endpoint.
        Returns original document indices sorted by relevance (best first),
        or None if the call failed (caller should fall back to vector ranking).
        """
        if not self.settings.RERANKER_API_URL or not self.settings.RERANKER_API_KEY:
            return None
        max_retries = 3
        for attempt in range(max_retries):
            try:
                session = self._get_http_session()
                resp = session.post(
                    self.settings.RERANKER_API_URL,
                    headers={
                        "Authorization": f"Bearer {self.settings.RERANKER_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model":            self.settings.RERANKER_MODEL,
                        "query":            query_text,
                        "documents":        documents,
                        "top_n":            top_n,
                        "return_documents": False,
                    },
                    timeout=self.settings.API_TIMEOUT,
                )
                if resp.status_code == 200:
                    results = resp.json().get("results", [])
                    indices = [r["index"] for r in results]
                    logger.info(f"Reranker returned {len(indices)} results")
                    return indices
                elif resp.status_code in (429, 502, 503, 504):
                    wait = 2 ** attempt
                    logger.warning(
                        f"Reranker transient error {resp.status_code} "
                        f"(attempt {attempt+1}/{max_retries}), retrying in {wait}s"
                    )
                    time.sleep(wait)
                else:
                    logger.warning(f"Reranker API error {resp.status_code}: {resp.text[:200]}")
                    return None
            except Exception as e:
                self._reset_http_session()
                wait = 2 ** attempt
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Reranker call failed (attempt {attempt+1}/{max_retries}): {e}, "
                        f"retrying in {wait}s"
                    )
                    time.sleep(wait)
                else:
                    logger.warning(f"Reranker call failed after {max_retries} attempts: {e}")
                    return None
        return None

    # ── Similarity search ─────────────────────────────────────────────────────

    def search_similar(
        self,
        cursor: Cursor,
        topic_id: int,
        k: Optional[int] = None,
        offset: int = 0,
    ) -> List[Dict]:
        """
        Search for similar topics using cosine similarity.

        When RERANKER_ENABLED is True and offset == 0, fetches
        RERANKER_CANDIDATE_SIZE candidates and reranks them to the top k.
        """
        if k is None:
            k = self.settings.TOP_K

        # Reranking only applies to the first page (offset=0)
        rerank_active = (
            self.settings.RERANKER_ENABLED
            and bool(self.settings.RERANKER_API_URL)
            and offset == 0
        )
        fetch_limit = self.settings.RERANKER_CANDIDATE_SIZE if rerank_active else k

        try:
            # Step 1: fetch query vector + source creator_uid
            cursor.execute(
                """SELECT tv.embedding, t.creator_uid
                   FROM topic_vectors tv
                   JOIN topics t ON tv.topic_id = t.id
                   WHERE tv.topic_id = %s""",
                (topic_id,),
            )
            query_result = cursor.fetchone()
            if not query_result:
                raise ValueError(f"Topic {topic_id} not found in topic_vectors")
            query_vector = query_result['embedding']
            source_creator_uid = query_result['creator_uid']

            if isinstance(query_vector, (list, tuple)) and self.is_zero_vector(np.array(query_vector, dtype=np.float32)):
                logger.warning(f"Topic {topic_id} has zero vector, returning empty results")
                return []

            # Step 2: KNN search — 2-phase retrieval for binary-quantization HNSW index.
            # Phase 1: ANN via bit hamming distance (uses the HNSW index on binary_quantize(embedding)).
            # Phase 2: Exact cosine rerank on the candidate set.
            # The index was built as: USING hnsw ((binary_quantize(embedding)::bit(N)) bit_hamming_ops)
            # because pgvector HNSW only supports ≤2000 dims for vector, ≤4000 for halfvec.
            cursor.execute(f"SET hnsw.ef_search = {self.settings.HNSW_EF_SEARCH}")
            ann_factor = getattr(self.settings, 'ANN_OVERSAMPLE_FACTOR', 4)
            cursor.execute(f"""
                SELECT
                    t.id,
                    t.title,
                    t.content,
                    t.group_slug,
                    t.created_at,
                    t.reply_count,
                    t.creator_uid,
                    g.title  as group_name,
                    u.username  as user_username,
                    u.nickname  as user_nickname,
                    u.avatar_url as user_avatar,
                    GREATEST(0, LEAST(1, COALESCE(1 - (tv.embedding <=> %s::vector), 0))) as similarity
                FROM (
                    SELECT topic_id
                    FROM topic_vectors
                    WHERE topic_id != %s
                    ORDER BY binary_quantize(embedding)::bit({self.vector_dim}) <~> binary_quantize(%s::vector)::bit({self.vector_dim})
                    LIMIT %s
                ) ann
                JOIN topic_vectors tv ON ann.topic_id = tv.topic_id
                JOIN topics t ON tv.topic_id = t.id
                LEFT JOIN groups g ON t.group_slug = g.slug
                LEFT JOIN users u ON t.creator_uid = u.uid
                WHERE t.display = 1
                ORDER BY tv.embedding <=> %s::vector
            """, (query_vector, topic_id, query_vector, (offset + fetch_limit) * ann_factor,
                  query_vector))
            rows = cursor.fetchall()

            # Step 3: same-author boost — re-sort candidates before slicing/reranking
            same_author_boost = self.settings.SAME_AUTHOR_BOOST
            if same_author_boost > 0 and source_creator_uid is not None:
                rows = sorted(
                    rows,
                    key=lambda r: (
                        min(1.0, r['similarity'] + same_author_boost)
                        if r['creator_uid'] == source_creator_uid
                        else r['similarity']
                    ),
                    reverse=True,
                )

            # Step 4: optional reranking (first page only)
            if rerank_active and len(rows) > k:
                cursor.execute(
                    "SELECT t.title, t.content, COALESCE(g.title, t.group_slug) as group_name "
                    "FROM topics t LEFT JOIN groups g ON t.group_slug = g.slug "
                    "WHERE t.id = %s",
                    (topic_id,),
                )
                src = cursor.fetchone()
                if src:
                    _, query_text = self.build_embed_text(
                        src['title'], src['content'], src['group_name'],
                        self.settings.EMBEDDING_INSTRUCTION,
                    )
                    documents = []
                    for row in rows:
                        _, doc_text = self.build_embed_text(
                            row['title'], row['content'], row['group_name'],
                            self.settings.EMBEDDING_INSTRUCTION,
                        )
                        documents.append(doc_text)

                    indices = self._rerank(query_text, documents, top_n=k)
                    rows = [rows[i] for i in indices[:k]] if indices else rows[:k]
                else:
                    rows = rows[:k]
            else:
                # Non-reranker path: apply offset in Python (boost may have changed order)
                rows = rows[offset:offset + k]

            # Step 5: format results
            recommendations = []
            for row in rows:
                if row['similarity'] < self.settings.MIN_SIMILARITY:
                    continue
                recommendations.append({
                    'id':            row['id'],
                    'title':         row['title'],
                    'similarity':    float(row['similarity']),
                    'url':           f"/group/topic/{row['id']}",
                    'group_slug':    row['group_slug'],
                    'created_at':    row['created_at'],
                    'reply_count':   row['reply_count'] or 0,
                    'group_name':    row['group_name'] or row['group_slug'],
                    'user_username': row['user_username'] or 'unknown',
                    'user_nickname': row['user_nickname'] or 'Unknown',
                    'user_avatar':   row['user_avatar'] or '',
                })

            return recommendations
        except Exception as e:
            logger.error(f"Similarity search failed for topic {topic_id}: {e}")
            raise

    def keyword_search(
        self,
        cursor: Cursor,
        query: str,
        k: int = 20,
    ) -> List[Dict]:
        """
        Substring match on topic titles (and content) for the raw query string.
        Used as the keyword arm of hybrid search.
        Title matches are ranked above content-only matches.
        """
        like_pat = f'%{query}%'
        cursor.execute("""
            SELECT
                t.id, t.title, t.group_slug, t.created_at, t.reply_count,
                g.title  AS group_name,
                u.username  AS user_username,
                u.nickname  AS user_nickname,
                u.avatar_url AS user_avatar,
                CASE WHEN t.title ILIKE %s THEN 1 ELSE 0 END AS title_hit
            FROM topics t
            LEFT JOIN groups g ON t.group_slug = g.slug
            LEFT JOIN users u ON t.creator_uid = u.uid
            WHERE t.display = 1
              AND (t.title ILIKE %s OR t.content ILIKE %s)
            ORDER BY title_hit DESC, t.reply_count DESC, t.created_at DESC
            LIMIT %s
        """, (like_pat, like_pat, like_pat, k))
        rows = cursor.fetchall()
        return [{
            'id':            r['id'],
            'title':         r['title'],
            'similarity':    1.0,
            'url':           f"/group/topic/{r['id']}",
            'group_slug':    r['group_slug'],
            'created_at':    r['created_at'],
            'reply_count':   r['reply_count'] or 0,
            'group_name':    r['group_name'] or r['group_slug'],
            'user_username': r['user_username'] or 'unknown',
            'user_nickname': r['user_nickname'] or 'Unknown',
            'user_avatar':   r['user_avatar'] or '',
        } for r in rows]

    def search_by_vector(
        self,
        cursor: Cursor,
        query_vector: np.ndarray,
        k: Optional[int] = None,
        offset: int = 0,
    ) -> List[Dict]:
        """
        Search for similar topics given a query vector directly.
        Used for free-text search where the query is not a stored topic.
        Uses the same 2-phase binary-quantization HNSW retrieval as search_similar.
        """
        if k is None:
            k = self.settings.TOP_K

        try:
            ann_factor = getattr(self.settings, 'ANN_OVERSAMPLE_FACTOR', 4)
            cursor.execute(f"SET hnsw.ef_search = {self.settings.HNSW_EF_SEARCH}")
            query_list = query_vector.tolist()
            cursor.execute(f"""
                SELECT
                    t.id,
                    t.title,
                    t.group_slug,
                    t.created_at,
                    t.reply_count,
                    g.title  AS group_name,
                    u.username  AS user_username,
                    u.nickname  AS user_nickname,
                    u.avatar_url AS user_avatar,
                    GREATEST(0, LEAST(1, COALESCE(1 - (tv.embedding <=> %s::vector), 0))) AS similarity
                FROM (
                    SELECT topic_id
                    FROM topic_vectors
                    ORDER BY binary_quantize(embedding)::bit({self.vector_dim})
                              <~> binary_quantize(%s::vector)::bit({self.vector_dim})
                    LIMIT %s
                ) ann
                JOIN topic_vectors tv ON ann.topic_id = tv.topic_id
                JOIN topics t ON tv.topic_id = t.id
                LEFT JOIN groups g ON t.group_slug = g.slug
                LEFT JOIN users u ON t.creator_uid = u.uid
                WHERE t.display = 1
                ORDER BY tv.embedding <=> %s::vector
                LIMIT %s OFFSET %s
            """, (query_list, query_list, (offset + k) * ann_factor, query_list, k, offset))

            rows = cursor.fetchall()

            results = []
            for row in rows:
                if row['similarity'] < self.settings.MIN_SIMILARITY:
                    continue
                results.append({
                    'id':            row['id'],
                    'title':         row['title'],
                    'similarity':    float(row['similarity']),
                    'url':           f"/group/topic/{row['id']}",
                    'group_slug':    row['group_slug'],
                    'created_at':    row['created_at'],
                    'reply_count':   row['reply_count'] or 0,
                    'group_name':    row['group_name'] or row['group_slug'],
                    'user_username': row['user_username'] or 'unknown',
                    'user_nickname': row['user_nickname'] or 'Unknown',
                    'user_avatar':   row['user_avatar'] or '',
                })

            return results
        except Exception as e:
            logger.error(f"Vector search by text failed: {e}")
            raise

    # ── Utility ───────────────────────────────────────────────────────────────

    def get_vector_count(self, cursor: Cursor) -> int:
        try:
            cursor.execute("SELECT COUNT(*) FROM topic_vectors")
            result = cursor.fetchone()
            return result['count'] if result else 0
        except Exception as e:
            logger.error(f"Failed to get vector count: {e}")
            return 0

    def initialize_vectors(self, cursor: Cursor, limit: Optional[int] = None) -> int:
        """
        Vectorize all topics that don't have up-to-date vectors yet.
        Uses keyset pagination to avoid loading the entire table into memory.
        """
        try:
            internal_batch_size = getattr(self.settings, 'BATCH_SIZE', 100)
            fetch_size = min(limit, internal_batch_size) if limit else internal_batch_size
            after_id = 0
            total_success = 0
            total_processed = 0

            while True:
                remaining = (limit - total_processed) if limit else fetch_size
                if remaining <= 0:
                    break

                cursor.execute("""
                    SELECT t.id, t.title, t.content,
                           COALESCE(g.title, t.group_slug) as group_name
                    FROM topics t
                    LEFT JOIN topic_vectors tv ON t.id = tv.topic_id
                    LEFT JOIN groups g ON t.group_slug = g.slug
                    WHERE tv.topic_id IS NULL
                        AND t.display = 1
                        AND t.id > %s
                    ORDER BY t.id
                    LIMIT %s
                """, (after_id, min(remaining, fetch_size)))

                batch = cursor.fetchall()
                if not batch:
                    break

                after_id = batch[-1]['id']
                total_processed += len(batch)
                total_success += self.upsert_topic_vectors_batch(cursor, batch)
                logger.info(f"Progress: {total_processed} topics processed ({total_success} new vectors)")

            if total_processed:
                logger.info(f"Vectorization complete: {total_success} new vectors created")
            else:
                logger.debug("No topics to vectorize")
            return total_success
        except Exception as e:
            logger.error(f"Initialization failed: {e}")
            raise
