"""
Configuration management for Bangumi Recommendation System
"""
import os
from pydantic_settings import BaseSettings
from typing import Optional


class RecommendationSettings(BaseSettings):
    """
    Configuration settings for the recommendation system.
    """
    # ============================================
    # Database Configuration
    # ============================================
    DB_NAME: str = "bangumi_search"
    DB_USER: str = "postgres"
    DB_PASSWORD: str = ""
    DB_HOST: str = "127.0.0.1"
    DB_PORT: str = "5432"
    
    DB_MIN_CONNECTIONS: int = 5
    DB_MAX_CONNECTIONS: int = 30
    
    # ============================================
    # Model Configuration
    # ============================================
    MAX_TEXT_LENGTH: int = 4096          # character limit per text before encoding
    VECTOR_DIM: int = 4096               # must match the embedding model output dim
    # Included in text_hash so changing the model auto-invalidates all cached vectors
    MODEL_TAG: str = "qwen3-8b-4096-v2"
    # Optional instruction prefix (Qwen3-Embedding instruction-tuned feature)
    EMBEDDING_INSTRUCTION: str = ""

    # ============================================
    # Embedding API (OpenAI-compatible, e.g. SiliconFlow, OpenRouter)
    # ============================================
    EMBEDDING_API_URL: Optional[str] = None   # e.g. https://api.siliconflow.cn/v1/embeddings
    EMBEDDING_API_KEY: Optional[str] = None
    EMBEDDING_MODEL: Optional[str] = None     # e.g. Qwen/Qwen3-Embedding-8B
    # Fallback API — used when primary EMBEDDING_API_URL fails
    EMBEDDING_API_URL_FALLBACK: Optional[str] = None
    EMBEDDING_API_KEY_FALLBACK: Optional[str] = None
    EMBEDDING_MODEL_FALLBACK: Optional[str] = None

    # ============================================
    # Reranker (Cohere/SiliconFlow-compatible /rerank endpoint)
    # ============================================
    RERANKER_ENABLED: bool = False
    RERANKER_API_URL: Optional[str] = None    # e.g. https://api.siliconflow.cn/v1/rerank
    RERANKER_API_KEY: Optional[str] = None
    RERANKER_MODEL: Optional[str] = None      # e.g. BAAI/bge-reranker-v2-m3
    RERANKER_CANDIDATE_SIZE: int = 50         # fetch this many candidates before reranking
    
    # ============================================
    # Recommendation Configuration
    # ============================================
    TOP_K: int = 5
    BATCH_SIZE: int = 32
    MIN_SIMILARITY: float = 0.0
    
    # ============================================
    # API Configuration
    # ============================================
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 12791
    API_RELOAD: bool = False
    CORS_ORIGINS: list[str] = ["*"]
    
    # ============================================
    # Performance Configuration
    # ============================================
    HNSW_EF_SEARCH: int = 100
    # Binary-quantization ANN oversample factor: fetch N× candidates then exact-rerank.
    # Higher = better quality, slower. Recommended range: 4–8.
    ANN_OVERSAMPLE_FACTOR: int = 4
    # Similarity bonus for topics by the same creator as the query topic (0.0 = disabled).
    SAME_AUTHOR_BOOST: float = 0.05
    ENABLE_CACHE: bool = False
    CACHE_TTL: int = 3600          # seconds; also controls CF max-age
    CACHE_MAX_SIZE: int = 5000     # max entries in the in-process LRU cache
    
    # Enable background vectorization loop (set to False to save CPU/GPU)
    ENABLE_BACKGROUND_UPDATE: bool = True
    
    # ============================================
    # Trending Configuration
    # ============================================
    TRENDING_DAYS: int = 7                          # Analyze topics from last N days
    TRENDING_TOP_K: int = 10                        # Return top K trending clusters
    TRENDING_SIMILARITY_THRESHOLD: float = 0.65     # Clustering similarity threshold
    TRENDING_MIN_CLUSTER_SIZE: int = 2              # Minimum topics per cluster
    TRENDING_UPDATE_INTERVAL: int = 3600            # Recompute interval in seconds

    # ============================================
    # Logging Configuration
    # ============================================
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    # ============================================
    # Cloudflare Configuration
    # ============================================
    CF_API_TOKEN: Optional[str] = None
    CF_ZONE_ID: Optional[str] = None

    # ============================================
    # Internal API Security
    # ============================================
    # Set this to a random secret. Required to call /internal/vectorize.
    # If unset, the endpoint is open (backwards-compatible but insecure).
    INTERNAL_API_TOKEN: Optional[str] = None

    # ============================================
    # API Timeout
    # ============================================
    API_TIMEOUT: float = 120.0

    def get_db_url(self) -> str:
        return f"postgresql://{self.DB_USER}:{self.DB_PASSWORD}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
    
    def validate_settings(self) -> None:
        if not self.DB_PASSWORD:
            raise ValueError("DB_PASSWORD is required")
        if self.TOP_K < 1:
            raise ValueError("TOP_K must be at least 1")
        if self.BATCH_SIZE < 1:
            raise ValueError("BATCH_SIZE must be at least 1")
        if not (0.0 <= self.MIN_SIMILARITY <= 1.0):
            raise ValueError("MIN_SIMILARITY must be between 0.0 and 1.0")
        if self.MAX_TEXT_LENGTH < 1:
            raise ValueError("MAX_TEXT_LENGTH must be at least 1")

    class Config:
        env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
        env_file_encoding = "utf-8"
        case_sensitive = True
        extra = "ignore"


# Global settings instance
settings = RecommendationSettings()
