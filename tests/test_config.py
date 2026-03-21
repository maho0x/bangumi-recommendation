"""
Tests for configuration management
"""
import pytest
from pydantic import ValidationError

from config import RecommendationSettings


def test_settings_default_values():
    """Test that default values are set correctly when explicitly provided"""
    settings = RecommendationSettings(DB_PASSWORD="test")
    assert settings.TOP_K == 5
    assert settings.BATCH_SIZE == 32
    assert settings.CACHE_TTL == 3600
    assert settings.VECTOR_DIM == 4096


def test_settings_with_password():
    """Test settings with required password"""
    settings = RecommendationSettings(DB_PASSWORD="test_password")
    
    assert settings.DB_NAME == "bangumi_search"
    assert settings.DB_USER == "postgres"
    assert settings.DB_PASSWORD == "test_password"
    assert settings.DB_HOST == "127.0.0.1"
    assert settings.DB_PORT == "5432"
    assert settings.TOP_K == 5
    assert settings.BATCH_SIZE == 32


def test_get_db_url():
    """Test database URL generation"""
    settings = RecommendationSettings(DB_PASSWORD="test_pass")
    url = settings.get_db_url()
    
    assert url == "postgresql://postgres:test_pass@127.0.0.1:5432/bangumi_search"


def test_validate_settings_success():
    """Test settings validation with valid values"""
    settings = RecommendationSettings(
        DB_PASSWORD="test_password",
        TOP_K=5,
        BATCH_SIZE=32,
        MIN_SIMILARITY=0.5
    )
    
    # Should not raise
    settings.validate_settings()


def test_validate_settings_invalid_top_k():
    """Test validation fails with invalid TOP_K"""
    settings = RecommendationSettings(
        DB_PASSWORD="test_password",
        TOP_K=0
    )
    
    with pytest.raises(ValueError, match="TOP_K must be at least 1"):
        settings.validate_settings()


def test_validate_settings_invalid_similarity():
    """Test validation fails with invalid MIN_SIMILARITY"""
    settings = RecommendationSettings(
        DB_PASSWORD="test_password",
        MIN_SIMILARITY=1.5
    )
    
    with pytest.raises(ValueError, match="MIN_SIMILARITY must be between"):
        settings.validate_settings()


def test_validate_settings_missing_password():
    """Test validation fails without password"""
    # Create settings with empty password
    settings = RecommendationSettings(DB_PASSWORD="")
    
    with pytest.raises(ValueError, match="DB_PASSWORD is required"):
        settings.validate_settings()
