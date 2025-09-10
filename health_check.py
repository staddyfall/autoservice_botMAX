#!/usr/bin/env python3
"""
Health check script for AutoService Bot
Can be used by monitoring systems or hosting providers
"""

import os
import sys
import sqlite3
import logging
from datetime import datetime
import requests
import json

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def check_database():
    """Check if database is accessible and has required tables."""
    try:
        db_path = os.getenv("DB_PATH", "autoservice_bot.db")
        
        if not os.path.exists(db_path):
            logger.error(f"Database file not found: {db_path}")
            return False
            
        conn = sqlite3.connect(db_path, timeout=5.0)
        cursor = conn.cursor()
        
        # Check if main tables exist
        required_tables = ['bookings', 'users', 'parts_requests']
        for table in required_tables:
            cursor.execute(f"SELECT COUNT(*) FROM {table}")
            count = cursor.fetchone()[0]
            logger.info(f"Table {table}: {count} records")
        
        conn.close()
        logger.info("Database check: OK")
        return True
        
    except Exception as e:
        logger.error(f"Database check failed: {e}")
        return False

def check_bot_token():
    """Check if bot token is valid by making a test API call."""
    try:
        from dotenv import load_dotenv
        load_dotenv()
        
        bot_token = os.getenv("BOT_TOKEN")
        if not bot_token:
            logger.error("BOT_TOKEN not found in environment")
            return False
            
        # Test bot token
        response = requests.get(
            f"https://api.telegram.org/bot{bot_token}/getMe",
            timeout=10
        )
        
        if response.status_code == 200:
            bot_info = response.json()
            if bot_info.get("ok"):
                username = bot_info["result"]["username"]
                logger.info(f"Bot token check: OK (@{username})")
                return True
        
        logger.error(f"Bot token check failed: {response.status_code}")
        return False
        
    except Exception as e:
        logger.error(f"Bot token check failed: {e}")
        return False

def check_google_sheets():
    """Check Google Sheets integration if enabled."""
    try:
        from dotenv import load_dotenv
        load_dotenv()
        
        gs_enabled = os.getenv("GS_ENABLED", "0") in {"1", "true", "True"}
        if not gs_enabled:
            logger.info("Google Sheets integration disabled")
            return True
            
        import gspread
        from google.oauth2.service_account import Credentials
        
        # Check credentials
        creds_path = os.getenv("GS_CREDS_PATH")
        creds_json = os.getenv("GS_CREDS_JSON")
        
        if not (creds_path or creds_json):
            logger.error("Google Sheets credentials not configured")
            return False
            
        if creds_path and os.path.exists(creds_path):
            with open(creds_path, 'r') as f:
                creds_info = json.load(f)
        elif creds_json:
            creds_info = json.loads(creds_json)
        else:
            logger.error("Google Sheets credentials file not found")
            return False
            
        # Test connection
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_info(creds_info, scopes=scopes)
        client = gspread.authorize(creds)
        
        spreadsheet_id = os.getenv("GS_SPREADSHEET_ID")
        if spreadsheet_id:
            sheet = client.open_by_key(spreadsheet_id)
            logger.info(f"Google Sheets check: OK ({sheet.title})")
        else:
            logger.warning("Google Sheets ID not configured")
            
        return True
        
    except Exception as e:
        logger.error(f"Google Sheets check failed: {e}")
        return False

def check_disk_space():
    """Check available disk space."""
    try:
        import shutil
        
        total, used, free = shutil.disk_usage(".")
        free_gb = free // (1024**3)
        
        if free_gb < 1:
            logger.warning(f"Low disk space: {free_gb}GB free")
            return False
        else:
            logger.info(f"Disk space check: OK ({free_gb}GB free)")
            return True
            
    except Exception as e:
        logger.error(f"Disk space check failed: {e}")
        return False

def main():
    """Run all health checks."""
    logger.info("Starting health check...")
    
    checks = [
        ("Database", check_database),
        ("Bot Token", check_bot_token),
        ("Google Sheets", check_google_sheets),
        ("Disk Space", check_disk_space),
    ]
    
    results = {}
    all_passed = True
    
    for name, check_func in checks:
        logger.info(f"Checking {name}...")
        try:
            result = check_func()
            results[name] = result
            if not result:
                all_passed = False
        except Exception as e:
            logger.error(f"Check {name} failed with exception: {e}")
            results[name] = False
            all_passed = False
    
    # Summary
    logger.info("Health check results:")
    for name, result in results.items():
        status = "✅ PASS" if result else "❌ FAIL"
        logger.info(f"  {name}: {status}")
    
    if all_passed:
        logger.info("🎉 All health checks passed!")
        sys.exit(0)
    else:
        logger.error("❌ Some health checks failed!")
        sys.exit(1)

if __name__ == "__main__":
    main()