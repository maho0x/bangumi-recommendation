"""
Pydantic models for API request/response validation
"""
from pydantic import BaseModel, Field, ConfigDict
from datetime import datetime
from typing import List, Optional

# Shared empty-namespace ConfigDict (suppresses protected_namespaces warning for
# fields like model_loaded without coupling every model to the same options).
_cfg = ConfigDict()


class RecommendationItem(BaseModel):
    """Single recommendation item"""
    id: int = Field(..., description="Topic ID")
    title: str = Field(..., description="Topic title")
    similarity: float = Field(..., ge=0.0, le=1.0, description="Similarity score (0.0-1.0)")
    url: str = Field(..., description="Topic URL")
    group_slug: str = Field(..., description="Group slug")
    created_at: datetime = Field(..., description="Topic creation time")
    reply_count: int = Field(0, description="Number of replies")
    group_name: str = Field(..., description="Group title")
    user_username: str = Field(..., description="Creator username")
    user_nickname: str = Field(..., description="Creator nickname")
    user_avatar: str = Field(..., description="Creator avatar URL")
    
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "id": 123456,
                "title": "推荐一些好看的动画",
                "similarity": 0.85,
                "url": "https://bgm.tv/group/topic/123456",
                "group_slug": "anime",
                "created_at": "2024-01-01T00:00:00",
                "reply_count": 42,
                "group_name": "动画欣赏",
                "user_username": "sai",
                "user_nickname": "Sai",
                "user_avatar": "https://lain.bgm.tv/pic/user/s/000/01/00/10086.jpg",
            }
        }
    )


class RecommendationResponse(BaseModel):
    """Response for recommendation endpoint"""
    topic_id: int = Field(..., description="Query topic ID")
    recommendations: List[RecommendationItem] = Field(..., description="List of recommended topics")
    execution_time_ms: float = Field(..., description="Query execution time in milliseconds")
    
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "topic_id": 123456,
                "recommendations": [
                    {
                        "id": 123457,
                        "title": "动画推荐",
                        "similarity": 0.92,
                        "url": "https://bgm.tv/group/topic/123457",
                        "group_slug": "anime",
                        "created_at": "2024-01-02T00:00:00",
                    }
                ],
                "execution_time_ms": 45.2,
            }
        }
    )


class HealthResponse(BaseModel):
    """Response for health check endpoint"""
    status: str = Field(..., description="Service status")
    vector_count: int = Field(..., description="Number of vectorized topics")
    model_loaded: bool = Field(..., serialization_alias="model_loaded", description="Whether embedding API is configured")
    pgvector_installed: bool = Field(..., description="Whether pgvector extension is installed")
    database_connected: bool = Field(..., description="Whether database connection is healthy")
    
    model_config = ConfigDict(
        protected_namespaces=(),
        json_schema_extra={
            "example": {
                "status": "healthy",
                "vector_count": 10000,
                "model_loaded": True,
                "pgvector_installed": True,
                "database_connected": True
            }
        }
    )


class ErrorResponse(BaseModel):
    """Error response model"""
    detail: str = Field(..., description="Error message")

    model_config = ConfigDict(
        json_schema_extra={"example": {"detail": "Topic not found or not vectorized"}}
    )


class TrendingItem(BaseModel):
    """Single trending item data"""
    topic: RecommendationItem = Field(..., description="The hot topic details")


class TrendingResponse(BaseModel):
    """Response for trending endpoint"""
    trends: List[TrendingItem] = Field(..., description="List of trending clusters")
    execution_time_ms: float = Field(..., description="Query execution time in milliseconds")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "trends": [],
                "execution_time_ms": 15.3,
            }
        }
    )
