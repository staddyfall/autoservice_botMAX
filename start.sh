#!/bin/bash

# AutoService Bot Startup Script
# Usage: ./start.sh [production|development]

MODE=${1:-development}

echo "Starting AutoService Bot in $MODE mode..."

# Create necessary directories
mkdir -p data logs

# Set permissions
chmod 755 data logs

if [ "$MODE" = "production" ]; then
    echo "Production mode: Using Docker Compose"
    
    # Check if .env exists
    if [ ! -f .env ]; then
        echo "ERROR: .env file not found. Copy from .env.example and configure."
        exit 1
    fi
    
    # Start with Docker Compose
    docker-compose up -d
    
    echo "Bot started in background. Use 'docker-compose logs -f' to view logs."
    echo "Use 'docker-compose down' to stop the bot."
    
elif [ "$MODE" = "development" ]; then
    echo "Development mode: Direct Python execution"
    
    # Check if virtual environment exists
    if [ ! -d "venv" ]; then
        echo "Creating virtual environment..."
        python3 -m venv venv
    fi
    
    # Activate virtual environment
    source venv/bin/activate
    
    # Install/update dependencies
    echo "Installing dependencies..."
    pip install -r requirements.txt
    
    # Run the bot
    echo "Starting bot..."
    python autoservice_bot.py
    
else
    echo "Invalid mode. Use 'production' or 'development'"
    exit 1
fi