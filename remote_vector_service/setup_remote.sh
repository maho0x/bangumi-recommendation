#!/bin/bash
set -e

echo "Setting up remote vector service..."

# Update package list
# sudo apt-get update

# Install Python and pip if not existing (assumed existing generally)
# sudo apt-get install -y python3 python3-pip

# Install dependencies
echo "Installing Python dependencies..."
pip3 install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cpu
pip3 install sentence-transformers fastapi uvicorn pydantic numpy

echo "Creating models directory..."
mkdir -p models

echo "Setup complete. You can run the server with:"
echo "python3 -m uvicorn remote_server:app --host 0.0.0.0 --port 8000"
