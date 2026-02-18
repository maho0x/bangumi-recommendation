#!/bin/bash
set -e

REMOTE_DIR="/root/bangumi_vector_service"
SERVER_PORT="17456"

echo "Installing Node.js and PM2..."
# Install Node.js (using setup script for better compatibility)
curl -fsSL https://deb.nodesource.com/setup_18.x | bash -
apt-get install -y nodejs
npm install -g pm2

echo "Configuring Firewall..."
# Try UFW
if command -v ufw > /dev/null; then
    ufw allow $SERVER_PORT/tcp || true
    ufw reload || true
fi

# Try Firewalld
if command -v firewall-cmd > /dev/null; then
    firewall-cmd --add-port=$SERVER_PORT/tcp --permanent || true
    firewall-cmd --reload || true
fi

# Try IPTables (fallback)
iptables -I INPUT -p tcp --dport $SERVER_PORT -j ACCEPT || true

echo "Starting Application with PM2..."
cd $REMOTE_DIR

# Check if process exists and delete it
pm2 delete vector-service || true

# Start with PM2 (using venv python)
pm2 start ./venv/bin/python --name vector-service -- -m uvicorn remote_server:app --host 0.0.0.0 --port $SERVER_PORT

# Save PM2 list
pm2 save
pm2 startup | tail -n 1 | bash || true

echo "Persistence setup complete."
