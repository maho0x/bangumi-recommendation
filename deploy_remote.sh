#!/bin/bash
set -e

REMOTE_HOST="${REMOTE_HOST:-10.0.0.4}"
REMOTE_PORT="${REMOTE_PORT:-15000}"
REMOTE_USER="${REMOTE_USER:-root}"
REMOTE_PASS="${REMOTE_PASS:-}"
REMOTE_DIR="/root/bangumi_vector_service"
SERVER_PORT="17456"

# Create remote directory
echo "Creating remote directory..."
sshpass -p "$REMOTE_PASS" ssh -p $REMOTE_PORT -o StrictHostKeyChecking=no $REMOTE_USER@$REMOTE_HOST "mkdir -p $REMOTE_DIR/models"

# Copy files
echo "Copying files..."
sshpass -p "$REMOTE_PASS" scp -P $REMOTE_PORT -o StrictHostKeyChecking=no remote_server.py $REMOTE_USER@$REMOTE_HOST:$REMOTE_DIR/
sshpass -p "$REMOTE_PASS" scp -P $REMOTE_PORT -o StrictHostKeyChecking=no setup_remote.sh $REMOTE_USER@$REMOTE_HOST:$REMOTE_DIR/

# Install dependencies and start server
echo "Installing dependencies and starting server..."
sshpass -p "$REMOTE_PASS" ssh -p $REMOTE_PORT -o StrictHostKeyChecking=no $REMOTE_USER@$REMOTE_HOST "cd $REMOTE_DIR && \
    apt-get install -y python3-venv && \
    python3 -m venv venv && \
    ./venv/bin/pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cpu && \
    ./venv/bin/pip install sentence-transformers fastapi uvicorn pydantic numpy && \
    fuser -k $SERVER_PORT/tcp || true && \
    nohup ./venv/bin/python -m uvicorn remote_server:app --host 127.0.0.1 --port $SERVER_PORT > server.log 2>&1 &"

echo "Deployment complete. Server should be running on port $SERVER_PORT."
