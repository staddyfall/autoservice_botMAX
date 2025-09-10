@echo off
REM AutoService Bot Startup Script for Windows
REM Usage: start.bat [production|development]

set MODE=%1
if "%MODE%"=="" set MODE=development

echo Starting AutoService Bot in %MODE% mode...

REM Create necessary directories
if not exist data mkdir data
if not exist logs mkdir logs

if "%MODE%"=="production" (
    echo Production mode: Using Docker Compose
    
    REM Check if .env exists
    if not exist .env (
        echo ERROR: .env file not found. Copy from .env.example and configure.
        pause
        exit /b 1
    )
    
    REM Start with Docker Compose
    docker-compose up -d
    
    echo Bot started in background. Use 'docker-compose logs -f' to view logs.
    echo Use 'docker-compose down' to stop the bot.
    
) else if "%MODE%"=="development" (
    echo Development mode: Direct Python execution
    
    REM Check if virtual environment exists
    if not exist venv (
        echo Creating virtual environment...
        python -m venv venv
    )
    
    REM Activate virtual environment
    call venv\Scripts\activate.bat
    
    REM Install/update dependencies
    echo Installing dependencies...
    pip install -r requirements.txt
    
    REM Run the bot
    echo Starting bot...
    python autoservice_bot.py
    
) else (
    echo Invalid mode. Use 'production' or 'development'
    pause
    exit /b 1
)

pause