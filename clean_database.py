#!/usr/bin/env python3
"""
Database cleanup script for production deployment
Removes all test data while preserving the schema structure
"""

import os
import sqlite3
import shutil
from datetime import datetime
import logging

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

def backup_database(db_path: str) -> str:
    """Create a backup of the current database"""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{db_path}.backup_{timestamp}"
    
    try:
        shutil.copy2(db_path, backup_path)
        logger.info(f"Database backed up to: {backup_path}")
        return backup_path
    except Exception as e:
        logger.error(f"Failed to create backup: {e}")
        raise

def clean_database(db_path: str):
    """Clean all test data from the database while preserving schema"""
    
    if not os.path.exists(db_path):
        logger.error(f"Database file not found: {db_path}")
        return False
    
    # Create backup first
    backup_path = backup_database(db_path)
    
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        # Get current counts before cleaning
        tables_to_clean = [
            'bookings', 'users', 'parts_requests', 'user_history',
            'booking_reminders', 'maintenance_reminders', 'client_analytics',
            'photo_documentation', 'service_documents', 'notifications',
            'waitlist'
        ]
        
        # Show what will be deleted
        logger.info("Current database contents:")
        for table in tables_to_clean:
            try:
                cursor.execute(f"SELECT COUNT(*) FROM {table}")
                count = cursor.fetchone()[0]
                logger.info(f"  {table}: {count} records")
            except sqlite3.OperationalError:
                logger.warning(f"  {table}: table doesn't exist")
        
        # Ask for confirmation
        response = input("\nThis will DELETE ALL DATA above. Continue? (yes/no): ").lower().strip()
        if response not in ['yes', 'y']:
            logger.info("Cleanup cancelled by user")
            return False
        
        # Clean the tables
        logger.info("Cleaning database...")
        for table in tables_to_clean:
            try:
                cursor.execute(f"DELETE FROM {table}")
                deleted_count = cursor.rowcount
                logger.info(f"  Cleaned {table}: {deleted_count} records deleted")
            except sqlite3.OperationalError as e:
                logger.warning(f"  Could not clean {table}: {e}")
        
        # Reset auto-increment sequences
        logger.info("Resetting auto-increment sequences...")
        for table in tables_to_clean:
            try:
                cursor.execute(f"DELETE FROM sqlite_sequence WHERE name='{table}'")
            except sqlite3.OperationalError:
                pass  # Table might not have auto-increment
        
        # Vacuum to reclaim space
        logger.info("Vacuuming database...")
        cursor.execute("VACUUM")
        
        conn.commit()
        conn.close()
        
        logger.info("✅ Database successfully cleaned for production!")
        logger.info(f"📁 Backup saved as: {backup_path}")
        
        # Verify cleanup
        verify_cleanup(db_path)
        
        return True
        
    except Exception as e:
        logger.error(f"Error during cleanup: {e}")
        logger.info(f"Restoring from backup: {backup_path}")
        
        try:
            shutil.copy2(backup_path, db_path)
            logger.info("Database restored from backup")
        except Exception as restore_error:
            logger.error(f"Failed to restore backup: {restore_error}")
        
        return False

def verify_cleanup(db_path: str):
    """Verify that the database is properly cleaned"""
    logger.info("Verifying cleanup...")
    
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    
    # Check that main tables are empty
    main_tables = ['bookings', 'users', 'parts_requests']
    all_clean = True
    
    for table in main_tables:
        try:
            cursor.execute(f"SELECT COUNT(*) FROM {table}")
            count = cursor.fetchone()[0]
            if count > 0:
                logger.warning(f"  {table} still has {count} records!")
                all_clean = False
            else:
                logger.info(f"  ✅ {table}: empty")
        except sqlite3.OperationalError:
            logger.warning(f"  {table}: table doesn't exist")
    
    # Check that schema is intact
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [row[0] for row in cursor.fetchall()]
    logger.info(f"Schema preserved: {len(tables)} tables found")
    
    conn.close()
    
    if all_clean:
        logger.info("✅ Verification passed: Database is clean and ready for production")
    else:
        logger.warning("⚠️ Verification failed: Some tables still contain data")
    
    return all_clean

def create_fresh_database(db_path: str):
    """Create a completely fresh database with clean schema"""
    logger.info("Creating fresh database...")
    
    if os.path.exists(db_path):
        backup_database(db_path)
        os.remove(db_path)
    
    # Import and run the db_init function
    try:
        import sys
        sys.path.append(os.path.dirname(__file__))
        from autoservice_bot import db_init
        
        db_init()
        logger.info("✅ Fresh database created successfully!")
        return True
        
    except Exception as e:
        logger.error(f"Failed to create fresh database: {e}")
        return False

def main():
    """Main cleanup function"""
    print("🚗 AutoService Bot - Database Cleanup Tool")
    print("=" * 50)
    
    db_path = os.getenv("DB_PATH", "autoservice_bot.db")
    
    if not os.path.exists(db_path):
        print(f"Database file not found: {db_path}")
        response = input("Create a fresh database? (yes/no): ").lower().strip()
        if response in ['yes', 'y']:
            return create_fresh_database(db_path)
        else:
            print("Cleanup cancelled")
            return False
    
    print(f"Database: {db_path}")
    
    print("\nOptions:")
    print("1. Clean existing database (preserve schema, remove data)")
    print("2. Create completely fresh database")
    print("3. Cancel")
    
    choice = input("\nChoose option (1-3): ").strip()
    
    if choice == "1":
        return clean_database(db_path)
    elif choice == "2":
        return create_fresh_database(db_path)
    else:
        print("Cleanup cancelled")
        return False

if __name__ == "__main__":
    success = main()
    exit(0 if success else 1)