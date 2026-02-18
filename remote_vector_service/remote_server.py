import os
import logging
from typing import List
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import torch
from sentence_transformers import SentenceTransformer
import numpy as np

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="Remote Vector Service")

# Configuration
MODEL_NAME = os.getenv("MODEL_NAME", "Qwen/Qwen3-Embedding-0.6B")
MODEL_CACHE_DIR = os.getenv("MODEL_CACHE_DIR", "./models")

class EncodeRequest(BaseModel):
    texts: List[str]

class VectorResponse(BaseModel):
    vectors: List[List[float]]

# Global model variable
model = None

@app.on_event("startup")
async def startup_event():
    global model
    try:
        logger.info(f"Loading embedding model: {MODEL_NAME}")
        # Use CPU by default for ARM server unless CUDA is available
        device = "cuda" if torch.cuda.is_available() else "cpu"
        logger.info(f"Using device: {device}")
        
        model = SentenceTransformer(
            MODEL_NAME,
            cache_folder=MODEL_CACHE_DIR,
            device=device,
            trust_remote_code=True
        )
        logger.info("Model loaded successfully")
    except Exception as e:
        logger.error(f"Failed to load model: {e}")
        # We don't raise here to allow the server to start, but requests will fail
        pass

@app.post("/encode", response_model=VectorResponse)
async def encode_texts(request: EncodeRequest):
    global model
    if model is None:
        raise HTTPException(status_code=503, detail="Model not loaded")
    
    try:
        if not request.texts:
            return VectorResponse(vectors=[])
            
        logger.info(f"Encoding {len(request.texts)} texts")
        vectors = model.encode(
            request.texts,
            convert_to_numpy=True,
            show_progress_bar=False,
            normalize_embeddings=False
        )
        
        logger.info(f"Encoding successful. Shape: {vectors.shape}")
        if len(vectors) > 0:
            # Log a preview of the first vector
            preview = vectors[0][:5].tolist()
            logger.info(f"Vector preview (first 5 dims): {preview}...")
        
        # Convert numpy array to list of lists for JSON serialization
        return VectorResponse(vectors=vectors.tolist())
        
    except Exception as e:
        logger.error(f"Encoding failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/health")
async def health_check():
    return {
        "status": "ok", 
        "model_loaded": model is not None,
        "device": str(model.device) if model else "none"
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
