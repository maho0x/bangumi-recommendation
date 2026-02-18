#!/bin/bash
# Quick Start Script for Bangumi Recommendation System

set -e

echo "🚀 Bangumi Recommendation System - Quick Start"
echo "=============================================="

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Check if .env exists
if [ ! -f .env ]; then
    echo -e "${YELLOW}⚠️  .env file not found${NC}"
    echo "Creating .env from .env.example..."
    cp .env.example .env
    echo -e "${RED}❌ Please edit .env file and set DB_PASSWORD${NC}"
    exit 1
fi

# Check if virtual environment exists
if [ ! -d "venv" ]; then
    echo "📦 Creating virtual environment..."
    python3 -m venv venv
fi

# Activate virtual environment
echo "🔧 Activating virtual environment..."
source venv/bin/activate

# Install dependencies
echo "📥 Installing dependencies..."
pip install -q --upgrade pip
pip install -q -r requirements.txt

# Check database connection
echo "🔍 Checking database connection..."
python3 << EOF
from config import settings
import psycopg2
try:
    conn = psycopg2.connect(
        dbname=settings.DB_NAME,
        user=settings.DB_USER,
        password=settings.DB_PASSWORD,
        host=settings.DB_HOST,
        port=settings.DB_PORT
    )
    conn.close()
    print("✓ Database connection successful")
except Exception as e:
    print(f"❌ Database connection failed: {e}")
    exit(1)
EOF

if [ $? -ne 0 ]; then
    exit 1
fi

# Check if pgvector is installed
echo "🔍 Checking pgvector extension..."
psql -d bangumi_search -U postgres -h 127.0.0.1 -c "SELECT * FROM pg_extension WHERE extname = 'vector';" > /dev/null 2>&1

if [ $? -ne 0 ]; then
    echo -e "${RED}❌ pgvector extension not found${NC}"
    echo "Please install pgvector first:"
    echo "  Ubuntu/Debian: sudo apt install postgresql-15-pgvector"
    echo "  Or compile from source: https://github.com/pgvector/pgvector"
    exit 1
fi

echo -e "${GREEN}✓ pgvector extension found${NC}"

# Check if topic_vectors table exists
echo "🔍 Checking topic_vectors table..."
TABLE_EXISTS=$(psql -d bangumi_search -U postgres -h 127.0.0.1 -tAc "SELECT EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'topic_vectors');")

if [ "$TABLE_EXISTS" != "t" ]; then
    echo -e "${YELLOW}⚠️  topic_vectors table not found${NC}"
    echo "Initializing database..."
    psql -d bangumi_search -U postgres -h 127.0.0.1 -f init_db.sql
    echo -e "${GREEN}✓ Database initialized${NC}"
else
    echo -e "${GREEN}✓ topic_vectors table exists${NC}"
fi

# Check vectorization status
echo "📊 Checking vectorization status..."
python3 update_vectors.py --status

# Ask if user wants to vectorize now
echo ""
read -p "Do you want to vectorize topics now? (y/N) " -n 1 -r
echo
if [[ $REPLY =~ ^[Yy]$ ]]; then
    read -p "Enter limit (press Enter for all): " LIMIT
    if [ -z "$LIMIT" ]; then
        python3 update_vectors.py
    else
        python3 update_vectors.py --limit $LIMIT
    fi
fi

# Start the server
echo ""
echo -e "${GREEN}✅ Setup complete!${NC}"
echo ""
echo "To start the recommendation server:"
echo "  python recommendation_server.py"
echo ""
echo "Or run in background:"
echo "  nohup python recommendation_server.py > server.log 2>&1 &"
echo ""
echo "API will be available at: http://localhost:12791"
echo "API docs: http://localhost:12791/docs"
