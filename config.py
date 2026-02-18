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
    MODEL_NAME: str = "Qwen/Qwen3-Embedding-0.6B"
    MODEL_CACHE_DIR: str = "./models"
    MAX_TEXT_LENGTH: int = 512
    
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
    ENABLE_CACHE: bool = False
    CACHE_TTL: int = 3600
    REDIS_URL: Optional[str] = None
    
    # Enable background vectorization loop (set to False to save CPU/GPU)
    ENABLE_BACKGROUND_UPDATE: bool = True
    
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
    # Remote Offloading Configuration
    # ============================================
    REMOTE_VECTOR_URL: Optional[str] = None
    REMOTE_TIMEOUT: float = 10.0
    DISABLE_LOCAL_MODEL: bool = False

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
