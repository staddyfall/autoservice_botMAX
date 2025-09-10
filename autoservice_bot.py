from aiogram.types import Message, CallbackQuery
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
# autoservice_bot10.py
# Monolithic autoservice bot (aiogram v3.7+) with:
# - .env config
# - phone normalization
# - free-slots search (duration-aware)
# - ICS generation
# - reminders dedupe
# - gentle broadcast
# - AI helper (optional)
# - safe edit_text fallbacks
# - REPAIR: repair_status + total_cost + client notify on done
# - PARTS: status + admin_reply + admin list/control
# - FIXES: DefaultBotProperties(parse_mode), async safe_cb_answer + await, UTC datetimes, network timeout

import os
from dotenv import load_dotenv
import logging
from contextlib import contextmanager
import sqlite3
import asyncio
from datetime import datetime, timedelta, time as dtime, timezone
from zoneinfo import ZoneInfo
from aiogram import Bot, Dispatcher, Router, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton, ForceReply, ReplyKeyboardMarkup, KeyboardButton
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.default import DefaultBotProperties
from aiogram.utils.keyboard import InlineKeyboardBuilder
from contextlib import suppress
from aiogram.types import FSInputFile
from aiogram.exceptions import TelegramBadRequest
import httpx
import phonenumbers
import gspread
from google.oauth2.service_account import Credentials
import json
import tempfile
from typing import Optional, Dict, Any, List

# Путь к базе данных
DB_PATH = os.getenv("DB_PATH", "autoservice_bot.db")

# Функция для подключения к базе данных SQLite
@contextmanager
def db_connection():
    """Контекстный менеджер для работы с базой данных SQLite."""
    conn = sqlite3.connect(DB_PATH)  # Подключаемся к базе данных
    try:
        yield conn.cursor()  # Возвращаем курсор для выполнения запросов
        conn.commit()         # Если ошибок не было, фиксируем изменения
    except Exception as e:
        logger.error(f"Ошибка при работе с БД: {e}", exc_info=True)
        conn.rollback()      # В случае ошибки откатываем изменения
    finally:
        conn.close()         # Закрываем соединение

# Функция для получения записей из базы данных
def _admin_fetch_bookings(date_from: datetime, days: int = 7):
    end = (date_from.date() + timedelta(days=days))  # Расчет конечной даты
    with db_connection() as cur:  # Используем контекстный менеджер для работы с БД
        cur.execute(
            """
            SELECT
                id, date, time, name, phone, car,
                service_type, comment,
                COALESCE(duration_min,60) as duration_min,
                status, tg_user_id, repair_status, total_cost,
                vin, mileage
            FROM bookings
            WHERE date >= ? AND date < ?
            ORDER BY date, time
            """,
            (date_from.date().isoformat(), end.isoformat()),  # Параметры для запроса
        )
        rows = cur.fetchall()  # Получаем все записи
    return rows  # Возвращаем результаты

# Database calls moved to proper handlers - removed unsafe import-time execution

# Загружаем .env и переопределяем системные переменные
DOTENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(DOTENV_PATH, override=True)

# Setup secure logging
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
# Removed sensitive debug logging for security

# Чтение переменных из .env
GS_ENABLED = os.getenv("GS_ENABLED", "0") in {"1", "true", "True", "yes", "YES"}
GS_SPREADSHEET_ID = os.getenv("GS_SPREADSHEET_ID", "")
GS_BOOKINGS_SHEET = os.getenv("GS_BOOKINGS_SHEET", "Bookings")
GS_PARTS_SHEET = os.getenv("GS_PARTS_SHEET", "Parts")
GS_CREDS_PATH = os.getenv("GS_CREDS_PATH", "")
GS_CREDS_JSON = os.getenv("GS_CREDS_JSON", "")

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN or ":" not in BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set or invalid")

_ADMIN_IDS_RAW = os.getenv("ADMIN_CHAT_IDS", "").strip()
ADMIN_CHAT_IDS = [int(x) for x in _ADMIN_IDS_RAW.split(",") if x.strip().isdigit()]

DB_PATH = os.getenv("DB_PATH", "autoservice_bot.db")
PARSE_MODE = ParseMode.HTML

# Часы работы
WORK_START = dtime(9, 0)
WORK_END = dtime(19, 0)
STEP_MIN = 60
SEARCH_DAYS = 14
DEFAULT_DURATION_MIN = 60

PHONE_NUMBER = os.getenv("PHONE_NUMBER", "+7 903 634 3550")
MAP_URL = os.getenv("MAP_URL", "https://yandex.ru/maps/7/kostroma/house/galichskaya_ulitsa_138a/YEkYfw5pQEIFQFttfXt2dXlmYg==/?ll=40.999972%2C57.774557&z=17.1")
ADDRESS = os.getenv("ADDRESS", "ул. Галичская, 138А")

AI_ENABLED = os.getenv("AI_ENABLED", "1") not in {"0", "false", "False"}
AI_API_KEY = os.getenv("OPENAI_API_KEY", "")
AI_MODEL = os.getenv("AI_MODEL", "gpt-4o-mini")
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://api.openai.com/v1")

REMIND_OFFSETS_HOURS = (24, 2)

# Time slots for booking
TIME_SLOTS = ["09:00", "10:00", "11:00", "12:00", "13:00", "14:00", "15:00", "16:00", "17:00", "18:00"]

# Helper function to check if user is admin
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_CHAT_IDS

# Input sanitization function
def sanitize_input(text: str, max_length: int) -> str:
    """Sanitize user input to prevent issues."""
    if not text:
        return ""
    return text.strip()[:max_length]

# Локальная часовая зона
LOCAL_TZ_NAME = os.getenv('LOCAL_TZ', 'Europe/Moscow')
LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)

# Установка клиента для работы с Google Sheets
_gs_client = None
_gs_err_logged = False

def _gs_get_client():
    """
    Возвращает gspread-клиент, поддерживает два способа авторизации:
    - GS_CREDS_PATH: путь к файлу service_account.json
    - GS_CREDS_JSON: ключ в строке (одна строка, \\n в private_key)
    """
    global _gs_client, _gs_err_logged

    # Если не включена поддержка Google Sheets или не задан spreadsheet ID, возвращаем None
    if not GS_ENABLED or not GS_SPREADSHEET_ID:
        return None

    # Проверяем, что задан либо путь к ключу, либо сам ключ в JSON
    if not (GS_CREDS_PATH or GS_CREDS_JSON):
        return None

    if _gs_client is not None:
        return _gs_client

    try:
        # Используем gspread для авторизации через Google API
        if GS_CREDS_PATH:
            cred_path = GS_CREDS_PATH
            if not os.path.isabs(cred_path):
                cred_path = os.path.join(os.path.dirname(__file__), cred_path)

            with open(cred_path, "r", encoding="utf-8") as f:
                info = json.load(f)
        else:
            info = json.loads(GS_CREDS_JSON)

        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_info(info, scopes=scopes)
        _gs_client = gspread.authorize(creds)
        return _gs_client

    except Exception as e:
        if not _gs_err_logged:
            logger.error(f"[GS_INIT_ERROR] {e}")
            _gs_err_logged = True
        return None

async def gs_append_row(sheet_name: str, row: list[str]):
    client = _gs_get_client()
    if not client:
        return

    def _append():
        try:
            sh = client.open_by_key(GS_SPREADSHEET_ID)
            try:
                ws = sh.worksheet(sheet_name)
            except Exception:
                ws = sh.add_worksheet(title=sheet_name, rows=1000, cols=30)
            ws.append_row(row, value_input_option="USER_ENTERED")
        except Exception as e:
            logger.error(f"[GS_APPEND_ERROR] {e}")

    try:
        await asyncio.to_thread(_append)
    except Exception as e:
        logger.error(f"[GS_THREAD_ERROR] {e}")

# Removed duplicate db_connection function - using the secure version below

# Подключение и отправка сообщений с Telegram Bot
async def safe_edit_reply_markup(message, reply_markup):
    with suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=reply_markup)

async def safe_edit_text(message, text, reply_markup=None):
    with suppress(TelegramBadRequest):
        await message.edit_text(text, reply_markup=reply_markup)

# Функция для уведомлений клиента
async def notify_client(bot: Bot, user_id: int, text: str):
    """Safe notify with sticky main menu keyboard."""
    try:
        await bot.send_message(user_id, text, reply_markup=main_reply_kb)
    except Exception as e:
        logger.error(f"[CLIENT_NOTIFY_ERROR] User ID {user_id}: {e}")

async def prompt_client_reply(bot: Bot, user_id: int, placeholder: str = "Напишите ваш вопрос…"):
    """Send ForceReply to encourage client to reply right here, so our relay catches it."""
    try:
        await bot.send_message(user_id, "✍️ Можете ответить прямо в этот чат — мы увидим и ответим.", reply_markup=ForceReply(selective=True, input_field_placeholder=placeholder))
    except Exception as e:
        logger.error(f"[PROMPT_CLIENT_REPLY_ERROR] User ID {user_id}: {e}")

def compose_client_booking_line(b: dict) -> str:
    """Return compact line describing booking for client."""
    try:
        when = f"{fmt_date_ru(b['date'])} в {str(b.get('time',''))[:5]}"
    except Exception:
        when = f"{b.get('date','?')} {str(b.get('time',''))[:5]}"
    service = (b.get('service_type') or 'услуга').strip()
    car = (b.get('car') or '').strip()
    vin = (b.get('vin') or '').strip()
    car_part = car if car else "автомобиль"
    if vin:
        vin_tail = vin[-4:]
        car_part = f"{car_part} • VIN *{vin_tail}"
    return f"{service} — {when} — {car_part}"

async def notify_client_booking(bot: Bot, b: dict, head: str):
    """Notify client with standard booking header + compact booking line and sticky menu."""
    try:
        line = compose_client_booking_line(b)
        text = f"{head}\n\n{line}"
        await bot.send_message(b['tg_user_id'], text, reply_markup=main_reply_kb, parse_mode='Markdown')
    except Exception as e:
        logger.error(f"[CLIENT_NOTIFY_BOOKING_ERROR] User ID {b.get('tg_user_id')}: {e}")

# Проверка часового пояса
def ensure_tz(dt: datetime, tz: ZoneInfo) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)

# Убедись, что в .env есть следующие параметры:
# BOT_TOKEN=your_bot_token_here
# ADMIN_CHAT_IDS=your_admin_chat_ids_here
# DB_PATH=autoservice_bot.db

# =========================
# DB
# =========================
import sqlite3
from contextlib import contextmanager

# =========================
# SECURE DATABASE CONNECTION 
# =========================

def db_connect() -> sqlite3.Connection:
    """
    Secure database connection with proper configuration.
    """
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")  # Enable foreign key constraints
    conn.execute("PRAGMA journal_mode = WAL")  # Better concurrency
    return conn

@contextmanager
def db_connection():
    """
    Secure database context manager with proper error handling.
    """
    conn = db_connect()
    try:
        cur = conn.cursor()
        yield cur
        conn.commit()
    except sqlite3.Error as e:
        logger.error(f"Database error: {e}", exc_info=True)
        conn.rollback()
        raise
    except Exception as e:
        logger.error(f"Unexpected database error: {e}", exc_info=True)
        conn.rollback()
        raise
    finally:
        conn.close()

def add_user_history(
    tg_user_id: int,
    event_type: str,
    *,
    booking_id: int | None = None,
    description: str | None = None,
    car: str | None = None,
    vin: str | None = None,
    mileage: str | None = None,
    total_cost: int | None = None,
):
    """
    Сохраняем событие в историю клиента.
    event_type: booking_new|booking_approved|booking_moved|booking_canceled|booking_done|parts_requested|parts_status|parts_reply...
    """
    try:
        with db_connection() as cur:
            # Check which columns exist in user_history table
            cur.execute("PRAGMA table_info(user_history)")
            columns = [row[1] for row in cur.fetchall()]
            
            # If event_type column doesn't exist, skip this operation
            if 'event_type' not in columns:
                logger.warning("user_history table missing event_type column, skipping history entry")
                return
            
            if 'event_at' in columns:
                # Use new schema with event_at
                cur.execute(
                    """
                    INSERT INTO user_history(
                        tg_user_id, event_at, event_type, booking_id, description, car, vin, mileage, total_cost
                    ) VALUES(
                        ?, datetime('now'), ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (tg_user_id, event_type, booking_id, description, car, vin, mileage, total_cost),
                )
            elif 'created_at' in columns:
                # Use old schema with created_at
                cur.execute(
                    """
                    INSERT INTO user_history(
                        tg_user_id, created_at, event_type, booking_id, description, car, vin, mileage, total_cost
                    ) VALUES(
                        ?, datetime('now'), ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (tg_user_id, event_type, booking_id, description, car, vin, mileage, total_cost),
                )
            else:
                # Minimal schema - only add what's available
                available_cols = ['tg_user_id', 'event_type']
                values = [tg_user_id, event_type]
                
                if 'booking_id' in columns and booking_id:
                    available_cols.append('booking_id')
                    values.append(booking_id)
                if 'description' in columns and description:
                    available_cols.append('description')
                    values.append(description)
                if 'car' in columns and car:
                    available_cols.append('car')
                    values.append(car)
                if 'vin' in columns and vin:
                    available_cols.append('vin')
                    values.append(vin)
                if 'mileage' in columns and mileage:
                    available_cols.append('mileage')
                    values.append(mileage)
                if 'total_cost' in columns and total_cost:
                    available_cols.append('total_cost')
                    values.append(total_cost)
                    
                col_str = ', '.join(available_cols)
                val_str = ', '.join(['?' for _ in available_cols])
                
                cur.execute(f"INSERT INTO user_history({col_str}) VALUES({val_str})", values)
                
    except Exception as e:
        logger.error(f"Failed to add user history: {e}")
        pass

def fetch_user_history(tg_user_id: int, limit: int = 20):
    """
    Возвращает последние события истории клиента.
    """
    try:
        with db_connection() as cur:
            # Check which columns exist in user_history table
            cur.execute("PRAGMA table_info(user_history)")
            columns = [row[1] for row in cur.fetchall()]
            
            # If event_type column doesn't exist, return empty list
            if 'event_type' not in columns:
                logger.warning("user_history table missing event_type column, returning empty history")
                return []
            
            # Try with 'event_at' column first
            if 'event_at' in columns:
                cur.execute(
                    """
                    SELECT event_at, event_type, booking_id, description, car, vin, mileage, total_cost
                    FROM user_history
                    WHERE tg_user_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (tg_user_id, limit),
                )
                return cur.fetchall()
            elif 'created_at' in columns:
                # Use old schema fallback
                cur.execute(
                    """
                    SELECT created_at, event_type, booking_id, description, car, vin, mileage, total_cost
                    FROM user_history
                    WHERE tg_user_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (tg_user_id, limit),
                )
                return cur.fetchall()
            else:
                # Fallback to minimal query with available columns
                available_cols = ['event_type', 'event_type as timestamp']
                
                if 'booking_id' in columns:
                    available_cols.append('booking_id')
                else:
                    available_cols.append('NULL as booking_id')
                    
                if 'description' in columns:
                    available_cols.append('description')
                else:
                    available_cols.append('NULL as description')
                    
                # Add remaining columns with NULL fallbacks
                for col in ['car', 'vin', 'mileage', 'total_cost']:
                    if col in columns:
                        available_cols.append(col)
                    else:
                        available_cols.append(f'NULL as {col}')
                
                col_str = ', '.join(available_cols)
                cur.execute(
                    f"SELECT {col_str} FROM user_history WHERE tg_user_id = ? ORDER BY id DESC LIMIT ?",
                    (tg_user_id, limit)
                )
                return cur.fetchall()
    except Exception as e:
        logger.error(f"Failed to fetch user history: {e}")
        return []

def db_init():
    conn = db_connect()
    cur = conn.cursor()

    # --- Основные таблицы с безопасными ограничениями ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            tg_user_id INTEGER NOT NULL,
            name TEXT NOT NULL CHECK(length(name) <= 100),
            phone TEXT NOT NULL CHECK(length(phone) <= 20),
            car TEXT NOT NULL CHECK(length(car) <= 200),
            service_type TEXT NOT NULL CHECK(service_type IN ('Диагностика', 'Ремонт')),
            date TEXT NOT NULL CHECK(date LIKE '____-__-__'),
            time TEXT NOT NULL CHECK(time LIKE '__:__'),
            comment TEXT CHECK(length(comment) <= 1000),
            duration_min INTEGER DEFAULT 60 CHECK(duration_min > 0 AND duration_min <= 480),
            vin TEXT CHECK(length(vin) <= 50),
            mileage TEXT CHECK(length(mileage) <= 20),
            status TEXT DEFAULT 'new' CHECK(status IN ('new', 'approved', 'canceled')),
            repair_status TEXT DEFAULT 'new' CHECK(repair_status IN ('new', 'in_progress', 'done', 'canceled')),
            total_cost INTEGER CHECK(total_cost >= 0)
        )
    """)

    # --- История клиента ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_user_id INTEGER NOT NULL,
            event_at TEXT NOT NULL DEFAULT (datetime('now')),
            event_type TEXT NOT NULL,
            booking_id INTEGER,
            description TEXT,
            car TEXT,
            vin TEXT,
            mileage TEXT,
            total_cost INTEGER
        )
    """)

    # --- Заявки на запчасти ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS parts_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            tg_user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            car TEXT NOT NULL,
            vin TEXT,
            part_category TEXT NOT NULL,
            description TEXT,
            photo_file_id TEXT,
            status TEXT DEFAULT 'new',
            admin_reply TEXT
        )
    """)

    # --- Пользователи (карточка клиента) с ограничениями ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            uid INTEGER PRIMARY KEY,
            name TEXT CHECK(length(name) <= 100),
            phone TEXT CHECK(length(phone) <= 20),
            car TEXT CHECK(length(car) <= 200),
            vin TEXT CHECK(length(vin) <= 50),
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)

    # --- Enhanced reminder system ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS booking_reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id INTEGER NOT NULL,
            reminder_time TEXT NOT NULL,
            reminder_type TEXT NOT NULL CHECK(reminder_type IN ('24h', '2h')),
            status TEXT DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed')),
            sent_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (booking_id) REFERENCES bookings (id)
        )
    """)
    
    # --- Maintenance reminders ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_user_id INTEGER NOT NULL,
            last_service_date TEXT NOT NULL,
            next_reminder_date TEXT NOT NULL,
            status TEXT DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'snoozed', 'completed')),
            reminder_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (tg_user_id) REFERENCES users (uid)
        )
    """)
    
    # --- Client analytics ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS client_analytics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_user_id INTEGER NOT NULL,
            total_visits INTEGER DEFAULT 0,
            total_spent INTEGER DEFAULT 0,
            average_interval_days INTEGER,
            preferred_service_type TEXT,
            last_calculated TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (tg_user_id) REFERENCES users (uid)
        )
    """)
    
    # --- Photo documentation ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_documentation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id INTEGER,
            tg_user_id INTEGER NOT NULL,
            photo_type TEXT NOT NULL CHECK(photo_type IN ('before', 'after', 'damage', 'process', 'parts', 'invoice')),
            file_id TEXT NOT NULL,
            file_unique_id TEXT,
            caption TEXT,
            uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
            uploaded_by INTEGER NOT NULL,
            FOREIGN KEY (booking_id) REFERENCES bookings (id),
            FOREIGN KEY (tg_user_id) REFERENCES users (uid)
        )
    """)
    
    # --- Service documents ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS service_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id INTEGER NOT NULL,
            document_type TEXT NOT NULL CHECK(document_type IN ('service_report', 'warranty', 'invoice', 'estimate', 'checklist')),
            document_name TEXT NOT NULL,
            file_id TEXT,
            file_path TEXT,
            content TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            created_by INTEGER NOT NULL,
            FOREIGN KEY (booking_id) REFERENCES bookings (id)
        )
    """)

    # --- Уведомления (message_id, чтобы потом удалять карточки админа) ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id INTEGER,
            user_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            type TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)

    # --- Лист ожидания (если используете) ---
    cur.execute("""
        CREATE TABLE IF NOT EXISTS waitlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            tg_user_id INTEGER NOT NULL,
            name TEXT,
            phone TEXT,
            car TEXT,
            vin TEXT,
            service_code TEXT,
            preferred_date TEXT,
            status TEXT DEFAULT 'pending'
        )
    """)

    # --- Патчи к bookings: гарантируем колонки, если старые БД ---
    cur.execute("PRAGMA table_info(bookings)")
    bcols = {row[1] for row in cur.fetchall()}
    if "repair_status" not in bcols:
        cur.execute("ALTER TABLE bookings ADD COLUMN repair_status TEXT DEFAULT 'new'")  # new|in_progress|done|canceled
    if "total_cost" not in bcols:
        cur.execute("ALTER TABLE bookings ADD COLUMN total_cost INTEGER")
    
    # --- Патчи к parts_requests: добавляем колонки для цен ---
    cur.execute("PRAGMA table_info(parts_requests)")
    pcols = {row[1] for row in cur.fetchall()}
    if "quoted_price" not in pcols:
        cur.execute("ALTER TABLE parts_requests ADD COLUMN quoted_price INTEGER")  # quoted price for parts
    if "final_price" not in pcols:
        cur.execute("ALTER TABLE parts_requests ADD COLUMN final_price INTEGER")  # final payment amount
    
    # --- Патчи к user_history: гарантируем наличие нужных колонок ---
    cur.execute("PRAGMA table_info(user_history)")
    hcols = {row[1] for row in cur.fetchall()}
    
    # Add missing columns for user history tracking
    if "event_type" not in hcols:
        cur.execute("ALTER TABLE user_history ADD COLUMN event_type TEXT")  # event type for history tracking
    if "event_at" not in hcols:
        cur.execute("ALTER TABLE user_history ADD COLUMN event_at TEXT")  # timestamp for events
    if "booking_id" not in hcols:
        cur.execute("ALTER TABLE user_history ADD COLUMN booking_id INTEGER")  # related booking ID
    if "description" not in hcols:
        cur.execute("ALTER TABLE user_history ADD COLUMN description TEXT")  # event description
    if "total_cost" not in hcols:
        cur.execute("ALTER TABLE user_history ADD COLUMN total_cost INTEGER")  # cost information
    
    # --- Производительность: создаём индексы ---
    performance_indexes = [
        "CREATE INDEX IF NOT EXISTS idx_bookings_date ON bookings(date)",
        "CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings(tg_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_bookings_status ON bookings(status)",
        "CREATE INDEX IF NOT EXISTS idx_bookings_repair_status ON bookings(repair_status)",
        "CREATE INDEX IF NOT EXISTS idx_parts_user ON parts_requests(tg_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_parts_status ON parts_requests(status)",
        "CREATE INDEX IF NOT EXISTS idx_history_user ON user_history(tg_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_reminders_booking ON reminders_sent(booking_id)",
        "CREATE INDEX IF NOT EXISTS idx_photo_doc_booking ON photo_documentation(booking_id)",
        "CREATE INDEX IF NOT EXISTS idx_photo_doc_user ON photo_documentation(tg_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_photo_doc_type ON photo_documentation(photo_type)",
        "CREATE INDEX IF NOT EXISTS idx_service_docs_booking ON service_documents(booking_id)",
        "CREATE INDEX IF NOT EXISTS idx_booking_reminders_booking ON booking_reminders(booking_id)",
        "CREATE INDEX IF NOT EXISTS idx_booking_reminders_time ON booking_reminders(reminder_time)",
        "CREATE INDEX IF NOT EXISTS idx_maintenance_reminders_user ON maintenance_reminders(tg_user_id)"
    ]
    
    for index_sql in performance_indexes:
        try:
            cur.execute(index_sql)
        except Exception as e:
            logger.warning(f"Index creation failed: {e}")

    conn.commit()
    conn.close()

def ensure_user(uid: int):
    conn = db_connect(); cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO users(uid) VALUES(?)", (uid,))
    conn.commit(); conn.close()

def get_user_profile(uid: int) -> dict:
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT name, phone, car, vin FROM users WHERE uid=?", (uid,))
    row = cur.fetchone(); conn.close()
    if row:
        return {"name": row["name"], "phone": row["phone"], "car": row["car"], "vin": row["vin"]}
    return {"name": None, "phone": None, "car": None, "vin": None}

def set_user_name(uid: int, name: str):
    """Securely update user name."""
    name = sanitize_input(name, 100)  # Limit name length
    conn = db_connect(); cur = conn.cursor()
    try:
        cur.execute("INSERT OR IGNORE INTO users(uid) VALUES(?)", (uid,))
        # Try to update with updated_at, fallback to without it
        try:
            cur.execute("UPDATE users SET name=?, updated_at=datetime('now') WHERE uid=?", (name, uid))
        except sqlite3.OperationalError as e:
            if "no such column: updated_at" in str(e):
                cur.execute("UPDATE users SET name=? WHERE uid=?", (name, uid))
            else:
                raise
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to set user name: {e}")
        conn.rollback()
    finally:
        conn.close()

def set_user_phone(uid: int, phone: str):
    """Securely update user phone."""
    phone = sanitize_input(phone, 20)  # Limit phone length
    conn = db_connect(); cur = conn.cursor()
    try:
        cur.execute("INSERT OR IGNORE INTO users(uid) VALUES(?)", (uid,))
        # Try to update with updated_at, fallback to without it
        try:
            cur.execute("UPDATE users SET phone=?, updated_at=datetime('now') WHERE uid=?", (phone, uid))
        except sqlite3.OperationalError as e:
            if "no such column: updated_at" in str(e):
                cur.execute("UPDATE users SET phone=? WHERE uid=?", (phone, uid))
            else:
                raise
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to set user phone: {e}")
        conn.rollback()
    finally:
        conn.close()

def set_user_car(uid: int, car: str):
    """Securely update user car."""
    car = sanitize_input(car, 200)  # Limit car length
    conn = db_connect(); cur = conn.cursor()
    try:
        cur.execute("INSERT OR IGNORE INTO users(uid) VALUES(?)", (uid,))
        # Try to update with updated_at, fallback to without it
        try:
            cur.execute("UPDATE users SET car=?, updated_at=datetime('now') WHERE uid=?", (car, uid))
        except sqlite3.OperationalError as e:
            if "no such column: updated_at" in str(e):
                cur.execute("UPDATE users SET car=? WHERE uid=?", (car, uid))
            else:
                raise
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to set user car: {e}")
        conn.rollback()
    finally:
        conn.close()

def set_user_vin(uid: int, vin: Optional[str]):
    """Securely update user VIN."""
    if vin:
        vin = sanitize_input(vin, 50)  # Limit VIN length
    conn = db_connect(); cur = conn.cursor()
    try:
        cur.execute("INSERT OR IGNORE INTO users(uid) VALUES(?)", (uid,))
        # Try to update with updated_at, fallback to without it
        try:
            cur.execute("UPDATE users SET vin=?, updated_at=datetime('now') WHERE uid=?", (vin, uid))
        except sqlite3.OperationalError as e:
            if "no such column: updated_at" in str(e):
                cur.execute("UPDATE users SET vin=? WHERE uid=?", (vin, uid))
            else:
                raise
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to set user VIN: {e}")
        conn.rollback()
    finally:
        conn.close()

def save_notification(*, booking_id: Optional[int], user_id: int, message_id: int, type_: str):
    conn = db_connect(); cur = conn.cursor()
    cur.execute(
        "INSERT INTO notifications (booking_id, user_id, message_id, type, created_at) VALUES (?,?,?,?,?)",
        (booking_id, user_id, message_id, type_, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit(); conn.close()


# =========================
# Helpers / Utils
# =========================
async def safe_cb_answer(cb: CallbackQuery):
    """Safely answer callback query; must be awaited in handlers."""
    try:
        await cb.answer()
    except TelegramBadRequest as e:
        s = str(e)
        if "query is too old" in s or "query ID is invalid" in s:
            return
        print(f"[CB.ANSWER ERROR] {e}")
    except Exception as e:
        print(f"[CB.ANSWER UNEXPECTED] {e}")

def human_date(d: datetime) -> str:
    months = ["января","февраля","марта","апреля","мая","июня","июля","августа","сентября","октября","ноября","декабря"]
    return f"{d.day} {months[d.month-1]} {d.year}"

def weekday_ru(d: datetime) -> str:
    return ["Пн","Вт","Ср","Чт","Пт","Сб","Вс"][d.weekday()]


# ===== Pretty badges & dates =====
BOOKING_STATUS_BADGE = {
    "new": "🟡 Новая",
    "approved": "🟢 Подтверждена",
    "": "⚪️",
    None: "⚪️",
}
REPAIR_STATUS_BADGE = {
    "new": "🧰 Не начат",
    "in_progress": "🔧 В работе",
    "done": "🏁 Готово",
    "canceled": "✖️ Отменено",
    None: "—",
}
PARTS_STATUS_BADGE = {
    "new": "🟡 Новая",
    "in_progress": "🔧 В работе",
    "ordered": "🧾 Заказано",
    "quoted": "💰 Предложена цена",
    "approved": "✅ Цена принята",
    "declined": "❌ Цена отклонена",
    "ready": "📦 Готово к выдаче",
    "delivered": "🚚 Выдано",
    "closed": "✅ Закрыта",
    "canceled": "✖️ Отменена",
    None: "—",
}

def fmt_date_ru(date_iso: str) -> str:
    d = datetime.fromisoformat(date_iso)
    return f"{human_date(d)}"

def fmt_time_hhmm(hhmm: str) -> str:
    return (hhmm or '')[:5]

def fmt_dt_ru(iso: str) -> str:
    """ISO string -> '15 августа 2025, 13:24' in LOCAL_TZ."""
    try:
        s = (iso or '').strip().replace('Z', '+00:00')
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_local = dt.astimezone(LOCAL_TZ)
        return f"{human_date(dt_local)}, {dt_local.strftime('%H:%M')}"
    except Exception:
        return iso

def money_rub(v) -> str:
    """
    Красивое форматирование суммы в рублях:
    - 0/None/пусто -> '—'
    - '12000'/'12000.0'/12000 -> '12 000 ₽'
    """
    if v is None:
        return "—"
    try:
        # пробуем превратить в число
        val = float(str(v).replace(" ", "").replace(",", "."))
    except Exception:
        return "—"
    if val == 0:
        return "—"
    # без десятых, с разделителем тысяч пробелами
    return f"{val:,.0f} ₽".replace(",", " ").replace(".","")

def name_or_dash(v):
    return v if (v and str(v).strip()) else "—"

# =========================
# CLIENT HISTORY & ADMIN ENHANCEMENTS
# =========================

class ClientHistoryManager:
    """Manage client history and analytics for admin dashboard."""
    
    @staticmethod
    def get_client_full_history(tg_user_id: int) -> Dict[str, Any]:
        """Get complete client history including all bookings and parts requests."""
        try:
            with db_connection() as cur:
                # Get client profile
                cur.execute("SELECT name, phone, car, vin FROM users WHERE uid=?", (tg_user_id,))
                profile = cur.fetchone()
                
                # Get all bookings
                cur.execute("""
                    SELECT id, created_at, date, time, service_type, status, repair_status, 
                           total_cost, comment, duration_min, mileage
                    FROM bookings WHERE tg_user_id=? ORDER BY created_at DESC
                """, (tg_user_id,))
                bookings = cur.fetchall()
                
                # Get parts requests
                cur.execute("""
                    SELECT id, created_at, part_category, description, status, admin_reply
                    FROM parts_requests WHERE tg_user_id=? ORDER BY created_at DESC
                """, (tg_user_id,))
                parts = cur.fetchall()
                
                # Calculate statistics
                total_visits = len([b for b in bookings if b['status'] in ['approved', 'done']])
                total_spent = sum(b['total_cost'] or 0 for b in bookings if b['total_cost'])
                last_visit = bookings[0]['date'] if bookings else None
                
                return {
                    'profile': dict(profile) if profile else {},
                    'bookings': [dict(b) for b in bookings],
                    'parts_requests': [dict(p) for p in parts],
                    'stats': {
                        'total_visits': total_visits,
                        'total_spent': total_spent,
                        'last_visit': last_visit,
                        'client_since': bookings[-1]['created_at'] if bookings else None
                    }
                }
        except Exception as e:
            logger.error(f"Failed to get client history: {e}")
            return {'profile': {}, 'bookings': [], 'parts_requests': [], 'stats': {}}
    
    @staticmethod
    def get_all_clients_summary() -> List[Dict[str, Any]]:
        """Get summary of all clients for admin dashboard."""
        try:
            with db_connection() as cur:
                cur.execute("""
                    SELECT 
                        u.uid, u.name, u.phone, u.car, u.vin,
                        COUNT(b.id) as total_bookings,
                        SUM(CASE WHEN b.total_cost IS NOT NULL THEN b.total_cost ELSE 0 END) as total_spent,
                        MAX(b.date) as last_visit_date,
                        MAX(b.created_at) as last_booking_created
                    FROM users u
                    LEFT JOIN bookings b ON u.uid = b.tg_user_id
                    WHERE u.name IS NOT NULL
                    GROUP BY u.uid
                    ORDER BY last_booking_created DESC NULLS LAST
                    LIMIT 50
                """)
                return [dict(row) for row in cur.fetchall()]
        except Exception as e:
            logger.error(f"Failed to get clients summary: {e}")
            return []
    
    @staticmethod
    def add_client_event(tg_user_id: int, event_type: str, description: str, **kwargs):
        """Add event to client history with sanitized inputs."""
        try:
            description = sanitize_input(description, 500)
            add_user_history(
                tg_user_id=tg_user_id,
                event_type=event_type,
                description=description,
                **kwargs
            )
        except Exception as e:
            logger.error(f"Failed to add client event: {e}")

# =========================
# ENHANCED NOTIFICATIONS SYSTEM
# =========================

class PhotoDocumentationManager:
    """Manages photo documentation for services."""
    
    PHOTO_TYPES = {
        'before': '📸 До ремонта',
        'after': '✅ После ремонта', 
        'damage': '⚠️ Повреждения',
        'process': '🔧 Процесс работы',
        'parts': '🔩 Запчасти',
        'invoice': '🧾 Документы'
    }
    
    @staticmethod
    def save_photo(booking_id: int, tg_user_id: int, photo_type: str, 
                   file_id: str, file_unique_id: str, caption: str, uploaded_by: int) -> int:
        """Save photo documentation to database."""
        try:
            with db_connection() as cur:
                cur.execute(
                    """
                    INSERT INTO photo_documentation 
                    (booking_id, tg_user_id, photo_type, file_id, file_unique_id, caption, uploaded_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (booking_id, tg_user_id, photo_type, file_id, file_unique_id, caption, uploaded_by)
                )
                photo_id = cur.lastrowid
                
                # Add to client history
                ClientHistoryManager.add_client_event(
                    tg_user_id,
                    'photo_added',
                    f"Photo added: {PhotoDocumentationManager.PHOTO_TYPES.get(photo_type, photo_type)}",
                    booking_id=booking_id
                )
                
                return photo_id
        except Exception as e:
            logger.error(f"Failed to save photo documentation: {e}")
            return 0
    
    @staticmethod
    def get_booking_photos(booking_id: int) -> List[Dict[str, Any]]:
        """Get all photos for a specific booking."""
        try:
            with db_connection() as cur:
                cur.execute(
                    """
                    SELECT id, photo_type, file_id, caption, uploaded_at, uploaded_by
                    FROM photo_documentation 
                    WHERE booking_id = ?
                    ORDER BY uploaded_at
                    """,
                    (booking_id,)
                )
                return [dict(row) for row in cur.fetchall()]
        except Exception as e:
            logger.error(f"Failed to get booking photos: {e}")
            return []
    
    @staticmethod
    def get_client_photos(tg_user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        """Get all photos for a specific client."""
        try:
            with db_connection() as cur:
                cur.execute(
                    """
                    SELECT pd.id, pd.booking_id, pd.photo_type, pd.file_id, pd.caption, 
                           pd.uploaded_at, b.service_type, b.date, b.car
                    FROM photo_documentation pd
                    LEFT JOIN bookings b ON pd.booking_id = b.id
                    WHERE pd.tg_user_id = ?
                    ORDER BY pd.uploaded_at DESC
                    LIMIT ?
                    """,
                    (tg_user_id, limit)
                )
                return [dict(row) for row in cur.fetchall()]
        except Exception as e:
            logger.error(f"Failed to get client photos: {e}")
            return []

class DocumentManager:
    """Manages service documents and reports."""
    
    DOCUMENT_TYPES = {
        'service_report': '📋 Отчет о работах',
        'warranty': '🛡️ Гарантия',
        'invoice': '🧾 Счет',
        'estimate': '💰 Смета',
        'checklist': '✅ Чек-лист'
    }
    
    @staticmethod
    def create_service_report(booking_id: int, created_by: int) -> str:
        """Generate service report for booking."""
        try:
            with db_connection() as cur:
                # Get booking details
                cur.execute(
                    """
                    SELECT b.*, u.name, u.phone 
                    FROM bookings b
                    LEFT JOIN users u ON b.tg_user_id = u.uid
                    WHERE b.id = ?
                    """,
                    (booking_id,)
                )
                booking_row = cur.fetchone()
                
                if not booking_row:
                    return "Запись не найдена"
                
                # Convert Row to dict for easier access
                booking = dict(booking_row)
                
                # Get photos for this booking
                photos = PhotoDocumentationManager.get_booking_photos(booking_id)
                
                # Generate report content
                report_content = f"""
📋 ОТЧЕТ О ВЫПОЛНЕННЫХ РАБОТАХ #{booking_id}

👤 КЛИЕНТ:
Имя: {booking.get('name') or 'Не указано'}
Телефон: {booking.get('phone') or 'Не указан'}

🚗 АВТОМОБИЛЬ:
Марка/модель: {booking.get('car', 'Не указано')}
VIN: {booking.get('vin') or 'Не указан'}
Пробег: {booking.get('mileage') or 'Не указан'} км

🔧 УСЛУГА:
Тип: {booking.get('service_type', 'Не указано')}
Дата: {booking.get('date', 'Не указана')}
Время: {booking.get('time', 'Не указано')}
Длительность: {booking.get('duration_min', 60)} мин

📝 ОПИСАНИЕ РАБОТ:
{booking.get('comment') or 'Стандартные работы по выбранной услуге'}

💰 СТОИМОСТЬ:
{booking.get('total_cost') or 'Не указана'} руб.

📸 ФОТОДОКУМЕНТАЦИЯ:
{len(photos)} фотографий приложено

⏰ ДАТА СОСТАВЛЕНИЯ: {datetime.now(LOCAL_TZ).strftime('%d.%m.%Y %H:%M')}
                """
                
                # Save document to database if table exists
                try:
                    cur.execute(
                        """
                        INSERT INTO service_documents 
                        (booking_id, document_type, document_name, content, created_by)
                        VALUES (?, 'service_report', ?, ?, ?)
                        """,
                        (booking_id, f"Отчет о работах #{booking_id}", report_content, created_by)
                    )
                except Exception:
                    # Table may not exist, skip saving
                    pass
                
                return report_content
                
        except Exception as e:
            logger.error(f"Failed to create service report: {e}")
            return "Ошибка создания отчета"
    
    @staticmethod
    def create_custom_service_report(booking_id: int, repair_works: str, parts_used: str, notes: str, created_by: int) -> str:
        """Generate custom service report with detailed work descriptions."""
        try:
            with db_connection() as cur:
                # Get booking details
                cur.execute(
                    """
                    SELECT b.*, u.name, u.phone 
                    FROM bookings b
                    LEFT JOIN users u ON b.tg_user_id = u.uid
                    WHERE b.id = ?
                    """,
                    (booking_id,)
                )
                booking_row = cur.fetchone()
                
                if not booking_row:
                    return "Запись не найдена"
                
                booking = dict(booking_row)
                photos = PhotoDocumentationManager.get_booking_photos(booking_id)
                
                # Generate enhanced report content
                report_content = f"""
📋 ДЕТАЛЬНЫЙ ОТЧЕТ О ВЫПОЛНЕННЫХ РАБОТАХ #{booking_id}

👤 КЛИЕНТ:
Имя: {booking.get('name') or 'Не указано'}
Телефон: {booking.get('phone') or 'Не указан'}

🚗 АВТОМОБИЛЬ:
Марка/модель: {booking.get('car', 'Не указано')}
VIN: {booking.get('vin') or 'Не указан'}
Пробег: {booking.get('mileage') or 'Не указан'} км

🔧 УСЛУГА:
Тип: {booking.get('service_type', 'Не указано')}
Дата: {booking.get('date', 'Не указана')}
Время: {booking.get('time', 'Не указано')}
Длительность: {booking.get('duration_min', 60)} мин

🛠 ВЫПОЛНЕННЫЕ РАБОТЫ:
{repair_works}

🔧 ИСПОЛЬЗОВАННЫЕ ЗАПЧАСТИ И МАТЕРИАЛЫ:
{parts_used}

📝 ДОПОЛНИТЕЛЬНЫЕ ПРИМЕЧАНИЯ:
{notes}

💰 СТОИМОСТЬ:
{booking.get('total_cost') or 'Не указана'} руб.

📸 ФОТОДОКУМЕНТАЦИЯ:
{len(photos)} фотографий приложено

⏰ ДАТА СОСТАВЛЕНИЯ: {datetime.now(LOCAL_TZ).strftime('%d.%m.%Y %H:%M')}
✍️ СОСТАВИЛ: Администратор
                """
                
                # Save enhanced document to database if table exists
                try:
                    cur.execute(
                        """
                        INSERT INTO service_documents 
                        (booking_id, document_type, document_name, content, created_by)
                        VALUES (?, 'custom_service_report', ?, ?, ?)
                        """,
                        (booking_id, f"Детальный отчет #{booking_id}", report_content, created_by)
                    )
                except Exception:
                    # Table may not exist, skip saving
                    pass
                
                return report_content
                
        except Exception as e:
            logger.error(f"Failed to create custom service report: {e}")
            return "Ошибка создания отчета"
    
    @staticmethod
    def get_booking_documents(booking_id: int) -> List[Dict[str, Any]]:
        """Get all documents for a booking."""
        try:
            with db_connection() as cur:
                cur.execute(
                    """
                    SELECT id, document_type, document_name, created_at, created_by
                    FROM service_documents 
                    WHERE booking_id = ?
                    ORDER BY created_at
                    """,
                    (booking_id,)
                )
                return [dict(row) for row in cur.fetchall()]
        except Exception as e:
            logger.error(f"Failed to get booking documents: {e}")
            return []

class NotificationManager:
    """Manages notifications and reminders."""
    
    MOSCOW_TZ = ZoneInfo('Europe/Moscow')
    
    @staticmethod
    def schedule_booking_reminders(booking_id: int, booking_datetime: datetime):
        """Schedule 24h and 2h reminders for a booking."""
        try:
            # Ensure datetime has timezone
            if booking_datetime.tzinfo is None:
                booking_datetime = booking_datetime.replace(tzinfo=NotificationManager.MOSCOW_TZ)
            else:
                booking_datetime = booking_datetime.astimezone(NotificationManager.MOSCOW_TZ)
            
            # Calculate reminder times
            reminder_24h = booking_datetime - timedelta(hours=24)
            reminder_2h = booking_datetime - timedelta(hours=2)
            
            with db_connection() as cur:
                # Schedule 24h reminder
                cur.execute(
                    """
                    INSERT INTO booking_reminders 
                    (booking_id, reminder_time, reminder_type)
                    VALUES (?, ?, '24h')
                    """,
                    (booking_id, reminder_24h.isoformat())
                )
                
                # Schedule 2h reminder
                cur.execute(
                    """
                    INSERT INTO booking_reminders 
                    (booking_id, reminder_time, reminder_type)
                    VALUES (?, ?, '2h')
                    """,
                    (booking_id, reminder_2h.isoformat())
                )
                
                logger.info(f"Scheduled reminders for booking {booking_id}")
                
        except Exception as e:
            logger.error(f"Failed to schedule reminders for booking {booking_id}: {e}")
    
    @staticmethod
    async def send_maintenance_reminder(bot, client_data: Dict[str, Any]):
        """Send 4-month maintenance reminder to client."""
        try:
            reminder_text = (
                f"🔧 <b>Время для технического обслуживания!</b>\n\n"
                f"Здравствуйте, {client_data.get('name', 'уважаемый клиент')}!\n\n"
                f"🚗 Ваш автомобиль: {client_data.get('car', 'не указан')}\n"
                f"📅 Последнее обслуживание: {fmt_date_ru(client_data['last_visit'])}\n\n"
                f"Рекомендуем провести плановое техническое обслуживание для поддержания "
                f"автомобиля в отличном состоянии.\n\n"
                f"💡 Преимущества регулярного ТО:\n"
                f"• Предотвращение серьезных поломок\n"
                f"• Экономия на ремонте\n"
                f"• Безопасность на дороге\n"
                f"• Сохранение гарантии"
            )
            
            kb = InlineKeyboardBuilder()
            kb.button(text="📝 Записаться на ТО", callback_data=f"maintenance_booking:{client_data['tg_user_id']}")
            kb.button(text="⏰ Напомнить через месяц", callback_data=f"remind_later:{client_data['tg_user_id']}")
            kb.adjust(1)
            
            await bot.send_message(
                client_data['tg_user_id'],
                reminder_text,
                reply_markup=kb.as_markup()
            )
            
            logger.info(f"Sent maintenance reminder to user {client_data['tg_user_id']}")
            
        except Exception as e:
            logger.error(f"Failed to send maintenance reminder: {e}")
    """Enhanced notification system with proper timezone handling."""
    
    MOSCOW_TZ = ZoneInfo('Europe/Moscow')
    
    @staticmethod
    def schedule_booking_reminders(booking_id: int, booking_datetime: datetime):
        """Schedule reminders for a booking with Moscow timezone."""
        try:
            # Ensure booking datetime is in Moscow timezone
            if booking_datetime.tzinfo is None:
                booking_datetime = booking_datetime.replace(tzinfo=NotificationManager.MOSCOW_TZ)
            else:
                booking_datetime = booking_datetime.astimezone(NotificationManager.MOSCOW_TZ)
            
            # Calculate reminder times (24 hours and 2 hours before)
            reminder_24h = booking_datetime - timedelta(hours=24)
            reminder_2h = booking_datetime - timedelta(hours=2)
            
            with db_connection() as cur:
                # Clear existing reminders for this booking
                cur.execute("DELETE FROM reminders_sent WHERE booking_id=?", (booking_id,))
                
                # Add new reminder entries
                cur.execute("""
                    INSERT INTO booking_reminders (booking_id, reminder_time, reminder_type, status)
                    VALUES (?, ?, '24h', 'pending'), (?, ?, '2h', 'pending')
                """, (booking_id, reminder_24h.isoformat(), booking_id, reminder_2h.isoformat()))
                
        except Exception as e:
            logger.error(f"Failed to schedule reminders for booking {booking_id}: {e}")
    
    @staticmethod
    async def send_maintenance_reminder(bot: Bot, client_data: dict):
        """Send 4-month maintenance reminder to client."""
        try:
            reminder_text = (
                f"🔧 Привет, {client_data['name']}!\n\n"
                f"Прошло 4 месяца с вашего последнего визита ({client_data['last_visit']}).\n"
                f"Автомобиль: {client_data['car']}\n\n"
                f"Рекомендуем записаться на техническое обслуживание для поддержания \n"
                f"вашего автомобиля в отличном состоянии."
            )
            
            kb = InlineKeyboardBuilder()
            kb.button(text="📅 Записаться на ТО", callback_data="maintenance_booking")
            kb.button(text="⏰ Напомнить через месяц", callback_data="remind_later")
            kb.adjust(1)
            
            await bot.send_message(
                client_data['tg_user_id'], 
                reminder_text, 
                reply_markup=kb.as_markup()
            )
            
            # Log the reminder
            ClientHistoryManager.add_client_event(
                client_data['tg_user_id'],
                'maintenance_reminder_sent',
                f"4-month maintenance reminder sent for {client_data['car']}"
            )
            
        except Exception as e:
            logger.error(f"Failed to send maintenance reminder: {e}")

# =========================
# GOOGLE SHEETS INTEGRATION ENHANCED
# =========================

class GoogleSheetsSync:
    """Enhanced Google Sheets synchronization."""
    
    @staticmethod
    async def sync_booking_change(booking_id: int, change_type: str, old_data: dict = None, new_data: dict = None):
        """Sync booking changes to Google Sheets."""
        if not GS_ENABLED:
            return
            
        try:
            timestamp = datetime.now(timezone.utc).isoformat()
            
            if change_type == 'reschedule':
                row = [
                    str(booking_id), timestamp, 'RESCHEDULED',
                    f"From {old_data['date']} {old_data['time']} to {new_data['date']} {new_data['time']}",
                    new_data.get('name', ''), new_data.get('phone', ''),
                    new_data.get('car', ''), new_data.get('service_type', '')
                ]
            elif change_type == 'cancel':
                row = [
                    str(booking_id), timestamp, 'CANCELLED',
                    f"Cancelled appointment for {old_data['date']} {old_data['time']}",
                    old_data.get('name', ''), old_data.get('phone', ''),
                    old_data.get('car', ''), old_data.get('service_type', '')
                ]
            else:
                return
            
            await gs_manager.append_row("Booking_Changes", row)
            logger.info(f"Synced booking {change_type} to Google Sheets: {booking_id}")
            
        except Exception as e:
            logger.error(f"Failed to sync booking change to Google Sheets: {e}")

# =========================
# SECURE INPUT SANITIZATION
# =========================

def sanitize_input(text: str, max_length: int = 1000) -> str:
    """Sanitize user input to prevent security issues."""
    if not text:
        return ""
    
    text = text.strip()
    
    # Limit length
    if len(text) > max_length:
        text = text[:max_length]
    
    # Remove control characters except newlines and tabs
    text = ''.join(char for char in text if ord(char) >= 32 or char in '\n\t')
    
    return text

def normalize_phone(raw: str) -> Optional[str]:
    """Safely normalize phone number."""
    if not raw:
        return None
    
    raw = sanitize_input(raw, 20)  # Limit phone length
    
    try:
        num = phonenumbers.parse(raw, "RU")
        if phonenumbers.is_possible_number(num) and phonenumbers.is_valid_number(num):
            return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)
    except Exception as e:
        logger.debug(f"Phone parsing error: {e}")
    
    # Fallback: extract digits
    digits = "".join(ch for ch in raw if ch.isdigit() or ch == "+")
    return digits if any(c.isdigit() for c in digits) and len(digits) >= 10 else None

def is_admin(user_id: int) -> bool:
    """Safely check if user is admin."""
    return user_id in ADMIN_CHAT_IDS

def _dt_from(date_iso: str, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.fromisoformat(date_iso).replace(hour=h, minute=m, second=0, microsecond=0)

def overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    a_start = ensure_tz(a_start, LOCAL_TZ)
    a_end = ensure_tz(a_end, LOCAL_TZ)
    b_start = ensure_tz(b_start, LOCAL_TZ)
    b_end = ensure_tz(b_end, LOCAL_TZ)
    return a_start < b_end and a_end > b_start

def fetch_bookings_between(start: datetime, end: datetime):
    conn = db_connect(); cur = conn.cursor()
    cur.execute(
        """
        SELECT date, time, COALESCE(duration_min, ?) AS duration_min
        FROM bookings
        WHERE date || 'T' || time >= ? AND date || 'T' || time < ?
        ORDER BY date, time
        """,
        (DEFAULT_DURATION_MIN, start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes")),
    )
    rows = cur.fetchall(); conn.close()
    result = []
    for r in rows:
        s = _dt_from(r["date"], r["time"])
        result.append((s, r["duration_min"]))
    return result

async def find_next_free_slots(now: datetime, duration_min: int, limit: int = 8):
    now = ensure_tz(now, LOCAL_TZ)
    slots = []
    search_end = now + timedelta(days=SEARCH_DAYS)
    existing = fetch_bookings_between(now - timedelta(days=1), search_end)
    existing_intervals = []
    for s, dur in existing:
        s = ensure_tz(s, LOCAL_TZ)
        existing_intervals.append((s, s + timedelta(minutes=int(dur))))
    minute_mod = (now.minute // STEP_MIN) * STEP_MIN
    cursor = now.replace(minute=minute_mod, second=0, microsecond=0)
    if cursor < now:
        cursor += timedelta(minutes=STEP_MIN)
    while cursor < search_end and len(slots) < limit:
        if not (WORK_START <= cursor.time() < WORK_END):
            cursor = (cursor + timedelta(days=1)).replace(hour=WORK_START.hour, minute=WORK_START.minute, second=0, microsecond=0)
            continue
        candidate_start = cursor
        candidate_end = candidate_start + timedelta(minutes=duration_min)
        if candidate_end.time() > WORK_END:
            cursor = (cursor + timedelta(days=1)).replace(hour=WORK_START.hour, minute=WORK_START.minute, second=0, microsecond=0)
            continue
        conflict = any(overlaps(candidate_start, candidate_end, s, e) for s, e in existing_intervals)
        if not conflict:
            slots.append(candidate_start)
        cursor += timedelta(minutes=STEP_MIN)
    return slots

def generate_ics_file(booking: dict) -> str:
    start_dt = _dt_from(booking["date"], booking["time"])
    dur = int(booking.get("duration_min") or 60)
    end_dt = start_dt + timedelta(minutes=dur)
    dtstart = start_dt.strftime("%Y%m%dT%H%M%S")
    dtend = end_dt.strftime("%Y%m%dT%H%M%S")
    uid = f"autoservice-{booking['id']}@local"
    body = f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//AutoService//Booking//RU
BEGIN:VEVENT
UID:{uid}
DTSTAMP:{datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")}
DTSTART:{dtstart}
DTEND:{dtend}
SUMMARY:Визит в автосервис — {booking['service_type']}
DESCRIPTION:Адрес: {ADDRESS}\nТелефон: {PHONE_NUMBER}
LOCATION:{ADDRESS}
END:VEVENT
END:VCALENDAR
"""
    tmp = tempfile.NamedTemporaryFile(suffix=".ics", delete=False)
    with open(tmp.name, "w", encoding="utf-8") as f:
        f.write(body)
    return tmp.name


# =========================
# Static models/texts
# =========================
SERVICE_TYPES = [
    ("diag", "Диагностика"),
    ("repair", "Ремонт"),
]
SERVICE_DURATIONS = {"diag": 60, "repair": 120}
TIME_SLOTS = ["09:00","10:00","11:00","12:00","13:00","14:00","15:00","16:00","17:00"]

def services_info_text() -> str:
    return (
        "Выберите тип услуги:\n"
        "• <b>Диагностика</b> — комплексная проверка узлов и систем (от 1 часа)\n"
        "• <b>Ремонт</b> — ремонт по согласованной смете (от 2 часов)"
    )


# =========================
# Keyboards
# =========================
def main_menu_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🛠 Записаться на сервис", callback_data="menu_book")
    kb.button(text="🔩 Подбор запчастей", callback_data="menu_parts")
    kb.button(text="ℹ️ Информация", callback_data="menu_info")
    kb.adjust(1)
    return kb.as_markup()

main_reply_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚗 Записаться"), KeyboardButton(text="📦 Запчасти")],
        [KeyboardButton(text="ℹ️ Информация"), KeyboardButton(text="📅 Мои записи")],
        [KeyboardButton(text="🧠 Помощник"), KeyboardButton(text="🖼️ Мои фото")],
        [KeyboardButton(text="📝 Изменить профиль")],
    ],
    resize_keyboard=True,
    is_persistent=True,
    input_field_placeholder="Выберите действие",
)

phone_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📱 Отправить номер", request_contact=True)]],
    resize_keyboard=True,
    one_time_keyboard=True,
)

def info_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📍 Открыть маршрут", url=MAP_URL)],
        [InlineKeyboardButton(text="📞 Показать телефон", callback_data="info:contact")],
        [InlineKeyboardButton(text="↩️ Назад в меню", callback_data="back_to_menu")],
    ])


# ===== Global menu texts used in FSM filters =====
MENU_TEXTS = {"🚗 Записаться","📦 Запчасти","ℹ️ Информация","📅 Мои записи","🧠 Помощник","📝 Изменить профиль","🖼️ Мои фото"}
ADMIN_MENU_TEXTS = {"/admin", "/clients", "/stats", "/health"}

# Global menu handlers will be defined after routers are instantiated
def admin_menu_kb() -> InlineKeyboardMarkup:
    """Enhanced admin menu with organized booking management."""
    kb = InlineKeyboardBuilder()
    
    # Booking management section
    kb.button(text="📅 Предстоящие записи", callback_data="admin_bookings:upcoming")
    kb.button(text="🛠 Записи в работе", callback_data="admin_bookings:in_progress")
    kb.button(text="✅ Выполненные записи", callback_data="admin_bookings:completed")
    kb.button(text="❌ Отмененные записи", callback_data="admin_bookings:cancelled")
    
    # Management tools section
    kb.button(text="📊 Статистика", callback_data="admin_stats")
    kb.button(text="👥 База клиентов", callback_data="admin_clients")
    kb.button(text="📸 Фотодокументация", callback_data="admin_photos")
    kb.button(text="📦 Заявки на запчасти", callback_data="admin_parts_list")
    
    # Communication tools
    kb.button(text="📢 Рассылка сообщений", callback_data="admin_broadcast")
    kb.button(text="📅 Свободные слоты (7 дней)", callback_data="admin_free_slots")
    kb.button(text="🏁 Закрытые запчасти", callback_data="admin_parts_closed")
    
    kb.adjust(2)  # 2 buttons per row
    return kb.as_markup()

def admin_booking_controls_kb(booking_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"adm:approve:{booking_id}"))
    kb.row(InlineKeyboardButton(text="🛠 В работе", callback_data=f"adm:work:{booking_id}"))
    kb.row(InlineKeyboardButton(text="🏁 Завершить (ввести цену)", callback_data=f"adm:done:{booking_id}"))
    kb.row(InlineKeyboardButton(text="🗓 Перенести", callback_data=f"adm:move:{booking_id}"))  # ← добавили
    kb.row(InlineKeyboardButton(text="❌ Отменить", callback_data=f"adm:cancel:{booking_id}"))
    return kb.as_markup()

def admin_booking_full_kb(booking_id: int, user_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    # Управление записью
    builder.row(InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"adm:approve:{booking_id}"))
    builder.row(InlineKeyboardButton(text="🛠 В работе", callback_data=f"adm:work:{booking_id}"))
    builder.row(InlineKeyboardButton(text="🏁 Завершить (ввести цену)", callback_data=f"adm:done:{booking_id}"))
    builder.row(InlineKeyboardButton(text="🗓 Перенести", callback_data=f"adm:move:{booking_id}"))  # ← добавили
    builder.row(InlineKeyboardButton(text="⏱ Продолжительность", callback_data=f"extend_time:{booking_id}"))
    builder.row(InlineKeyboardButton(text="❌ Отменить", callback_data=f"adm:cancel:{booking_id}"))
    # Ответ клиенту
    payload = f"{user_id}:{booking_id}"
    builder.row(InlineKeyboardButton(text="✍️ Ответить клиенту", callback_data=f"adm:rstart:{payload}"))
    return builder.as_markup()

def admin_reply_kb(user_id: int, booking_id: int | None):
    kb = InlineKeyboardBuilder()
    payload = f"{user_id}:{booking_id or 0}"
    kb.row(InlineKeyboardButton(text="✍️ Ответить клиенту", callback_data=f"adm:rstart:{payload}"))
    return kb.as_markup()

def admin_parts_controls_kb(req_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🟡 В работе", callback_data=f"parts:set:{req_id}:in_progress"),
        InlineKeyboardButton(text="🧾 Заказано", callback_data=f"parts:set:{req_id}:ordered"),
    )
    kb.row(
        InlineKeyboardButton(text="💰 Предложить цену", callback_data=f"parts:quote:{req_id}"),
        InlineKeyboardButton(text="📦 Готово к выдаче", callback_data=f"parts:set:{req_id}:ready"),
    )
    kb.row(
        InlineKeyboardButton(text="🚚 Выдано", callback_data=f"parts:set:{req_id}:delivered"),
        InlineKeyboardButton(text="✅ Закрыть с ценой", callback_data=f"parts:close:{req_id}"),
    )
    kb.row(
        InlineKeyboardButton(text="✖️ Отмена", callback_data=f"parts:set:{req_id}:canceled"),
        InlineKeyboardButton(text="✍️ Ответить клиенту", callback_data=f"parts:reply:{req_id}"),
    )
    return kb.as_markup()


# =========================
# AI helper (optional)
# =========================
async def ai_answer(user_text: str, user_name: Optional[str]) -> Optional[str]:
    if not (AI_ENABLED and AI_API_KEY):
        return None
    system_prompt = (
        "Ты вежливый ассистент автосервиса. Отвечай кратко и по делу.\n"
        "Если вопрос о записи — предложи воспользоваться кнопкой «🚗 Записаться».\n"
        "Не называй цены. Максимум 1–2 уточнения.\n"
    )
    msgs = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"{(user_name or 'Клиент')}: {user_text}"},
    ]
    try:
        async with httpx.AsyncClient(base_url=AI_BASE_URL, timeout=30.0) as client:
            r = await client.post(
                "/chat/completions",
                headers={"Authorization": f"Bearer {AI_API_KEY}"},
                json={"model": AI_MODEL, "messages": msgs, "temperature": 0.4},
            )
            r.raise_for_status()
            data = r.json()
            reply = (data["choices"][0]["message"]["content"] or "").strip()
            print("[AI_REQ]", user_name, user_text)
            print("[AI_RESP]", reply[:200])
            return reply
    except Exception as e:
        print("[AI_ERROR]", e)
        return None


# =========================
# Routers
# =========================
router_base = Router()
router_booking = Router()
router_parts = Router()
router_admin = Router()
router_misc = Router()


@router_base.message(CommandStart())
async def start(message: Message):
    await message.answer("Привет! Я бот автосервиса. Выберите действие ниже 👇", reply_markup=main_reply_kb)

@router_base.message(Command("help"))
async def help_cmd(message: Message):
    await message.answer(
        "Доступные команды:\n"
        "/start — главное меню\n"
        "/info — информация и маршрут\n"
        "/admin — админ-панель (для админов)\n"
    )

INFO_TEXT = (
    f"Наш адрес: {ADDRESS}.\n"
    "Часы работы: 9:00–19:00 без выходных.\n"
    f"Телефон: {PHONE_NUMBER}\n\n"
    "Откройте маршрут или нажмите кнопку, чтобы получить контакт."
)

@router_base.message(Command("info"))
async def info_cmd(m: Message):
    await m.answer(INFO_TEXT, reply_markup=info_kb())

@router_base.message(F.text == "ℹ️ Информация")
async def info_from_text(m: Message):
    await m.answer(INFO_TEXT, reply_markup=info_kb())

# =========================
# GLOBAL MENU INTERCEPTORS - Handle menu buttons from any FSM state
# =========================

# Global menu handlers that work regardless of FSM state
@router_base.message(F.text.in_(MENU_TEXTS))
async def handle_menu_buttons_global(message: Message, state: FSMContext):
    """Handle menu buttons from any FSM state - allows users to navigate freely."""
    menu_text = message.text
    
    # Clear any active state when user chooses new menu option
    await state.clear()
    
    # Route to appropriate handlers
    if menu_text == "🚗 Записаться":
        return await go_book_from_text(message, state)
    elif menu_text == "📦 Запчасти":
        return await go_parts_from_text(message, state) 
    elif menu_text == "ℹ️ Информация":
        return await info_from_text(message)
    elif menu_text == "📅 Мои записи":
        return await my_bookings(message)
    elif menu_text == "🧠 Помощник":
        return await ai_start(message, state)
    elif menu_text == "📝 Изменить профиль":
        return await profile_start(message, state)
    elif menu_text == "🖼️ Мои фото":
        return await view_client_photos(message)

# Admin menu interceptor
@router_admin.message(F.text.in_(ADMIN_MENU_TEXTS) | F.text.startswith("/"))
async def handle_admin_commands_global(message: Message, state: FSMContext):
    """Handle admin commands from any FSM state."""
    if message.from_user.id not in ADMIN_CHAT_IDS:
        return
    
    # Clear state for admin commands
    await state.clear()
    
    # Route to appropriate admin handlers
    if message.text == "/admin":
        return await admin_cmd(message)
    elif message.text == "/clients":
        return await admin_clients_list(message)
    elif message.text == "/stats":
        return await admin_stats(message)
    elif message.text == "/health":
        # For health check, provide admin info instead of calling external script
        if not is_admin(message.from_user.id):
            return
        await message.answer(
            "🏮 <b>Проверка состояния системы</b>\n\n"
            "ℹ️ Для полной проверки запустите:\n"
            "<code>python health_check.py</code>\n\n"
            "✅ Бот работает нормально"
        )

@router_base.callback_query(F.data == "menu_info")
async def menu_info(cb: CallbackQuery):
    await safe_cb_answer(cb)
    try:
        await cb.message.edit_text(INFO_TEXT, reply_markup=info_kb())
    except Exception:
        await cb.message.answer(INFO_TEXT, reply_markup=info_kb())

@router_base.callback_query(F.data == "info:contact")
async def info_contact(cq: CallbackQuery):
    await safe_cb_answer(cq)
    try:
        await cq.message.bot.send_contact(chat_id=cq.message.chat.id, phone_number=PHONE_NUMBER, first_name="Автосервис")
    except Exception as e:
        print("[INFO_CONTACT_ERROR]", e)
        await cq.message.answer(f"Наш телефон: {PHONE_NUMBER}")

@router_base.callback_query(F.data == "back_to_menu")
async def back_to_menu(cq: CallbackQuery):
    await safe_cb_answer(cq)
    try:
        await cq.message.edit_text("Главное меню:", reply_markup=main_menu_kb())
    except Exception:
        await cq.message.answer("Главное меню:", reply_markup=main_menu_kb())

# =========================
# MAINTENANCE REMINDER HANDLERS
# =========================

@router_base.callback_query(F.data.startswith("maintenance_booking:"))
async def maintenance_booking_start(cb: CallbackQuery, state: FSMContext):
    """Start maintenance booking process."""
    user_id = int(cb.data.split(":")[1])
    
    if cb.from_user.id != user_id:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    
    # Set service type to maintenance and start booking
    await state.update_data(service_type="Техническое обслуживание")
    await state.set_state(BookingFSM.date)
    
    # Check user profile
    user_data = get_user_profile(cb.from_user.id)
    if not all([user_data["name"], user_data["phone"], user_data["car"]]):
        await cb.message.answer(
            "📝 <b>Начинаем запись на ТО</b>\n\n"
            "🔄 Сначала пополним ваш профиль.\n"
            "Введите ваше имя:"
        )
        await state.set_state(BookingFSM.name)
        return
    
    # User profile complete, proceed to date selection
    await cb.message.answer(
        f"📝 <b>Запись на техническое обслуживание</b>\n\n"
        f"👤 {user_data['name']}\n"
        f"🚗 {user_data['car']}\n\n"
        f"📅 Выберите дату:",
        reply_markup=date_kb()
    )

@router_base.callback_query(F.data.startswith("remind_later:"))
async def remind_later(cb: CallbackQuery):
    """Schedule reminder for later."""
    user_id = int(cb.data.split(":")[1])
    
    if cb.from_user.id != user_id:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    
    try:
        # Update maintenance reminder to snoozed
        with db_connection() as cur:
            next_reminder = datetime.now(timezone.utc) + timedelta(days=30)
            
            cur.execute(
                """
                UPDATE maintenance_reminders 
                SET status='snoozed', next_reminder_date=? 
                WHERE tg_user_id=? AND status='pending'
                """,
                (next_reminder.date().isoformat(), user_id)
            )
            
            # If no existing reminder, create new one
            if cur.rowcount == 0:
                cur.execute(
                    """
                    INSERT INTO maintenance_reminders 
                    (tg_user_id, last_service_date, next_reminder_date, status)
                    VALUES (?, ?, ?, 'snoozed')
                    """,
                    (
                        user_id,
                        (datetime.now(timezone.utc) - timedelta(days=120)).date().isoformat(),
                        next_reminder.date().isoformat()
                    )
                )
        
        await cb.message.answer(
            "✅ <b>Напоминание отложено</b>\n\n"
            "📅 Напомним вам о ТО через месяц.\n"
            "Если понадобится помощь раньше - обращайтесь!"
        )
        
    except Exception as e:
        logger.error(f"Failed to snooze maintenance reminder: {e}")
        await cb.message.answer("❌ Ошибка отложения напоминания")



# ----- Profile edit FSM -----
class ProfileFSM(StatesGroup):
    choose = State()
    name = State()
    phone = State()
    car = State()
    vin = State()

def profile_menu_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="Имя", callback_data="prf:name"),
          InlineKeyboardButton(text="Телефон", callback_data="prf:phone"))
    b.row(InlineKeyboardButton(text="Автомобиль", callback_data="prf:car"),
          InlineKeyboardButton(text="VIN", callback_data="prf:vin"))
    b.row(InlineKeyboardButton(text="↩️ Готово", callback_data="back_to_menu"))
    return b.as_markup()

# Removed duplicate handler - using global menu interceptor
# @router_base.message(F.text == "📝 Изменить профиль")
async def profile_start(m: Message, state: FSMContext):
    ensure_user(m.from_user.id)
    prof = get_user_profile(m.from_user.id)
    txt = (
        f"Ваш профиль:\n"
        f"<b>Имя:</b> {name_or_dash(prof.get('name'))}\n"
        f"<b>Телефон:</b> {name_or_dash(prof.get('phone'))}\n"
        f"<b>Автомобиль:</b> {name_or_dash(prof.get('car'))}\n"
        f"<b>VIN:</b> {name_or_dash(prof.get('vin'))}\n\n"
        f"Что хотите изменить?"
    )

    await state.set_state(ProfileFSM.choose)
    await m.answer(txt, reply_markup=profile_menu_kb())

@router_base.callback_query(ProfileFSM.choose, F.data.startswith("prf:"))
async def profile_choose(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    field = cb.data.split(":",1)[1]
    if field == "name":
        await state.set_state(ProfileFSM.name)
        return await cb.message.answer("Введите новое <b>имя</b>:")
    if field == "phone":
        await state.set_state(ProfileFSM.phone)
        return await cb.message.answer("Укажите новый <b>телефон</b> (или нажмите кнопку):", reply_markup=phone_kb)
    if field == "car":
        await state.set_state(ProfileFSM.car)
        return await cb.message.answer("Введите <b>автомобиль</b> (марка, модель, год):")
    if field == "vin":
        await state.set_state(ProfileFSM.vin)
        return await cb.message.answer("Введите <b>VIN</b> (или '-' чтобы очистить):")

@router_base.message(ProfileFSM.name, F.text)
async def profile_set_name(m: Message, state: FSMContext):
    name_input = (m.text or "").strip()
    name = sanitize_input(name_input, 100)  # Secure input
    
    # Validate name
    if not name or name.startswith('/') or len(name) < 2 or len(name) > 100 or '\n' in name:
        return await m.answer("Похоже, это не имя. Введите имя (2–100 символов, без слэшей и переносов).")
    
    try:
        set_user_name(m.from_user.id, name)
        await m.answer("Имя обновлено ✅", reply_markup=main_reply_kb)
        await state.clear()
    except Exception as e:
        logger.error(f"Profile name update error: {e}")
        await m.answer("Произошла ошибка. Попробуйте ещё раз.")

@router_base.message(ProfileFSM.phone, F.contact)
async def profile_set_phone_contact(m: Message, state: FSMContext):
    phone = normalize_phone(getattr(m.contact, "phone_number", ""))
    if not phone:
        return await m.answer("Не удалось распознать номер. Введите вручную или нажмите кнопку ещё раз.", reply_markup=phone_kb)
    set_user_phone(m.from_user.id, phone)
    await m.answer("Телефон обновлён ✅", reply_markup=main_reply_kb)
    await state.clear()

@router_base.message(ProfileFSM.phone, F.text)
async def profile_set_phone_text(m: Message, state: FSMContext):
    phone = normalize_phone(m.text or "")
    if not phone:
        return await m.answer("Похоже, номер некорректный. Нажмите кнопку ниже или введите номер:", reply_markup=phone_kb)
    set_user_phone(m.from_user.id, phone)
    await m.answer("Телефон обновлён ✅", reply_markup=main_reply_kb)
    await state.clear()

@router_base.message(ProfileFSM.car, F.text)
async def profile_set_car(m: Message, state: FSMContext):
    car = (m.text or "").strip()
    if not car or len(car) > 120:
        return await m.answer("Введите автомобиль (марка, модель, год).")
    set_user_car(m.from_user.id, car)
    await m.answer("Автомобиль обновлён ✅", reply_markup=main_reply_kb)
    await state.clear()

@router_base.message(ProfileFSM.vin, F.text)
async def profile_set_vin(m: Message, state: FSMContext):
    vin_txt = (m.text or "").strip()
    vin = None if vin_txt == "-" else vin_txt
    set_user_vin(m.from_user.id, vin)
    await m.answer("VIN обновлён ✅", reply_markup=main_reply_kb)
    await state.clear()

# ----- Booking FSM -----
class BookingFSM(StatesGroup):
    name = State()
    phone = State()
    car = State()
    vin = State()
    mileage = State()
    service_type = State()
    service_code = State()
    duration_min = State()
    choose_flow = State()
    date = State()
    time = State()
    comment = State()

# Admin FSM for repair total cost
class AdminCostFSM(StatesGroup):
    wait_cost = State()

# Admin FSM for reply to client
class AdminReplyFSM(StatesGroup):
    text = State()

# Custom Report Generation FSM
class CustomReportFSM(StatesGroup):
    repair_works = State()
    parts_used = State()
    notes = State()
    confirm = State()

# Duration/Time management states
class DurationStates(StatesGroup):
    waiting_duration = State()

def reuse_profile_kb(flow: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="✅ Да, использовать", callback_data=f"reuse:{flow}:yes"))
    b.row(InlineKeyboardButton(text="❌ Нет, заполню заново", callback_data=f"reuse:{flow}:no"))
    return b.as_markup()

def nearest_slots_kb(slots: list[datetime]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for s in slots:
        label = f"{s:%d.%m} ({weekday_ru(s)}) {s:%H:%M}"
        b.button(text=label, callback_data=f"slot:{int(s.timestamp())}")
    if not slots:
        b.button(text="Нет ближайших слотов", callback_data="noop")
    b.row(InlineKeyboardButton(text="Выбрать по дате", callback_data="flow:by_date"))
    b.adjust(1)
    return b.as_markup()

def time_slots_kb(date_iso: str, service_code: Optional[str] = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT time FROM bookings WHERE date=?", (date_iso,))
    taken = {r[0] for r in cur.fetchall()}
    conn.close()
    for t in TIME_SLOTS:
        if t not in taken:
            kb.button(text=t, callback_data=f"time_{t}")
    if not kb.buttons:
        suffix = service_code or "any"
        kb.button(text="🕒 Записать в лист ожидания на этот день", callback_data=f"wlst:add:{date_iso}:{suffix}")
    kb.adjust(3 if kb.buttons else 1)
    return kb.as_markup()

@router_booking.callback_query(F.data == "menu_book")
async def menu_book(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    await state.clear(); ensure_user(cb.from_user.id)
    prof = get_user_profile(cb.from_user.id)
    saved_name = prof.get("name")
    if saved_name:
        await state.update_data(name=saved_name)
        if prof.get("phone") and prof.get("car"):
            txt = (f"Использовать сохранённые данные?\n\n"
                   f"<b>Имя:</b> {saved_name}\n<b>Телефон:</b> {prof['phone']}\n"
                   f"<b>Авто:</b> {prof['car']}\n<b>VIN:</b> {prof.get('vin') or '—'}")
            await cb.message.edit_text(txt, reply_markup=reuse_profile_kb("book"))
            return
        # имя есть, но профиль неполный → просим телефон
        try:
            await cb.message.edit_text(f"Использую сохранённое имя: <b>{saved_name}</b>.")
        except Exception:
            pass
        await cb.message.answer("Укажите ваш <b>телефон</b> (или нажмите кнопку ниже):", reply_markup=phone_kb)
        await state.set_state(BookingFSM.phone)
    else:
        # имени нет → просим имя
        await cb.message.edit_text("Введите ваше <b>имя</b>:")
        await state.set_state(BookingFSM.name)

# Removed duplicate handler - using global menu interceptor
# @router_booking.message(F.text == "🚗 Записаться")
async def go_book_from_text(m: Message, state: FSMContext):
    await state.clear(); ensure_user(m.from_user.id)
    prof = get_user_profile(m.from_user.id)
    saved_name = prof.get("name")
    if saved_name:
        await state.update_data(name=saved_name)
        if prof.get("phone") and prof.get("car"):
            txt = (f"Использовать сохранённые данные?\n\n"
                   f"<b>Имя:</b> {saved_name}\n<b>Телефон:</b> {prof['phone']}\n"
                   f"<b>Авто:</b> {prof['car']}\n<b>VIN:</b> {prof.get('vin') or '—'}")
            await m.answer(txt, reply_markup=reuse_profile_kb("book")); return
        await m.answer(
            f"Использую сохранённое имя: <b>{saved_name}</b>.\n"
            "Укажите ваш <b>телефон</b> (или нажмите кнопку ниже):",
            reply_markup=phone_kb
        )
        await state.set_state(BookingFSM.phone)
    else:
        await m.answer("Введите, пожалуйста, ваше <b>имя</b>:", reply_markup=main_reply_kb)
        await state.set_state(BookingFSM.name)

@router_booking.callback_query(F.data.in_({"reuse:book:yes","reuse:book:no"}))
async def reuse_book(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    if cb.data.endswith(":no"):
        prof = get_user_profile(cb.from_user.id)
        await state.update_data(name=(prof.get("name") or ""))
        try:
            await cb.message.edit_text("Ок, укажем данные заново.")
        except Exception:
            pass
        await cb.message.answer("Введите, пожалуйста, ваше <b>имя</b>:")
        await state.set_state(BookingFSM.name)
        return
    prof = get_user_profile(cb.from_user.id)
    await state.update_data(
        name=prof.get("name"), phone=prof.get("phone"),
        car=prof.get("car"), vin=prof.get("vin")
    )
    await cb.message.edit_text('Введите пробег (км) (или "-" ):')
    await state.set_state(BookingFSM.mileage)

@router_booking.message(BookingFSM.name)
async def book_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not name or name.startswith('/') or len(name) < 2 or len(name) > 60 or '\n' in name:
        return await message.answer("Похоже, это не имя. Введите имя (2–60 символов, без слэшей и переносов).")
    await state.update_data(name=name)
    set_user_name(message.from_user.id, name)
    await message.answer("Укажите ваш <b>телефон</b> (или нажмите кнопку ниже):", reply_markup=phone_kb)
    await state.set_state(BookingFSM.phone)

@router_booking.message(BookingFSM.phone, F.contact)
async def got_contact(m: Message, state: FSMContext):
    raw = (m.contact.phone_number or "").strip()
    phone = normalize_phone(raw)
    if not phone:
        await m.answer("Не получилось распознать номер из контакта. Введите номер вручную или нажмите кнопку ещё раз.", reply_markup=phone_kb)
        return
    await state.update_data(phone=phone)
    set_user_phone(m.from_user.id, phone)
    await m.answer("Укажите <b>автомобиль</b> (марка, модель, год):", reply_markup=main_reply_kb)
    await state.set_state(BookingFSM.car)

@router_booking.message(BookingFSM.phone, F.text)
async def book_phone_text(message: Message, state: FSMContext):
    phone = normalize_phone(message.text or "")
    if not phone:
        await message.answer("Похоже, номер некорректный. Нажмите кнопку ниже или введите номер:", reply_markup=phone_kb)
        return
    await state.update_data(phone=phone)
    set_user_phone(message.from_user.id, phone)
    await message.answer("Укажите <b>автомобиль</b> (марка, модель, год):", reply_markup=main_reply_kb)
    await state.set_state(BookingFSM.car)

@router_booking.message(BookingFSM.car)
async def book_car(message: Message, state: FSMContext):
    car = (message.text or "").strip()
    await state.update_data(car=car)
    set_user_car(message.from_user.id, car)
    await message.answer('Введите VIN (или "-" , если не знаете):')
    await state.set_state(BookingFSM.vin)

@router_booking.message(BookingFSM.vin)
async def ask_mileage(m: Message, state: FSMContext):
    vin_txt = (m.text or "").strip()
    vin = None if vin_txt == "-" else vin_txt
    await state.update_data(vin=vin)
    set_user_vin(m.from_user.id, vin)
    await m.answer('Введите пробег (км) (или "-" ):')
    await state.set_state(BookingFSM.mileage)

@router_booking.message(BookingFSM.mileage)
async def mileage_done(m: Message, state: FSMContext):
    miles_txt = (m.text or "").strip()
    miles = None if miles_txt == "-" else miles_txt
    await state.update_data(mileage=miles)
    await m.answer(services_info_text())
    kb = InlineKeyboardBuilder()
    for code, title in SERVICE_TYPES:
        kb.button(text=title, callback_data=f"svc_{code}")
    kb.adjust(2)
    await m.answer("Нажмите кнопку ниже:", reply_markup=kb.as_markup())
    await state.set_state(BookingFSM.service_type)

@router_booking.callback_query(BookingFSM.service_type, F.data.startswith("svc_"))
async def book_service_type(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    code = cb.data.split("_", 1)[1]
    title = dict(SERVICE_TYPES).get(code, code)
    duration = SERVICE_DURATIONS.get(code, DEFAULT_DURATION_MIN)
    await state.update_data(service_type=title, service_code=code, duration_min=duration)
    now = datetime.now(timezone.utc)
    slots = await find_next_free_slots(now, duration_min=duration, limit=8)
    try:
        await cb.message.edit_text(f"«{title}». Показываю ближайшие свободные слоты:", reply_markup=nearest_slots_kb(slots))
    except Exception:
        await cb.message.answer(f"«{title}». Показываю ближайшие свободные слоты:", reply_markup=nearest_slots_kb(slots))
    await state.set_state(BookingFSM.choose_flow)

@router_booking.callback_query(BookingFSM.choose_flow, F.data == "flow:by_date")
async def flow_by_date(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    kb = InlineKeyboardBuilder()
    today = datetime.now(timezone.utc).date()
    for i in range(7):
        d = today.fromordinal(today.toordinal() + i)
        kb.button(text=human_date(datetime.combine(d, datetime.min.time())), callback_data=f"date_{d.isoformat()}")
    kb.adjust(1)
    try:
        await cb.message.edit_text("Выберите дату визита:", reply_markup=kb.as_markup())
    except Exception:
        await cb.message.answer("Выберите дату визита:", reply_markup=kb.as_markup())
    await state.set_state(BookingFSM.date)

@router_booking.callback_query(BookingFSM.choose_flow, F.data.startswith("slot:"))
async def flow_pick_nearest_slot(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    ts = int(cb.data.split(":")[1]); d = datetime.fromtimestamp(ts)
    await state.update_data(date=d.date().isoformat(), time=d.strftime("%H:%M"))
    await ask_for_comment(cb.message, state)

@router_booking.callback_query(BookingFSM.date, F.data.startswith("date_"))
async def book_date(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    date_iso = cb.data.split("_", 1)[1]
    await state.update_data(date=date_iso)
    readable = datetime.fromisoformat(date_iso).date()
    code = (await state.get_data()).get("service_code")
    try:
        await cb.message.edit_text(
            f"Дата: <b>{human_date(datetime.combine(readable, datetime.min.time()))}</b>\nВыберите время:",
            reply_markup=time_slots_kb(date_iso, code),
        )
    except Exception:
        await cb.message.answer(
            f"Дата: <b>{human_date(datetime.combine(readable, datetime.min.time()))}</b>\nВыберите время:",
            reply_markup=time_slots_kb(date_iso, code),
        )
    await state.set_state(BookingFSM.time)

@router_booking.callback_query(BookingFSM.time, F.data.startswith("time_"))
async def book_time(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    t = cb.data.split("_", 1)[1]
    await state.update_data(time=t)
    await ask_for_comment(cb.message, state)

async def ask_for_comment(target_message: Message, state: FSMContext):
    data = await state.get_data()
    date_h = human_date(datetime.fromisoformat(data.get('date')))
    text = (
        'Почти готово! Проверьте данные и добавьте комментарий (необязательно).\n\n'
        f'<b>Имя:</b> {data.get("name")}\n'
        f'<b>Телефон:</b> {data.get("phone")}\n'
        f'<b>Автомобиль:</b> {data.get("car")}\n'
        f'<b>Услуга:</b> {data.get("service_type")}\n'
        f'<b>Дата:</b> {date_h}\n'
        f'<b>Время:</b> {data.get("time")}\n\n'
        'Отправьте комментарий одним сообщением или напишите "-" , если без комментария.'
    )
    try:
        await target_message.edit_text(text)
    except Exception:
        await target_message.answer(text)
    await state.set_state(BookingFSM.comment)

@router_booking.message(BookingFSM.comment)
async def book_comment(message: Message, state: FSMContext):
    comment_txt = (message.text or "").strip()
    comment = None if comment_txt == "-" else comment_txt
    data = await state.update_data(comment=comment)

    conn = db_connect(); cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO bookings (created_at, tg_user_id, name, phone, car, service_type, date, time, comment, duration_min, vin, mileage, status, repair_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                datetime.now(timezone.utc).isoformat(),
                message.from_user.id,
                data["name"], data["phone"], data["car"], data["service_type"],
                data["date"], data["time"], data["comment"],
                int(data.get("duration_min", DEFAULT_DURATION_MIN)),
                data.get("vin"), data.get("mileage"), "new", "new"
            ),
        )
        booking_id = cur.lastrowid
        conn.commit()
        
        # Schedule reminders with proper timezone
        booking_datetime = datetime.fromisoformat(f"{data['date']}T{data['time']}")
        NotificationManager.schedule_booking_reminders(booking_id, booking_datetime)
        
        # Add to client history
        ClientHistoryManager.add_client_event(
            message.from_user.id,
            'booking_created',
            f"New booking created: {data['service_type']} on {data['date']} at {data['time']}",
            booking_id=booking_id,
            car=data['car'],
            vin=data.get('vin'),
            mileage=data.get('mileage')
        )
        
    except Exception as e:
        logger.error(f"Booking creation error: {e}")
        conn.rollback()
        await message.answer("❌ Ошибка при создании записи. Попробуйте ещё раз.")
        return
    finally:
        conn.close()

    # Google Sheets log (optional)
    try:
        await gs_append_row(GS_BOOKINGS_SHEET, [
            str(booking_id), datetime.now(timezone.utc).isoformat(),
            data.get("name"), data.get("phone"), data.get("car"),
            data.get("vin") or "—", data.get("mileage") or "—",
            data.get("service_type"), data.get("date"), data.get("time"),
            str(int(data.get("duration_min", 60))), data.get("comment") or "—",
            "new", "new"
        ])
    except Exception:
        pass

    # Формируем текст карточки для администратора с деталями записи
    admin_text = (
        "🔔 Новая запись #{booking_id}\n"
        "Имя: {name}\nТелефон: {phone}\nАвто: {car}\nVIN: {vin}\nПробег: {mileage}\n"
        "Услуга: {service}\nДата/время: {date} {time}\nКомментарий: {comment}\nTG: @{username}"
    ).format(
        booking_id=booking_id, name=data["name"], phone=data["phone"], car=data["car"],
        vin=(data.get("vin") or "—"), mileage=(data.get("mileage") or "—"),
        service=data["service_type"], date=data["date"], time=data["time"],
        comment=(data["comment"] or "—"), username=(message.from_user.username or message.from_user.id),
    )

    from_context_user_id = message.from_user.id  # ID клиента для callback "Ответить"

    # цикл на том же уровне, что и admin_text
    for admin_id in ADMIN_CHAT_IDS:
        try:
            # отправляем карточку администратору с полным набором кнопок
            await message.bot.send_message(
                chat_id=admin_id,
                text=admin_text,
                reply_markup=admin_booking_full_kb(booking_id, from_context_user_id)
            )
        except Exception as e:
            print(f"[ADMIN_NOTIFY_ERROR] chat_id={admin_id}: {e}")

    # это уже вне цикла
    await message.answer(
        "Спасибо! Ваша заявка отправлена администратору на рассмотрение. Мы уведомим вас о результате.",
        reply_markup=main_reply_kb
    )
    
    # Don't send calendar file immediately - only after admin approval
    # The calendar file will be sent when admin approves the booking
    
    await state.clear()

# Robust reuse handlers (support startswith to avoid UI mismatch)
@router_booking.callback_query(F.data.startswith("reuse:book:"))
async def reuse_book_alt(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    if cb.data.endswith(":no"):
        prof = get_user_profile(cb.from_user.id)
        await state.update_data(name=(prof.get("name") or ""))
        try:
            await cb.message.edit_text("Ок, укажем данные заново.")
        except Exception:
            pass
        await cb.message.answer("Введите, пожалуйста, ваше <b>имя</b>:")
        await state.set_state(BookingFSM.name)
        return
    prof = get_user_profile(cb.from_user.id)
    await state.update_data(name=prof.get("name"), phone=prof.get("phone"), car=prof.get("car"), vin=prof.get("vin"))
    await cb.message.edit_text('Введите пробег (км) (или "-" ):')
    await state.set_state(BookingFSM.mileage)

@router_parts.callback_query(F.data.startswith("reuse:parts:"))
async def reuse_parts_alt(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    if cb.data.endswith(":no"):
        prof = get_user_profile(cb.from_user.id)
        await state.update_data(name=(prof.get("name") or ""))
        try:
            await cb.message.edit_text("Ок, укажем данные заново.")
        except Exception:
            pass
        await cb.message.answer("Введите, пожалуйста, ваше <b>имя</b>:")
        await state.set_state(PartsFSM.name)
        return
    prof = get_user_profile(cb.from_user.id)
    await state.update_data(name=prof.get("name"), phone=prof.get("phone"), car=prof.get("car"), vin=prof.get("vin"))
    await cb.message.edit_text('Что нужно подобрать? Укажите <b>категорию</b> (например, тормоза, подвеска, фильтры):')
    await state.set_state(PartsFSM.part_category)
# ----- Parts FSM -----
class PartsFSM(StatesGroup):
    name = State()
    phone = State()
    car = State()
    vin = State()
    part_category = State()
    description = State()
    photo = State()

# Parts admin reply FSM
class PartsReplyFSM(StatesGroup):
    text = State()

# Parts pricing FSM
class PartsQuoteFSM(StatesGroup):
    waiting_price = State()

class PartsPaymentFSM(StatesGroup):
    waiting_amount = State()

class PartsCloseFSM(StatesGroup):
    waiting_final_price = State()

def parts_reuse_profile_kb(flow: str):
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="✅ Да, использовать", callback_data=f"reuse:{flow}:yes"))
    b.row(InlineKeyboardButton(text="❌ Нет, заполню заново", callback_data=f"reuse:{flow}:no"))
    return b.as_markup()

@router_parts.callback_query(F.data == "menu_parts")
async def menu_parts(cb: CallbackQuery, state: FSMContext):
    await state.clear(); ensure_user(cb.from_user.id)
    prof = get_user_profile(cb.from_user.id)
    saved_name = prof.get("name")
    if saved_name and prof.get("phone") and prof.get("car"):
        await state.update_data(name=saved_name)
        txt = (f"Использовать сохранённые данные?\n\n"
               f"<b>Имя:</b> {saved_name}\n<b>Телефон:</b> {prof['phone']}\n"
               f"<b>Авто:</b> {prof['car']}\n<b>VIN:</b> {prof.get('vin') or '—'}")
        await cb.message.edit_text(txt, reply_markup=parts_reuse_profile_kb("parts")); return
    if saved_name:
        await state.update_data(name=saved_name)
        try:
            await cb.message.edit_text("Использую сохранённое имя.")
        except Exception:
            pass
        await cb.message.answer("Введите, пожалуйста, ваше <b>имя</b>:")
        await state.set_state(PartsFSM.name)
    else:
        await cb.message.edit_text("Для заявки на подбор запчастей введите ваше <b>имя</b>:")
        await state.set_state(PartsFSM.name)

@router_parts.callback_query(F.data.in_({"reuse:parts:yes","reuse:parts:no"}))
async def reuse_parts(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    if cb.data.endswith(":no"):
        prof = get_user_profile(cb.from_user.id)
        await state.update_data(name=(prof.get("name") or ""))
        try:
            await cb.message.edit_text("Ок, укажем данные заново.")
        except Exception:
            pass
        await cb.message.answer("Введите, пожалуйста, ваше <b>имя</b>:")
        await state.set_state(PartsFSM.name)
        return
    prof = get_user_profile(cb.from_user.id)
    await state.update_data(
        name=prof.get("name"), phone=prof.get("phone"),
        car=prof.get("car"), vin=prof.get("vin")
    )
    await cb.message.edit_text('Что нужно подобрать? Укажите <b>категорию</b> (например, тормоза, подвеска, фильтры):')
    await state.set_state(PartsFSM.part_category)

# Removed duplicate handler - using global menu interceptor
# @router_parts.message(F.text == "📦 Запчасти")
async def go_parts_from_text(m: Message, state: FSMContext):
    await state.clear(); ensure_user(m.from_user.id)
    prof = get_user_profile(m.from_user.id)
    saved_name = prof.get("name")
    if saved_name and prof.get("phone") and prof.get("car"):
        await state.update_data(name=saved_name)
        txt = (f"Использовать сохранённые данные?\n\n"
               f"<b>Имя:</b> {saved_name}\n<b>Телефон:</b> {prof['phone']}\n"
               f"<b>Авто:</b> {prof['car']}\n<b>VIN:</b> {prof.get('vin') or '—'}")
        await m.answer(txt, reply_markup=parts_reuse_profile_kb("parts")); return
    if saved_name:
        await state.update_data(name=saved_name)
        await m.answer("Укажите ваш <b>телефон</b> (или нажмите кнопку ниже):", reply_markup=phone_kb)
        await state.set_state(PartsFSM.phone)
    else:
        await m.answer("Для заявки на подбор запчастей введите ваше <b>имя</b>:", reply_markup=main_reply_kb)
        await state.set_state(PartsFSM.name)

@router_parts.message(PartsFSM.name)
async def parts_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not name or name.startswith('/') or len(name) < 2 or len(name) > 60 or '\n' in name:
        return await message.answer("Похоже, это не имя. Введите имя (2–60 символов, без слэшей и переносов).")
    await state.update_data(name=name)
    set_user_name(message.from_user.id, name)
    await message.answer("Укажите ваш <b>телефон</b> (или нажмите кнопку ниже):", reply_markup=phone_kb)
    await state.set_state(PartsFSM.phone)

@router_parts.message(PartsFSM.phone, F.contact)
async def parts_phone_contact(message: Message, state: FSMContext):
    raw = (getattr(message.contact, "phone_number", "") or "").strip()
    phone = normalize_phone(raw)
    if not phone:
        await message.answer("Не получилось получить номер из контакта. Введите номер вручную или нажмите кнопку ещё раз:", reply_markup=phone_kb); return
    await state.update_data(phone=phone)
    set_user_phone(message.from_user.id, phone)
    await message.answer("Укажите <b>автомобиль</b> (марка, модель, год):", reply_markup=main_reply_kb)
    await state.set_state(PartsFSM.car)

@router_parts.message(PartsFSM.phone, F.text)
async def parts_phone_text(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    phone = normalize_phone(raw)
    if not phone:
        await message.answer("Похоже, это не номер телефона. Нажмите кнопку ниже или введите номер:", reply_markup=phone_kb); return
    await state.update_data(phone=phone)
    set_user_phone(message.from_user.id, phone)
    await message.answer("Укажите <b>автомобиль</b> (марка, модель, год):", reply_markup=main_reply_kb)
    await state.set_state(PartsFSM.car)

@router_parts.message(PartsFSM.car)
async def parts_car(message: Message, state: FSMContext):
    car = (message.text or "").strip()
    await state.update_data(car=car)
    set_user_car(message.from_user.id, car)
    await message.answer('Укажите <b>VIN</b> (необязательно, можно пропустить знаком "-"):')
    await state.set_state(PartsFSM.vin)

@router_parts.message(PartsFSM.vin)
async def parts_vin(message: Message, state: FSMContext):
    vin_txt = (message.text or "").strip()
    vin = None if vin_txt == "-" else vin_txt
    await state.update_data(vin=vin)
    set_user_vin(message.from_user.id, vin)
    await message.answer('Что нужно подобрать? Укажите <b>категорию</b> (например, тормоза, подвеска, фильтры):')
    await state.set_state(PartsFSM.part_category)

@router_parts.message(PartsFSM.part_category)
async def parts_category(message: Message, state: FSMContext):
    await state.update_data(part_category=(message.text or "").strip())
    await message.answer('Опишите подробнее запрос: бренды/качество/количество, если есть предпочтения (или "-"):')
    await state.set_state(PartsFSM.description)

@router_parts.message(PartsFSM.description)
async def parts_description(message: Message, state: FSMContext):
    desc_txt = (message.text or "").strip()
    description = None if desc_txt == "-" else desc_txt
    await state.update_data(description=description)
    await message.answer('Пришлите фото запчасти/узла (необязательно). Если пропустить — отправьте "-":')
    await state.set_state(PartsFSM.photo)

@router_parts.message(PartsFSM.photo, F.photo)
async def parts_photo(message: Message, state: FSMContext):
    file_id = message.photo[-1].file_id if message.photo else None
    await finalize_parts_request(message, state, file_id)

@router_parts.message(PartsFSM.photo, F.text)
async def parts_photo_skip_or_text(message: Message, state: FSMContext):
    txt = (message.text or "").strip()
    file_id = None if txt == "-" else None
    await finalize_parts_request(message, state, file_id)

async def finalize_parts_request(message: Message, state: FSMContext, file_id: Optional[str]):
    data = await state.update_data(photo_file_id=file_id)
    conn = db_connect(); cur = conn.cursor()
    cur.execute(
        "INSERT INTO parts_requests (created_at, tg_user_id, name, phone, car, vin, part_category, description, photo_file_id, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new')",
        (
            datetime.now(timezone.utc).isoformat(),
            message.from_user.id,
            data["name"], data["phone"], data["car"], data.get("vin"),
            data["part_category"], data.get("description"), data.get("photo_file_id"),
        ),
    )
    req_id = cur.lastrowid; conn.commit(); conn.close()

    # Google Sheets log (optional)
    try:
        await gs_append_row(GS_PARTS_SHEET, [
            str(req_id), datetime.now(timezone.utc).isoformat(),
            data.get("name"), data.get("phone"), data.get("car"),
            data.get("vin") or "—", data.get("part_category"),
            data.get("description") or "—", "new"
        ])
    except Exception:
        pass

    # Формируем текст карточки для администратора с деталями заявки на запчасти
    admin_text = (
        "📦 Заявка на запчасти #{req_id}\n"
        "Имя: {name}\nТелефон: {phone}\nАвто: {car}\nVIN: {vin}\n"
        "Категория: {cat}\nКомментарий: {desc}\nTG: @{username}"
    ).format(
        req_id=req_id,
        name=data["name"],
        phone=data["phone"],
        car=data["car"],
        vin=(data.get("vin") or "—"),
        cat=data["part_category"],
        desc=(data.get("description") or "—"),
        username=(message.from_user.username or message.from_user.id),
    )

    # цикл на том же уровне, что и admin_text
    for admin_id in ADMIN_CHAT_IDS:
        try:
            if data.get("photo_file_id"):
                # если клиент прикрепил фото → отправляем фото с подписью и клавиатурой
                await message.bot.send_photo(
                    chat_id=admin_id,
                    photo=data["photo_file_id"],
                    caption=admin_text,
                    reply_markup=admin_parts_controls_kb(req_id)  # кнопки для управления заявкой на запчасти
                )
            else:
                # иначе просто текстовое сообщение + клавиатура
                await message.bot.send_message(
                    chat_id=admin_id,
                    text=admin_text,
                    reply_markup=admin_parts_controls_kb(req_id)
                )
        except Exception as e:
            print(f"[ADMIN_NOTIFY_ERROR] chat_id={admin_id}: {e}")

    # это уже вне цикла
    await message.answer(
        "Спасибо! Заявка отправлена. Мы свяжемся с вами в ближайшее время.",
        reply_markup=main_reply_kb
    )
    await state.clear()

# ----- Admin -----
def _get_booking(booking_id: int):
    conn = db_connect(); cur = conn.cursor()
    cur.execute(
        "SELECT id, tg_user_id, date, time, COALESCE(duration_min,60) as duration_min, status, name, phone, car, service_type "
        "FROM bookings WHERE id=?",
        (booking_id,),
    )
    row = cur.fetchone(); conn.close()
    return row

def _update_booking(booking_id: int, *, new_date: Optional[str] = None, new_time: Optional[str] = None, new_status: Optional[str] = None) -> bool:
    conn = db_connect(); cur = conn.cursor()
    sets, params = [], []
    if new_date is not None: sets.append("date=?"); params.append(new_date)
    if new_time is not None: sets.append("time=?"); params.append(new_time)
    if new_status is not None: sets.append("status=?"); params.append(new_status)
    params.append(booking_id)
    if not sets:
        conn.close(); return True
    q = f"UPDATE bookings SET {', '.join(sets)} WHERE id=?"
    try:
        cur.execute(q, tuple(params)); conn.commit(); ok = cur.rowcount > 0
    except Exception as e:
        print("[DB UPDATE ERROR]", e); ok = False
    finally:
        conn.close()
    return ok

# Enhanced admin booking controls with duration management

@router_admin.message(Command("admin"))
async def admin_cmd(message: Message):
    if not is_admin(message.from_user.id):  # Secure admin check
        await message.answer("Команда доступна только администраторам.")
        return

    await message.answer(
        "🛠 <b>Админ-панель</b>\n\n"
        "Управление записями, клиентами и системой.",
        reply_markup=admin_menu_kb()
    )

# Updated: Fixed all duplicate admin handlers and duration management issues


# === GS: диагностика ===
@router_admin.message(Command("gswho"))
async def gs_who(m: Message):
    if m.from_user.id not in ADMIN_CHAT_IDS:
        return
    try:
        await m.answer(
            "GS_ENABLED: {}\nSPREADSHEET_ID: {}\nCREDS_PATH: {}\n".format(
                GS_ENABLED, GS_SPREADSHEET_ID, GS_CREDS_PATH or "(empty)"
            )
        )
    except Exception as e:
        await m.answer(f"gswho error: {e}")

@router_admin.message(Command("clients"))
async def admin_clients_list(message: Message):
    """Display client database with statistics."""
    if not is_admin(message.from_user.id):
        return
    
    try:
        clients = ClientHistoryManager.get_all_clients_summary()
        
        if not clients:
            await message.answer("📋 База клиентов пуста.")
            return
        
        # Create client cards
        for client in clients[:10]:  # Show first 10 clients
            client_text = (
                f"👤 <b>{client['name'] or 'Неизвестно'}</b>\n"
                f"📞 {client['phone'] or '—'}\n"
                f"🚗 {client['car'] or '—'}\n"
                f"📊 Посещений: {client['total_bookings']}\n"
                f"💰 Потрачено: {money_rub(client['total_spent'])}\n"
                f"📅 Последний визит: {fmt_date_ru(client['last_visit_date']) if client['last_visit_date'] else 'Никогда'}"
            )
            
            kb = InlineKeyboardBuilder()
            kb.button(text="📄 Полная история", callback_data=f"client_history:{client['uid']}")
            kb.button(text="📞 Написать", callback_data=f"adm:rstart:{client['uid']}")
            kb.adjust(1)
            
            await message.answer(client_text, reply_markup=kb.as_markup())
        
        if len(clients) > 10:
            await message.answer(f"📄 Показано 10 из {len(clients)} клиентов. Используйте /search_client для поиска.")
            
    except Exception as e:
        logger.error(f"Admin clients list error: {e}")
        await message.answer("❌ Ошибка при загрузке списка клиентов.")

@router_admin.callback_query(F.data.startswith("client_history:"))
async def show_client_history(cb: CallbackQuery):
    """Display detailed client history."""
    await safe_cb_answer(cb)
    if not is_admin(cb.from_user.id):
        return
    
    try:
        client_id = int(cb.data.split(":")[1])
        history = ClientHistoryManager.get_client_full_history(client_id)
        
        # Client profile summary
        profile = history['profile']
        stats = history['stats']
        
        summary_text = (
            f"📄 <b>Клиент: {profile.get('name', 'Неизвестно')}</b>\n\n"
            f"📞 Телефон: {profile.get('phone', '—')}\n"
            f"🚗 Автомобиль: {profile.get('car', '—')}\n"
            f"🏷️ VIN: {profile.get('vin', '—')}\n\n"
            f"📊 <b>Статистика:</b>\n"
            f"• Посещений: {stats.get('total_visits', 0)}\n"
            f"• Потрачено: {money_rub(stats.get('total_spent', 0))}\n"
            f"• Последний визит: {fmt_date_ru(stats.get('last_visit')) if stats.get('last_visit') else 'Никогда'}\n"
            f"• Клиент с: {fmt_dt_ru(stats.get('client_since')) if stats.get('client_since') else 'Неизвестно'}"
        )
        
        await cb.message.answer(summary_text)
        
        # Show recent bookings
        bookings = history['bookings'][:5]  # Last 5 bookings
        if bookings:
            await cb.message.answer("📅 <b>Последние записи:</b>")
            
            for booking in bookings:
                booking_text = (
                    f"• #{booking['id']} — {fmt_date_ru(booking['date'])} {fmt_time_hhmm(booking['time'])}\n"
                    f"  {booking['service_type']} — {BOOKING_STATUS_BADGE.get(booking['status'], booking['status'])}\n"
                    f"  {REPAIR_STATUS_BADGE.get(booking['repair_status'], booking['repair_status'])}"
                )
                if booking['total_cost']:
                    booking_text += f" — {money_rub(booking['total_cost'])}"
                
                await cb.message.answer(booking_text)
        
        # Show parts requests if any
        parts = history['parts_requests'][:3]
        if parts:
            await cb.message.answer("🔧 <b>Заявки на запчасти:</b>")
            for part in parts:
                part_text = (
                    f"• #{part['id']} — {part['part_category']}\n"
                    f"  {PARTS_STATUS_BADGE.get(part['status'], part['status'])}\n"
                    f"  {fmt_dt_ru(part['created_at'])}"
                )
                await cb.message.answer(part_text)
                
    except Exception as e:
        logger.error(f"Client history display error: {e}")
        await cb.message.answer("❌ Ошибка при загрузке истории клиента.")

# === Google Sheets: диагностика без помощников ===
@router_admin.message(Command("gslist"))
async def gs_list(m: Message):
    if m.from_user.id not in ADMIN_CHAT_IDS:
        return
    try:
        import json as _json, gspread
        from google.oauth2.service_account import Credentials
        # читаем креды так же, как в _gs_get_client
        if GS_CREDS_PATH:
            import os
            cred_path = GS_CREDS_PATH
            if not os.path.isabs(cred_path):
                cred_path = os.path.join(os.path.dirname(__file__), cred_path)
            with open(cred_path, "r", encoding="utf-8") as f:
                info = _json.load(f)
        else:
            info = _json.loads(GS_CREDS_JSON)

        creds = Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(GS_SPREADSHEET_ID)
        sheets = [ws.title for ws in sh.worksheets()]
        await m.answer("Листы в таблице:\n" + "\n".join(f"• {t}" for t in sheets))
    except Exception as e:
        await m.answer(f"❌ gslist: {e}")

@router_admin.message(Command("gsadd"))
async def gs_add(m: Message):
    if m.from_user.id not in ADMIN_CHAT_IDS:
        return
    try:
        import json as _json, gspread
        from google.oauth2.service_account import Credentials
        # креды
        if GS_CREDS_PATH:
            import os
            cred_path = GS_CREDS_PATH
            if not os.path.isabs(cred_path):
                cred_path = os.path.join(os.path.dirname(__file__), cred_path)
            with open(cred_path, "r", encoding="utf-8") as f:
                info = _json.load(f)
        else:
            info = _json.loads(GS_CREDS_JSON)

        creds = Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(GS_SPREADSHEET_ID)

        # создадим лист, если нет
        try:
            ws = sh.worksheet(GS_BOOKINGS_SHEET)
        except Exception:
            ws = sh.add_worksheet(title=GS_BOOKINGS_SHEET, rows=1000, cols=30)

        # пробуем добавить строку
        from datetime import datetime as _dt
        row = ["TEST", _dt.now().isoformat(timespec="seconds"), "row-from-gsadd"]
        ws.append_row(row, value_input_option="USER_ENTERED")

        await m.answer("✅ gsadd: строка добавлена (проверь лист).")
    except Exception as e:
        await m.answer(f"❌ gsadd: {e}")

# === ADMIN: сводка и списки ===

def _parse_filters(s: str) -> dict:
    # поддержим и пробелы, и ; в callback_data
    rest = s.split("adm:alist:", 1)[1]
    rest = rest.replace(";", " ")
    res = {}
    for p in rest.split():
        if "=" in p:
            k, v = p.split("=", 1)
            res[k.strip().lower()] = v.strip().lower()
    return res

# --- Admin: ответ клиенту из релея ---
@router_admin.callback_query(F.data.startswith("adm:rstart:"))
async def adm_reply_start(cq: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.message.answer("⛔ Только для админов.")
    # callback_data формата: adm:rstart:{uid}
    uid = int(cq.data.split(":")[2])
    await state.set_state(AdminReplyFSM.text)
    await state.update_data(reply_uid=uid)
    await cq.message.reply(f"Напишите ответ клиенту (id={uid}) одним сообщением:")


@router_admin.message(AdminReplyFSM.text)
async def adm_reply_finish(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_CHAT_IDS:
        return await m.answer("⛔ Только для админов.")
    data = await state.get_data()
    uid = int(data.get("reply_uid"))
    text = (m.text or "").strip()
    if not text:
        return await m.answer("Пустой ответ не отправлен. Напишите текст или /cancel.")
    await state.clear()

    try:
        await m.bot.send_message(uid, f"Ответ администратора:\n{text}", reply_markup=main_reply_kb)
        await m.answer("✅ Ответ отправлен клиенту.")
    except Exception as e:
        print("[ADMIN_REPLY_SEND_ERR]", e)
        await m.answer("Не удалось отправить ответ клиенту.")

# Updated: Statistics now properly integrated via admin_stats callback
# The summary functionality is handled by the enhanced admin system
    week_end = today + timedelta(days=7)

    conn = db_connect(); cur = conn.cursor()
    # всего записей сегодня
    cur.execute("SELECT COUNT(*) FROM bookings WHERE date=?", (today.isoformat(),))
    cnt_today = cur.fetchone()[0]
    # ремонты сегодня
    cur.execute("SELECT COUNT(*) FROM bookings WHERE date=? AND service_type='Ремонт'", (today.isoformat(),))
    cnt_rep_today = cur.fetchone()[0]
    # «в работе» за неделю
    cur.execute("SELECT COUNT(*) FROM bookings WHERE date>=? AND date<? AND repair_status='in_progress'",
                (today.isoformat(), week_end.isoformat()))
    cnt_inprog_week = cur.fetchone()[0]
    # новые заявки на запчасти
    cur.execute("SELECT COUNT(*) FROM parts_requests WHERE status='new'")
    cnt_parts_new = cur.fetchone()[0]
    conn.close()

    txt = (
        "📊 <b>Сводка</b>\n"
        f"• Записей сегодня: <b>{cnt_today}</b> (ремонт: {cnt_rep_today})\n"
        f"• В работе (7 дн): <b>{cnt_inprog_week}</b>\n"
        f"• Заявки на запчасти (новые): <b>{cnt_parts_new}</b>\n"
    )
    await cb.message.answer(txt)

@router_admin.callback_query(F.data.startswith("adm:alist:"))
async def adm_alist(cb: CallbackQuery):
    await safe_cb_answer(cb)
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.message.answer("⛔ Доступ только для админов.")

    f = _parse_filters(cb.data)
    # период
    today = datetime.now(timezone.utc).date()
    if f.get("period") == "today":
        date_from, date_to = today, today + timedelta(days=1)
    elif f.get("period") == "tomorrow":
        date_from, date_to = today + timedelta(days=1), today + timedelta(days=2)
    else:  # week (по умолчанию)
        date_from, date_to = today, today + timedelta(days=7)

    # тип услуги
    svc_map = {"repair": "Ремонт", "diagnostics": "Диагностика", "diag": "Диагностика"}
    svc_title = svc_map.get(f.get("type") or "", None)

    # статус ремонта
    rstatus = f.get("rstatus")  # new|in_progress|done|canceled|None

    # сборка SQL
    where = ["date>=? AND date<?"]
    params = [date_from.isoformat(), date_to.isoformat()]
    if svc_title:
        where.append("service_type=?"); params.append(svc_title)
    if rstatus:
        where.append("repair_status=?"); params.append(rstatus)

    q = ("""
        SELECT id, date, time, name, phone, car, service_type,
               COALESCE(duration_min,60) AS duration_min,
               repair_status, total_cost, tg_user_id, vin, mileage, comment
        FROM bookings
        WHERE """ + " AND ".join(where) + """
        ORDER BY date, time
    """)

    conn = db_connect(); cur = conn.cursor()
    cur.execute(q, tuple(params))
    rows = cur.fetchall()
    conn.close()

    if not rows:
        return await cb.message.answer("Пока пусто по заданным фильтрам.")

    # группировка по дате, компактные карточки + кнопки
    cur_date = None
    chunk = []
    for r in rows:
        if r["date"] != cur_date:
            if chunk:
                await cb.message.answer("\n".join(chunk))
                chunk = []
            cur_date = r["date"]
            chunk.append(f"<b>{fmt_date_ru(r['date'])}</b>")

        line = (f"#{r['id']} • {fmt_time_hhmm(r['time'])} • {r['service_type']} • "
                f"{r['name']} • {r['car']} • {REPAIR_STATUS_BADGE.get(r['repair_status'])}")
        await cb.message.answer(line, reply_markup=admin_booking_controls_kb(r["id"]))

    if chunk:
        await cb.message.answer("\n".join(chunk))

@router_admin.callback_query(F.data == "admin_free_slots")
async def admin_free_slots(cb: CallbackQuery):
    await safe_cb_answer(cb)
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        await cb.message.answer("⛔ Доступ только для админов.")
        return
    today = datetime.now(timezone.utc).date()
    lines = []
    conn = db_connect(); cur = conn.cursor()
    for i in range(7):
        d = today.fromordinal(today.toordinal() + i)
        iso = d.isoformat()
        cur.execute("SELECT time FROM bookings WHERE date=?", (iso,))
        taken = {r[0] for r in cur.fetchall()}
        free = [t for t in TIME_SLOTS if t not in taken]
        title = f"<b>{human_date(datetime.combine(d, datetime.min.time()))}</b>"
        lines.append(f"{title}\n{', '.join(free) if free else 'Нет свободных слотов'}")
    conn.close()
    while lines:
        chunk = lines[:10]; lines = lines[10:]
        await cb.message.answer("\n\n".join(chunk))

@router_admin.callback_query(F.data.startswith("adm:work:"))
async def adm_set_work(cq: CallbackQuery):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.message.answer("⛔ Доступ только для админов.")

    booking_id = int(cq.data.split(":")[2])
    conn = db_connect(); cur = conn.cursor()
    try:
        # сохраняем статус
        cur.execute("UPDATE bookings SET repair_status='in_progress' WHERE id=?", (booking_id,))
        conn.commit()
        # берём пользователя и дату/время для уведомления
        cur.execute("SELECT tg_user_id, date, time, service_type FROM bookings WHERE id=?", (booking_id,))
        row = cur.fetchone()
    except Exception as e:
        print("[ADM_WORK_ERR]", e)
        await cq.message.reply("Не удалось обновить статус.")
        conn.close(); return
    finally:
        conn.close()

    await cq.message.reply(f"🛠 Запись #{booking_id}: статус ремонта → «в работе».")
    
    # Show admin menu for continued management
    await cq.message.answer(
        "📋 <b>Админ-панель</b>",
        reply_markup=admin_menu_kb()
    )
    # уведомление клиенту
    if row:
        uid, date_iso, time_hhmm, service = row
        try:
            nice_date = fmt_date_ru(date_iso)
            nice_time = fmt_time_hhmm(time_hhmm)  # на случай 'HH:MM:SS'
            await cq.message.bot.send_message(
                uid,
                f"🔧 Ваш {service.lower()} переведён в статус «в работе».\nДата визита: {nice_date} в {nice_time}.",
                reply_markup=main_reply_kb,   # <-- Клавиатура, чтобы меню не «терялось»
            )
        except Exception as e:
            print("[CLIENT_NOTIFY_WORK_ERROR]", e)

@router_admin.callback_query(F.data.startswith("adm:done:"))
async def adm_done_ask_cost(cq: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.message.answer("⛔ Доступ только для админов.")
    booking_id = int(cq.data.split(":")[2])
    await state.set_state(AdminCostFSM.wait_cost)
    await state.update_data(done_booking_id=booking_id)
    await cq.message.reply("Введите итоговую стоимость (в рублях). Примеры: 12500 или 12 500 или 12,500.00")

@router_admin.message(AdminCostFSM.wait_cost)
async def adm_done_receive_cost(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_CHAT_IDS:
        return await m.answer("⛔ Только для админов.")
    data = await state.get_data()
    booking_id = int(data.get("done_booking_id"))
    raw = (m.text or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return await m.answer("Не похоже на число. Введите ещё раз (пример: 12500).")
    total_cost = int(digits)
    conn = db_connect(); cur = conn.cursor()
    try:
        cur.execute("UPDATE bookings SET repair_status='done', total_cost=? WHERE id=?", (total_cost, booking_id))
        conn.commit()
    except Exception as e:
        print("[ADM_DONE_SAVE_ERR]", e)
        conn.close()
        await state.clear()
        return await m.answer("Не удалось сохранить стоимость. Попробуйте ещё раз.")
    cur.execute("SELECT tg_user_id, date, time, service_type FROM bookings WHERE id=?", (booking_id,))
    row = cur.fetchone(); conn.close()
    await state.clear()
    if not row:
        return await m.answer("Готово. (Но не нашли запись для уведомления клиента.)")
    uid, date_iso, time_hhmm, service = row
    cost_str = f"{total_cost:,}".replace(",", " ")
    try:
        nice_date = fmt_date_ru(date_iso)
        await m.bot.send_message(
            uid,
            f"🏁 Ваш ремонт завершён.\nУслуга: {service}\nДата визита: {nice_date} в {time_hhmm}\nИтоговая стоимость: {cost_str} ₽"
        , reply_markup=main_reply_kb)
        await m.answer(
            f"✅ Сохранено. Уведомление отправлено клиенту. Сумма: {cost_str} ₽",
            reply_markup=admin_menu_kb()
        )
    except Exception as e:
        print("[ADM_DONE_NOTIFY_ERR]", e)
        await m.answer(f"✅ Сохранено. Но уведомление клиенту не отправили: {e}")


@router_admin.callback_query(F.data == "admin_list_bookings")
async def admin_list_bookings(cb: CallbackQuery):
    await safe_cb_answer(cb)
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        await cb.message.answer("⛔ Доступ только для админов.")
        return

    rows = _admin_fetch_bookings(datetime.now(timezone.utc), days=7)
    if not rows:
        return await cb.message.answer("За период записей нет.")

    await cb.message.answer("📖 Ближайшие записи (макс. 30):")
    sent = 0
    for r in rows:
        if sent >= 30:
            await cb.message.answer("Показаны первые 30 записей.")
            break

        status_badge = BOOKING_STATUS_BADGE.get(r['status'], r['status'])
        repair_badge = REPAIR_STATUS_BADGE.get(r['repair_status'], r['repair_status'])
        cost_line = f" • 💳 {money_rub(r['total_cost'])}" if r['total_cost'] else ""

        text = (
            f"🗓 <b>{fmt_date_ru(r['date'])} • {fmt_time_hhmm(r['time'])}</b>\n"
            f"#{r['id']} • {r['service_type']} — {status_badge}\n"
            f"{r['name']} ({r['phone']})\n"
            f"{r['car']}\n"
            f"VIN: {r['vin'] or '—'} • Пробег: {r['mileage'] or '—'}\n"
            f"Ремонт: {repair_badge}{cost_line}"
        )
        await cb.message.answer(
            text,
            reply_markup=admin_booking_full_kb(r["id"], r["tg_user_id"])
        )
        sent += 1



@router_admin.callback_query(F.data.startswith("parts:reply:"))
async def parts_reply_start(cq: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.message.answer("⛔ Доступ только для админов.")
    req_id = int(cq.data.split(":")[2])
    await state.set_state(PartsReplyFSM.text)
    await state.update_data(reply_req_id=req_id)
    await cq.message.reply(f"Напишите сообщение клиенту по заявке #{req_id}. Отправьте одним сообщением.")

@router_admin.message(PartsReplyFSM.text)
async def parts_reply_finish(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_CHAT_IDS:
        return await m.answer("⛔ Только для админов.")
    data = await state.get_data()
    req_id = int(data.get("reply_req_id"))
    text = (m.text or "").strip()
    if not text:
        return await m.answer("Пустой ответ не отправлен. Напишите текст или /cancel.")
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT tg_user_id FROM parts_requests WHERE id=?", (req_id,))
    row = cur.fetchone()
    if not row:
        conn.close(); await state.clear()
        return await m.answer("Заявка не найдена.")
    uid = row[0]
    cur.execute("UPDATE parts_requests SET admin_reply=? WHERE id=?", (text, req_id))
    conn.commit(); conn.close()
    try:
        await m.bot.send_message(uid, f"Ответ по вашей заявке #{req_id}:\n{text}")
        await m.answer(
            "Ответ отправлен клиенту.",
            reply_markup=admin_menu_kb()
        )
    except Exception as e:
        print("[PARTS_REPLY_SEND_ERR]", e)
        await m.answer("Не удалось отправить ответ клиенту.")
    await state.clear()

# Parts quote/pricing handlers
@router_admin.callback_query(F.data.startswith("parts:quote:"))
async def parts_quote_start(cq: CallbackQuery, state: FSMContext):
    """Start parts price quote process."""
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.message.answer("⛔ Доступ только для админов.")
    
    req_id = int(cq.data.split(":")[2])
    await state.set_state(PartsQuoteFSM.waiting_price)
    await state.update_data(quote_req_id=req_id)
    
    await cq.message.answer(
        f"💰 <b>Предложение цены по заявке #{req_id}</b>\n\n"
        "Введите цену запчасти (в рублях):\n\n"
        "<i>Примеры: 5500, 12 000, 45000</i>"
    )

@router_admin.message(PartsQuoteFSM.waiting_price, F.text)
async def parts_quote_finish(message: Message, state: FSMContext):
    """Process price quote input."""
    if message.from_user.id not in ADMIN_CHAT_IDS:
        return await message.answer("⛔ Доступ только для админов.")
    
    data = await state.get_data()
    req_id = int(data.get("quote_req_id"))
    
    try:
        # Parse price
        price_str = message.text.strip().replace(" ", "").replace(",", "")
        quoted_price = int(float(price_str))
        
        if quoted_price <= 0:
            return await message.answer("❌ Цена должна быть больше нуля. Попробуйте ещё раз.")
        
    except (ValueError, OverflowError):
        return await message.answer("❌ Некорректная цена. Введите число (например: 5500).")
    
    try:
        # Update price in database and get client info
        with db_connection() as cur:
            cur.execute(
                "UPDATE parts_requests SET quoted_price=?, status='quoted' WHERE id=?", 
                (quoted_price, req_id)
            )
            
            cur.execute(
                "SELECT tg_user_id, part_category, name FROM parts_requests WHERE id=?", 
                (req_id,)
            )
            row = cur.fetchone()
            
        if not row:
            await state.clear()
            return await message.answer("❌ Заявка не найдена.")
        
        user_id, category, name = row
        
        # Create quote confirmation keyboard for client
        quote_kb = InlineKeyboardBuilder()
        quote_kb.row(
            InlineKeyboardButton(text="✅ Принять", callback_data=f"quote:accept:{req_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"quote:decline:{req_id}")
        )
        
        # Send quote to client
        quote_text = (
            f"💰 <b>Предложение цены</b>\n\n"
            f"Заявка #{req_id}\n"
            f"Категория: {category}\n"
            f"Предложенная цена: {money_rub(quoted_price)}\n\n"
            f"Принимаете предложение?"
        )
        
        try:
            await message.bot.send_message(
                chat_id=user_id,
                text=quote_text,
                reply_markup=quote_kb.as_markup()
            )
        except Exception as e:
            logger.error(f"Failed to send quote to client: {e}")
            await state.clear()
            return await message.answer("❌ Не удалось отправить предложение клиенту.")
        
        await message.answer(
            f"✅ Предложение цены {money_rub(quoted_price)} отправлено клиенту {name}.\n\n"
            f"Ожидаем ответа клиента.",
            reply_markup=admin_menu_kb()
        )
        await state.clear()
        
    except Exception as e:
        logger.error(f"Parts quote error: {e}")
        await state.clear()
        await message.answer("❌ Ошибка при обработке предложения цены.")

# Client-side quote response handlers
@router_parts.callback_query(F.data.startswith("quote:accept:"))
async def parts_quote_accept(cb: CallbackQuery):
    """Handle client acceptance of parts quote."""
    await safe_cb_answer(cb)
    req_id = int(cb.data.split(":")[2])
    
    try:
        with db_connection() as cur:
            cur.execute(
                "UPDATE parts_requests SET status='approved' WHERE id=? AND status='quoted'",
                (req_id,)
            )
            
            if cur.rowcount == 0:
                return await cb.message.answer("❌ Предложение больше не действительно.")
            
            cur.execute(
                "SELECT part_category, quoted_price FROM parts_requests WHERE id=?",
                (req_id,)
            )
            row = cur.fetchone()
            
        if row:
            category, price = row
            await cb.message.edit_text(
                f"✅ <b>Предложение принято!</b>\n\n"
                f"Заявка #{req_id}\n"
                f"Категория: {category}\n"
                f"Цена: {money_rub(price)}\n\n"
                f"Мы приступаем к заказу запчасти."
            )
            
            # Notify admins
            for admin_id in ADMIN_CHAT_IDS:
                try:
                    await cb.message.bot.send_message(
                        admin_id,
                        f"✅ Клиент принял предложение цены {money_rub(price)} по заявке #{req_id}",
                        reply_markup=admin_menu_kb()
                    )
                except Exception as e:
                    logger.error(f"Failed to notify admin: {e}")
        
    except Exception as e:
        logger.error(f"Quote accept error: {e}")
        await cb.message.answer("❌ Ошибка при обработке ответа.")

@router_parts.callback_query(F.data.startswith("quote:decline:"))
async def parts_quote_decline(cb: CallbackQuery):
    """Handle client decline of parts quote."""
    await safe_cb_answer(cb)
    req_id = int(cb.data.split(":")[2])
    
    try:
        with db_connection() as cur:
            cur.execute(
                "UPDATE parts_requests SET status='declined' WHERE id=? AND status='quoted'",
                (req_id,)
            )
            
            if cur.rowcount == 0:
                return await cb.message.answer("❌ Предложение больше не действительно.")
            
            cur.execute(
                "SELECT part_category, quoted_price FROM parts_requests WHERE id=?",
                (req_id,)
            )
            row = cur.fetchone()
            
        if row:
            category, price = row
            await cb.message.edit_text(
                f"❌ <b>Предложение отклонено</b>\n\n"
                f"Заявка #{req_id}\n"
                f"Категория: {category}\n"
                f"Цена была: {money_rub(price)}\n\n"
                f"Можете оставить новую заявку с другими требованиями."
            )
            
            # Notify admins
            for admin_id in ADMIN_CHAT_IDS:
                try:
                    await cb.message.bot.send_message(
                        admin_id,
                        f"❌ Клиент отклонил предложение цены {money_rub(price)} по заявке #{req_id}",
                        reply_markup=admin_menu_kb()
                    )
                except Exception as e:
                    logger.error(f"Failed to notify admin: {e}")
        
    except Exception as e:
        logger.error(f"Quote decline error: {e}")
        await cb.message.answer("❌ Ошибка при обработке ответа.")

# Enhanced parts status change handler with payment collection
@router_admin.callback_query(F.data.startswith("parts:set:"))
async def parts_set_status_enhanced(cq: CallbackQuery, state: FSMContext):
    """Enhanced parts status change with payment collection for ready status."""
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.message.answer("⛔ Доступ только для админов.")
    
    _, _, rid, status = cq.data.split(":")
    req_id = int(rid)
    
    # If setting to ready, collect payment amount
    if status == "ready":
        await state.set_state(PartsPaymentFSM.waiting_amount)
        await state.update_data(payment_req_id=req_id)
        
        await cq.message.answer(
            f"💵 <b>Запчасть готова к выдаче</b>\n\n"
            f"Заявка #{req_id}\n\n"
            f"Введите сумму к оплате (в рублях):\n\n"
            f"<i>Примеры: 5500, 12 000, 45000</i>"
        )
        return
    
    # For other statuses, proceed normally
    try:
        with db_connection() as cur:
            cur.execute("UPDATE parts_requests SET status=? WHERE id=?", (status, req_id))
            cur.execute("SELECT tg_user_id, created_at, part_category FROM parts_requests WHERE id=?", (req_id,))
            row = cur.fetchone()
            
        if row:
            uid, created_iso, cat = row
            badge = PARTS_STATUS_BADGE.get(status, status)
            
            # Add status change to user history
            add_user_history(
                tg_user_id=uid,
                event_type='parts_status_changed',
                description=f"Parts request #{req_id} status changed to: {badge} - {cat}"
            )
            
            await cq.message.answer(
                f"Статус заявки #{req_id} → {badge}",
                reply_markup=admin_menu_kb()
            )
            
            # Notify client
            created_nice = fmt_dt_ru(created_iso)
            client_text = (
                f"📦 Статус вашей заявки #{req_id} обновлён: {badge}\n"
                f"Категория: {cat}\n"
                f"Создана: {created_nice}"
            )
            
            try:
                await cq.message.bot.send_message(uid, client_text, reply_markup=main_reply_kb)
            except Exception as e:
                logger.error(f"Failed to notify client: {e}")
        else:
            await cq.message.answer("❌ Заявка не найдена.")
            
    except Exception as e:
        logger.error(f"Parts status update error: {e}")
        await cq.message.answer("❌ Ошибка при обновлении статуса.")

# New handler for closing parts with final price collection
@router_admin.callback_query(F.data.startswith("parts:close:"))
async def parts_close_with_price(cq: CallbackQuery, state: FSMContext):
    """Start final price collection when closing parts request."""
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.message.answer("⛔ Доступ только для админов.")
    
    req_id = int(cq.data.split(":")[2])
    
    # Get current parts request info
    try:
        with db_connection() as cur:
            cur.execute(
                "SELECT tg_user_id, part_category, name, quoted_price FROM parts_requests WHERE id=?",
                (req_id,)
            )
            row = cur.fetchone()
            
        if not row:
            return await cq.message.answer("❌ Заявка не найдена.")
        
        user_id, category, name, quoted_price = row
        
        await state.set_state(PartsCloseFSM.waiting_final_price)
        await state.update_data(close_req_id=req_id, user_id=user_id, category=category, name=name)
        
        price_hint = f"\n\n💡 Предложенная цена была: {money_rub(quoted_price)}" if quoted_price else ""
        
        await cq.message.answer(
            f"🏁 <b>Закрытие заявки #{req_id}</b>\n\n"
            f"👤 Клиент: {name}\n"
            f"🔧 Категория: {category}\n\n"
            f"💵 Введите итоговую стоимость (в рублях):"
            f"{price_hint}\n\n"
            f"<i>Примеры: 5500, 12 000, 45000</i>"
        )
        
    except Exception as e:
        logger.error(f"Parts close start error: {e}")
        await cq.message.answer("❌ Ошибка при закрытии заявки.")

@router_admin.message(PartsCloseFSM.waiting_final_price, F.text)
async def parts_close_finish(message: Message, state: FSMContext):
    """Process final price and close parts request."""
    if message.from_user.id not in ADMIN_CHAT_IDS:
        return await message.answer("⛔ Доступ только для админов.")
    
    data = await state.get_data()
    req_id = int(data.get("close_req_id"))
    user_id = data.get("user_id")
    category = data.get("category")
    name = data.get("name")
    
    try:
        # Parse final price
        price_str = message.text.strip().replace(" ", "").replace(",", "")
        final_price = int(float(price_str))
        
        if final_price <= 0:
            return await message.answer("❌ Сумма должна быть больше нуля. Попробуйте ещё раз.")
        
    except (ValueError, OverflowError):
        return await message.answer("❌ Некорректная сумма. Введите число (например: 5500).")
    
    try:
        # Update parts request status and final price
        with db_connection() as cur:
            cur.execute(
                "UPDATE parts_requests SET status='closed', final_price=? WHERE id=?",
                (final_price, req_id)
            )
            
            if cur.rowcount == 0:
                await state.clear()
                return await message.answer("❌ Заявка не найдена.")
        
        # Add to user history
        add_user_history(
            tg_user_id=user_id,
            event_type='parts_closed',
            description=f"Parts request closed: {category} - {money_rub(final_price)}"
        )
        
        # Notify client
        try:
            await message.bot.send_message(
                chat_id=user_id,
                text=(
                    f"🏁 <b>Заявка на запчасти закрыта</b>\n\n"
                    f"🔢 №{req_id}\n"
                    f"🔧 Категория: {category}\n"
                    f"💵 Итоговая стоимость: {money_rub(final_price)}\n\n"
                    f"Спасибо за обращение!"
                ),
                reply_markup=main_reply_kb
            )
        except Exception as e:
            logger.error(f"Failed to notify client: {e}")
        
        await message.answer(
            f"✅ <b>Заявка #{req_id} закрыта</b>\n\n"
            f"👤 Клиент: {name}\n"
            f"🔧 Категория: {category}\n"
            f"💵 Итоговая стоимость: {money_rub(final_price)}\n\n"
            f"Клиент уведомлен.",
            reply_markup=admin_menu_kb()
        )
        await state.clear()
        
    except Exception as e:
        logger.error(f"Parts close error: {e}")
        await state.clear()
        await message.answer("❌ Ошибка при закрытии заявки.")

@router_admin.message(PartsPaymentFSM.waiting_amount, F.text)
async def parts_payment_finish(message: Message, state: FSMContext):
    """Process final payment amount for ready parts."""
    if message.from_user.id not in ADMIN_CHAT_IDS:
        return await message.answer("⛔ Доступ только для админов.")
    
    data = await state.get_data()
    req_id = int(data.get("payment_req_id"))
    
    try:
        # Parse payment amount
        amount_str = message.text.strip().replace(" ", "").replace(",", "")
        final_price = int(float(amount_str))
        
        if final_price <= 0:
            return await message.answer("❌ Сумма должна быть больше нуля. Попробуйте ещё раз.")
        
    except (ValueError, OverflowError):
        return await message.answer("❌ Некорректная сумма. Введите число (например: 5500).")
    
    try:
        # Update status and final price
        with db_connection() as cur:
            cur.execute(
                "UPDATE parts_requests SET status='ready', final_price=? WHERE id=?",
                (final_price, req_id)
            )
            
            cur.execute(
                "SELECT tg_user_id, part_category, name FROM parts_requests WHERE id=?",
                (req_id,)
            )
            row = cur.fetchone()
            
        if not row:
            await state.clear()
            return await message.answer("❌ Заявка не найдена.")
        
        user_id, category, name = row
        
        # Add status change to user history
        add_user_history(
            tg_user_id=user_id,
            event_type='parts_ready',
            description=f"Parts request #{req_id} ready for pickup - {category} - {money_rub(final_price)}"
        )
        
        # Notify client
        try:
            await message.bot.send_message(
                chat_id=user_id,
                text=(
                    f"📦 <b>Запчасть готова к выдаче!</b>\n\n"
                    f"Заявка #{req_id}\n"
                    f"Категория: {category}\n"
                    f"К оплате: {money_rub(final_price)}\n\n"
                    f"Приезжайте за получением!\n"
                    f"Адрес: {ADDRESS}\n"
                    f"Телефон: {PHONE_NUMBER}"
                ),
                reply_markup=main_reply_kb
            )
        except Exception as e:
            logger.error(f"Failed to notify client about ready parts: {e}")
        
        await message.answer(
            f"✅ Запчасть по заявке #{req_id} готова к выдаче\n"
            f"К оплате: {money_rub(final_price)}\n\n"
            f"Клиент {name} уведомлен.",
            reply_markup=admin_menu_kb()
        )
        await state.clear()
        
    except Exception as e:
        logger.error(f"Parts payment error: {e}")
        await state.clear()
        await message.answer("❌ Ошибка при обработке оплаты.")




@router_admin.callback_query(F.data.startswith("adm:approve:"))
async def adm_approve(cq: CallbackQuery):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        await cq.message.answer("⛔ Доступ только для админов.")
        return

    booking_id = int(cq.data.split(":")[2])
    b = _get_booking(booking_id)
    if not b:
        await cq.answer("Бронь не найдена", show_alert=True)
        return
    if b["status"] == "approved":
        await cq.answer("Уже подтверждена.", show_alert=True)
        return

    # Show duration selection for approval
    kb = InlineKeyboardBuilder()
    kb.button(text="⏱ 1 час", callback_data=f"approve_duration:{booking_id}:60")
    kb.button(text="⏱ 2 часа", callback_data=f"approve_duration:{booking_id}:120")
    kb.button(text="⏱ 3 часа", callback_data=f"approve_duration:{booking_id}:180")
    kb.button(text="📅 Пол дня (4ч)", callback_data=f"approve_duration:{booking_id}:240")
    kb.button(text="📅 День (8ч)", callback_data=f"approve_duration:{booking_id}:480")
    kb.button(text="🗓 Больше дня", callback_data=f"approve_duration:{booking_id}:720")
    kb.button(text="❌ Отмена", callback_data="cancel_approve")
    kb.adjust(2)
    
    await cq.message.answer(
        f"✅ <b>Подтверждение записи #{booking_id}</b>\n\n"
        f"👤 Клиент: {b['name']}\n"
        f"🚗 Авто: {b['car']}\n"
        f"🔧 Услуга: {b['service_type']}\n"
        f"📅 Дата: {fmt_date_ru(b['date'])} в {fmt_time_hhmm(b['time'])}\n\n"
        "⏱ <b>Выберите продолжительность работ:</b>",
        reply_markup=kb.as_markup()
    )

@router_admin.callback_query(F.data.startswith("approve_duration:"))
async def approve_with_duration(cq: CallbackQuery):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return
        
    _, booking_id_str, duration_str = cq.data.split(":")
    booking_id = int(booking_id_str)
    duration_min = int(duration_str)
    
    b = _get_booking(booking_id)
    if not b:
        await cq.answer("Бронь не найдена", show_alert=True)
        return

    # Update booking with approval and duration
    conn = db_connect()
    cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE bookings SET status='approved', duration_min=? WHERE id=?",
            (duration_min, booking_id)
        )
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to approve booking: {e}")
        conn.rollback()
        await cq.message.answer("❌ Ошибка при подтверждении")
        return
    finally:
        conn.close()

    # Notify client
    try:
        duration_text = {
            60: "1 час",
            120: "2 часа", 
            180: "3 часа",
            240: "4 часа",
            480: "8 часов",
            720: "более дня"
        }.get(duration_min, f"{duration_min} мин")
        
        await cq.message.bot.send_message(
            chat_id=b["tg_user_id"],
            text=(
                f"✅ Ваша запись подтверждена!\n\n"
                f"📅 Дата: {fmt_date_ru(b['date'])} в {fmt_time_hhmm(b['time'])}\n"
                f"⏱ Продолжительность: {duration_text}\n\n"
                f"Ждём вас!"
            ),
            reply_markup=main_reply_kb
        )
        
        # Send updated calendar file
        try:
            booking_data = {
                "id": booking_id,
                "name": b["name"],
                "service_type": b["service_type"],
                "date": b["date"],
                "time": b["time"],
                "duration_min": duration_min
            }
            ics_path = generate_ics_file(booking_data)
            doc = FSInputFile(ics_path, filename=f"booking_{booking_id}.ics")
            await cq.message.bot.send_document(
                chat_id=b["tg_user_id"],
                document=doc,
                caption="📅 Обновленная запись для календаря"
            )
            # Clean up temporary file
            try:
                os.unlink(ics_path)
            except Exception:
                pass
        except Exception as e:
            logger.error(f"Error sending calendar file: {e}")
            
    except Exception as e:
        logger.error(f"Failed to notify client: {e}")

    await cq.message.answer(
        f"✅ Запись #{booking_id} подтверждена на {duration_text}",
        reply_markup=admin_menu_kb()
    )

@router_admin.callback_query(F.data == "cancel_approve")
async def cancel_approve(cq: CallbackQuery):
    await safe_cb_answer(cq)
    await cq.message.answer("❌ Подтверждение отменено")

@router_admin.callback_query(F.data.startswith("extend_time:"))
async def extend_booking_time(cq: CallbackQuery):
    """Handle time extension for bookings."""
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.answer("⛔ Нет доступа")
    
    booking_id = int(cq.data.split(":")[1])
    b = _get_booking(booking_id)
    if not b:
        return await cq.answer("Запись не найдена", show_alert=True)
    
    current_duration = b['duration_min'] if b['duration_min'] else 60
    
    # Show duration extension options
    kb = InlineKeyboardBuilder()
    kb.button(text="+30 мин", callback_data=f"set_duration:{booking_id}:{current_duration + 30}")
    kb.button(text="+1 час", callback_data=f"set_duration:{booking_id}:{current_duration + 60}")
    kb.button(text="+2 часа", callback_data=f"set_duration:{booking_id}:{current_duration + 120}")
    kb.button(text="📅 Установить вручную", callback_data=f"custom_duration:{booking_id}")
    kb.button(text="❌ Отмена", callback_data="cancel_duration")
    kb.adjust(2)
    
    current_text = {
        30: "30 мин",
        60: "1 час",
        90: "1.5 часа",
        120: "2 часа",
        180: "3 часа",
        240: "4 часа",
        480: "8 часов"
    }.get(current_duration, f"{current_duration} мин")
    
    await cq.message.answer(
        f"⏱ <b>Продолжительность записи #{booking_id}</b>\n\n"
        f"👤 Клиент: {b['name']}\n"
        f"🚗 Авто: {b['car']}\n"
        f"📅 Дата: {fmt_date_ru(b['date'])} в {fmt_time_hhmm(b['time'])}\n\n"
        f"⏱ Текущая продолжительность: {current_text}\n\n"
        "Выберите на сколько увеличить:",
        reply_markup=kb.as_markup()
    )

@router_admin.callback_query(F.data.startswith("set_duration:"))
async def set_booking_duration(cq: CallbackQuery):
    """Set specific duration for booking."""
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return
    
    _, booking_id_str, duration_str = cq.data.split(":")
    booking_id = int(booking_id_str)
    new_duration = int(duration_str)
    
    # Update duration in database
    conn = db_connect()
    cur = conn.cursor()
    try:
        cur.execute("UPDATE bookings SET duration_min=? WHERE id=?", (new_duration, booking_id))
        conn.commit()
        
        duration_text = {
            30: "30 мин",
            60: "1 час",
            90: "1.5 часа",
            120: "2 часа",
            180: "3 часа",
            240: "4 часа",
            480: "8 часов"
        }.get(new_duration, f"{new_duration} мин")
        
        await cq.message.answer(
            f"✅ Продолжительность записи #{booking_id} установлена: {duration_text}",
            reply_markup=admin_menu_kb()
        )
        
    except Exception as e:
        logger.error(f"Failed to update duration: {e}")
        await cq.message.answer("❌ Ошибка при изменении продолжительности")
    finally:
        conn.close()

@router_admin.callback_query(F.data.startswith("custom_duration:"))
async def custom_duration_start(cq: CallbackQuery, state: FSMContext):
    """Start custom duration input."""
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return
    
    booking_id = int(cq.data.split(":")[1])
    await state.set_state(DurationStates.waiting_duration)
    await state.update_data(duration_booking_id=booking_id)
    
    await cq.message.answer(
        f"⏱ <b>Установка продолжительности</b>\n\n"
        "Введите продолжительность в минутах:\n\n"
        "📝 Примеры:\n"
        "60 - 1 час\n"
        "120 - 2 часа\n"
        "480 - 8 часов\n"
        "720 - 12 часов"
    )

@router_admin.message(DurationStates.waiting_duration, F.text)
async def receive_custom_duration(message: Message, state: FSMContext):
    """Receive custom duration input."""
    if message.from_user.id not in ADMIN_CHAT_IDS:
        return
    
    data = await state.get_data()
    booking_id = data.get('duration_booking_id')
    
    try:
        duration = int(message.text.strip())
        if duration < 15 or duration > 1440:  # 15 min to 24 hours
            return await message.answer("❌ Продолжительность должна быть от 15 минут до 24 часов")
        
        # Update duration
        conn = db_connect()
        cur = conn.cursor()
        try:
            cur.execute("UPDATE bookings SET duration_min=? WHERE id=?", (duration, booking_id))
            conn.commit()
            
            await message.answer(
                f"✅ Продолжительность записи #{booking_id} установлена: {duration} мин",
                reply_markup=admin_menu_kb()
            )
            
        except Exception as e:
            logger.error(f"Failed to set custom duration: {e}")
            await message.answer("❌ Ошибка при установке продолжительности")
        finally:
            conn.close()
            
    except ValueError:
        return await message.answer("❌ Пожалуйста, введите число (количество минут)")
    
    await state.clear()

@router_admin.callback_query(F.data == "cancel_duration")
async def cancel_duration(cq: CallbackQuery):
    await safe_cb_answer(cq)
    await cq.message.answer("❌ Изменение продолжительности отменено")

@router_admin.callback_query(F.data.startswith("adm:move:"))
async def adm_move(cq: CallbackQuery):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        await cq.message.answer("⛔ Доступ только для админов."); return
    booking_id = int(cq.data.split(":")[2]); b = _get_booking(booking_id)
    if not b:
        await cq.message.answer("Бронь не найдена."); return
    slots = await find_next_free_slots(datetime.now(timezone.utc), duration_min=b["duration_min"], limit=10)
    kb = InlineKeyboardBuilder()
    for s in slots:
        kb.row(InlineKeyboardButton(text=s.strftime("%d.%m %H:%M"), callback_data=f"adm:set:{booking_id}:{int(s.timestamp())}"))
    kb.row(InlineKeyboardButton(text="↩️ Назад", callback_data=f"back_to_menu"))
    await cq.message.reply("Выберите новую дату/время:", reply_markup=kb.as_markup())

@router_admin.callback_query(F.data.startswith("adm:set:"))
async def adm_set(cq: CallbackQuery):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        await cq.message.answer("⛔ Доступ только для админов.")
        return

    _, _, bid, ts = cq.data.split(":")
    booking_id = int(bid)
    start = datetime.fromtimestamp(int(ts))

    b = _get_booking(booking_id)
    if not b:
        await cq.message.reply("❗️Бронь не найдена.")
        return

    ok = _update_booking(
        booking_id,
        new_date=start.date().isoformat(),
        new_time=start.strftime("%H:%M")
    )

    if ok:
        try:
            await cq.message.bot.send_message(
                chat_id=b["tg_user_id"],
                text=(
                    f"🔔 Ваша запись перенесена на {start:%d.%m} в {start:%H:%M}. "
                    "Если не подходит — напишите нам в ответ."
                ),
                reply_markup=main_reply_kb
            )
        except Exception as e:
            print("[CLIENT_NOTIFY_MOVE_ERROR]", e)

        await cq.message.reply(f"✅ Перенесено на {start:%d.%m %H:%M}")

        # отправляем клиенту обновлённый .ics
        try:
            booking = {
                "id": booking_id,
                "tg_user_id": b["tg_user_id"],
                "name": b["name"],
                "service_type": b["service_type"],
                "date": start.date().isoformat(),
                "time": start.strftime("%H:%M"),
                "duration_min": b["duration_min"],
            }
            ics_path = generate_ics_file(booking)
            doc = FSInputFile(ics_path, filename=f"booking_{booking['id']}.ics")
            await cq.message.bot.send_document(
                booking["tg_user_id"],
                document=doc,
                caption="📅 Обновлённый визит для календаря",
            )
        except Exception as e:
            print("[ICS_SEND_MOVE_ERROR]", e)

    else:
        await cq.message.reply("❗️Не удалось перенести. Попробуйте другой слот.")

@router_admin.callback_query(F.data.startswith("adm:cancel:"))
async def adm_cancel(cq: CallbackQuery):
    await safe_cb_answer(cq)
    if not is_admin(cq.from_user.id):
        await cq.message.answer("⛔ Доступ только для админов.")
        return
        
    booking_id = int(cq.data.split(":")[2])
    
    # Get booking data before cancellation
    conn = db_connect(); cur = conn.cursor()
    try:
        cur.execute("SELECT tg_user_id, date, time, name, phone, car, service_type FROM bookings WHERE id=?", (booking_id,))
        row = cur.fetchone()
        if not row:
            await cq.message.reply("Запись не найдена.")
            return
            
        booking_data = {
            'tg_user_id': row['tg_user_id'],
            'date': row['date'],
            'time': row['time'],
            'name': row['name'],
            'phone': row['phone'],
            'car': row['car'],
            'service_type': row['service_type']
        }
        
        # Update booking status to 'canceled' instead of deleting
        cur.execute("UPDATE bookings SET status='canceled', repair_status='canceled' WHERE id=?", (booking_id,))
        conn.commit()
        
        # Sync cancellation to Google Sheets
        try:
            # Delete from Google Sheets
            await gs_append_row(GS_BOOKINGS_SHEET, [
                "CANCELED", 
                datetime.now().isoformat(),
                f"Booking #{booking_id} canceled by admin",
                booking_data['name'],
                booking_data['phone'],
                booking_data['car'],
                booking_data['service_type'],
                booking_data['date'],
                booking_data['time'],
                "ADMIN_CANCELED"
            ])
        except Exception as gs_err:
            logger.error(f"Google Sheets sync error: {gs_err}")
        
        # Add to client history
        add_user_history(
            tg_user_id=booking_data['tg_user_id'],
            event_type='booking_cancelled',
            booking_id=booking_id,
            description=f"Booking cancelled by admin: {booking_data['service_type']} on {booking_data['date']} at {booking_data['time']}"
        )
        
        # Notify client
        try:
            await cq.message.bot.send_message(
                chat_id=booking_data['tg_user_id'],
                text=f"❌ Ваша запись на {fmt_date_ru(booking_data['date'])} в {fmt_time_hhmm(booking_data['time'])} отменена администратором. Если нужно — запишитесь заново или напишите нам в чат.",
                reply_markup=main_reply_kb
            )
        except Exception as e:
            logger.error(f"Client notify cancel error: {e}")
            
        await cq.message.reply(
            "❌ Запись отменена.",
            reply_markup=admin_menu_kb()
        )
        
    except Exception as e:
        logger.error(f"Admin cancel error: {e}")
        conn.rollback()
        await cq.message.reply("❌ Ошибка при отмене записи.")
    finally:
        conn.close()


# =========================
# MAINTENANCE REMINDERS & CALLBACKS
# =========================

@router_misc.callback_query(F.data == "maintenance_booking")
async def maintenance_booking_start(cb: CallbackQuery, state: FSMContext):
    """Start maintenance booking from reminder."""
    await safe_cb_answer(cb)
    
    # Clear state and redirect to booking flow
    await state.clear()
    
    # Pre-fill service type for maintenance
    await state.update_data(service_type="Техническое обслуживание", service_code="maintenance", duration_min=90)
    
    # Check if user profile exists
    ensure_user(cb.from_user.id)
    prof = get_user_profile(cb.from_user.id)
    
    if prof.get('name') and prof.get('phone') and prof.get('car'):
        # Profile complete, use existing data
        await state.update_data(
            name=prof['name'],
            phone=prof['phone'], 
            car=prof['car'],
            vin=prof.get('vin')
        )
        await cb.message.edit_text("🔧 Использую сохранённые данные для записи на ТО.")
        await cb.message.answer("Введите текущий пробег (км) или '-':")
        await state.set_state(BookingFSM.mileage)
    else:
        # Need to collect profile data
        await cb.message.edit_text("🔧 Запись на техническое обслуживание.")
        await cb.message.answer("Введите ваше имя:")
        await state.set_state(BookingFSM.name)

@router_misc.callback_query(F.data == "remind_later")
async def remind_later(cb: CallbackQuery):
    """Snooze maintenance reminder for 1 month."""
    await safe_cb_answer(cb)
    
    try:
        with db_connection() as cur:
            # Update existing reminder to snoozed
            cur.execute("""
                UPDATE maintenance_reminders 
                SET status='snoozed', 
                    next_reminder_date=date('now', '+30 days')
                WHERE tg_user_id=? AND status='sent'
            """, (cb.from_user.id,))
            
        await cb.message.edit_text(
            "⏰ Напомним вам о ТО через месяц.\n\n"
            "Не забывайте о регулярном обслуживании автомобиля для безопасности и надёжности!"
        )
        
        # Log the snooze
        ClientHistoryManager.add_client_event(
            cb.from_user.id,
            'maintenance_reminder_snoozed',
            "Client snoozed maintenance reminder for 1 month"
        )
        
    except Exception as e:
        logger.error(f"Remind later error: {e}")
        await cb.message.answer("❌ Ошибка. Попробуйте ещё раз.")

# Add maintenance service type
SERVICE_TYPES.append(("maintenance", "Техническое обслуживание"))
SERVICE_DURATIONS["maintenance"] = 90

# =========================
# ADDITIONAL ADMIN COMMANDS
# =========================

@router_admin.message(Command("stats"))
async def admin_stats(message: Message):
    """Show detailed business statistics."""
    if not is_admin(message.from_user.id):
        return
    
    try:
        with db_connection() as cur:
            # Revenue statistics (bookings)
            cur.execute("""
                SELECT 
                    COUNT(*) as total_bookings,
                    SUM(CASE WHEN total_cost IS NOT NULL THEN total_cost ELSE 0 END) as total_revenue,
                    AVG(CASE WHEN total_cost IS NOT NULL THEN total_cost ELSE 0 END) as avg_revenue,
                    COUNT(CASE WHEN repair_status='done' THEN 1 END) as completed_jobs
                FROM bookings
                WHERE date >= date('now', '-30 days')
            """)
            monthly_stats = cur.fetchone()
            
            # Parts revenue statistics
            cur.execute("""
                SELECT 
                    COUNT(*) as total_parts,
                    SUM(CASE WHEN final_price IS NOT NULL THEN final_price ELSE 0 END) as parts_revenue,
                    AVG(CASE WHEN final_price IS NOT NULL THEN final_price ELSE 0 END) as avg_parts_price,
                    COUNT(CASE WHEN status IN ('delivered', 'closed') THEN 1 END) as completed_parts
                FROM parts_requests
                WHERE created_at >= date('now', '-30 days')
            """)
            parts_stats = cur.fetchone()
            
            # Service type breakdown
            cur.execute("""
                SELECT service_type, COUNT(*) as count
                FROM bookings 
                WHERE date >= date('now', '-30 days')
                GROUP BY service_type
                ORDER BY count DESC
            """)
            service_breakdown = cur.fetchall()
            
            # Top clients
            cur.execute("""
                SELECT u.name, u.phone, COUNT(b.id) as visits, 
                       SUM(CASE WHEN b.total_cost IS NOT NULL THEN b.total_cost ELSE 0 END) as spent
                FROM users u
                JOIN bookings b ON u.uid = b.tg_user_id
                WHERE b.date >= date('now', '-30 days')
                GROUP BY u.uid, u.name, u.phone
                ORDER BY spent DESC
                LIMIT 5
            """)
            top_clients = cur.fetchall()
            
        # Format statistics
        bookings_revenue = monthly_stats['total_revenue'] or 0
        parts_revenue = parts_stats['parts_revenue'] or 0
        total_revenue = bookings_revenue + parts_revenue
        
        stats_text = (
            f"📈 <b>Статистика за 30 дней</b>\n\n"
            f"💰 <b>Выручка:</b>\n"
            f"• Услуги: {money_rub(bookings_revenue)}\n"
            f"• Запчасти: {money_rub(parts_revenue)}\n"
            f"• Общая: {money_rub(total_revenue)}\n\n"
            f"📋 <b>Объём работ:</b>\n"
            f"• Всего записей: {monthly_stats['total_bookings']}\n"
            f"• Завершенных: {monthly_stats['completed_jobs']}\n"
            f"• Всего заявок на запчасти: {parts_stats['total_parts']}\n"
            f"• Закрытых заявок: {parts_stats['completed_parts']}\n\n"
            f"📈 <b>Средние показатели:</b>\n"
            f"• Чек услуги: {money_rub(monthly_stats['avg_revenue'] or 0)}\n"
            f"• Чек запчасти: {money_rub(parts_stats['avg_parts_price'] or 0)}\n\n"
        )
        
        if service_breakdown:
            stats_text += "🔧 <b>По типам услуг:</b>\n"
            for service in service_breakdown:
                stats_text += f"• {service['service_type']}: {service['count']}\n"
            stats_text += "\n"
        
        if top_clients:
            stats_text += "🏆 <b>ТОП-5 клиентов:</b>\n"
            for i, client in enumerate(top_clients, 1):
                stats_text += f"{i}. {client['name']} — {money_rub(client['spent'])} ({client['visits']} визитов)\n"
        
        await message.answer(stats_text)
        
    except Exception as e:
        logger.error(f"Admin stats error: {e}")
        await message.answer("❌ Ошибка при загрузке статистики.")

@router_admin.message(Command("search_client"))
async def search_client(message: Message):
    """Search for clients by name or phone."""
    if not is_admin(message.from_user.id):
        return
    
    query = message.text.replace('/search_client', '').strip()
    if not query:
        await message.answer("🔍 Использование: /search_client Имя или телефон")
        return
    
    try:
        # Sanitize search query
        query = sanitize_input(query, 50)
        
        with db_connection() as cur:
            cur.execute("""
                SELECT u.uid, u.name, u.phone, u.car, u.vin,
                       COUNT(b.id) as total_bookings,
                       MAX(b.date) as last_visit
                FROM users u
                LEFT JOIN bookings b ON u.uid = b.tg_user_id
                WHERE u.name LIKE ? OR u.phone LIKE ?
                GROUP BY u.uid
                ORDER BY last_visit DESC
                LIMIT 10
            """, (f"%{query}%", f"%{query}%"))
            
            results = cur.fetchall()
            
        if not results:
            await message.answer(f"🔍 Клиенты по запросу '{query}' не найдены.")
            return
        
        await message.answer(f"🔍 Найдено {len(results)} клиентов:")
        
        for client in results:
            client_text = (
                f"👤 <b>{client['name'] or 'Неизвестно'}</b>\n"
                f"📞 {client['phone'] or '—'}\n"
                f"🚗 {client['car'] or '—'}\n"
                f"📊 Посещений: {client['total_bookings']}\n"
                f"📅 Последний визит: {fmt_date_ru(client['last_visit']) if client['last_visit'] else 'Никогда'}"
            )
            
            kb = InlineKeyboardBuilder()
            kb.button(text="📄 Полная история", callback_data=f"client_history:{client['uid']}")
            kb.adjust(1)
            
            await message.answer(client_text, reply_markup=kb.as_markup())
            
    except Exception as e:
        logger.error(f"Client search error: {e}")
        await message.answer("❌ Ошибка поиска. Попробуйте ещё раз.")

# 1) Релей: ответы клиента (ForceReply) → всем админам, с кнопкой «Ответить»
@router_misc.message(F.reply_to_message & ~F.from_user.id.in_(ADMIN_CHAT_IDS))
async def relay_client_message(m: Message, state: FSMContext):
    uid = m.from_user.id
    uname = f"{m.from_user.full_name} (@{m.from_user.username or '—'})"
    text = (m.text or "").strip()

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="↩️ Ответить", callback_data=f"adm:rstart:{uid}")
    ]])

    # пересылаем всем админам
    for admin_id in ADMIN_CHAT_IDS:
        try:
            await m.bot.send_message(
                admin_id,
                f"✉️ Сообщение от клиента {uname} (id={uid}):\n\n{text}",
                reply_markup=kb
            )
        except Exception as e:
            print("[RELAY_TO_ADMIN_FAIL]", admin_id, e)

    await m.answer("Спасибо! Сообщение передано администратору 👌", reply_markup=main_reply_kb)


# 2) Мои записи (как было) - removed duplicate handler, using global menu interceptor
# @router_misc.message(F.text == "📅 Мои записи")
async def my_bookings(m: Message):
    conn = db_connect(); cur = conn.cursor()
    cur.execute(
        """
        SELECT id, date, time, service_type, COALESCE(status,'new') as status, repair_status, total_cost, car, vin, mileage
        FROM bookings
        WHERE tg_user_id=? AND datetime(date || ' ' || time) >= datetime('now')
        ORDER BY date, time LIMIT 30
        """,
        (m.from_user.id,)
    )
    rows = cur.fetchall(); conn.close()
    if not rows:
        return await m.answer("У вас нет предстоящих записей.", reply_markup=main_reply_kb)
    await m.answer("Ваши ближайшие записи:", reply_markup=main_reply_kb)
    for r in rows:
        status_badge = BOOKING_STATUS_BADGE.get(r['status'], r['status'])
        repair_badge = REPAIR_STATUS_BADGE.get(r['repair_status'], r['repair_status'])
        cost_line = f"\n💳 Сумма: {money_rub(r['total_cost'])}" if r['total_cost'] else ""
        text = (
            f"🗓 <b>{fmt_date_ru(r['date'])} • {fmt_time_hhmm(r['time'])}</b>\n"
            f"#{r['id']} • {r['service_type']}\n"
            f"🚗 {r['car']}\n"
            f"VIN: {r['vin'] or '—'} • Пробег: {r['mileage'] or '—'}\n"
            f"{status_badge}  |  Ремонт: {repair_badge}"
            f"{cost_line}"
        )
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="🗓 Попросить перенести", callback_data=f"usr:reqmove:{r['id']}"))
        kb.row(InlineKeyboardButton(text="❌ Отменить", callback_data=f"usr:cancel:{r['id']}"))
        await m.answer(text, reply_markup=kb.as_markup())


@router_misc.callback_query(F.data.startswith("usr:reqmove:"))
async def usr_request_move(cq: CallbackQuery):
    await safe_cb_answer(cq)
    booking_id = int(cq.data.split(":")[2])
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT date, time FROM bookings WHERE id=? AND tg_user_id=?", (booking_id, cq.from_user.id))
    row = cur.fetchone(); conn.close()
    if not row:
        return await cq.message.answer("Запись не найдена.")
    note = f"🙋‍♂️ Пользователь @{cq.from_user.username or cq.from_user.id} просит перенести запись #{booking_id} ({row['date']} {row['time']})."
    for admin_id in ADMIN_CHAT_IDS:
        try:
            kb = InlineKeyboardBuilder()
            kb.row(InlineKeyboardButton(text="🗓 Перенести", callback_data=f"adm:move:{booking_id}"))
            await cq.message.bot.send_message(admin_id, note, reply_markup=kb.as_markup())
        except Exception as e:
            print("[USR_REQMOVE_NOTIFY_ERROR]", e)
    await cq.message.answer("Запрос на перенос отправлен администратору. Мы напишем вам в чате.", reply_markup=main_reply_kb)


@router_misc.callback_query(F.data.startswith("usr:cancel:"))
async def usr_cancel(cq: CallbackQuery):
    await safe_cb_answer(cq)
    booking_id = int(cq.data.split(":")[2])
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT date, time FROM bookings WHERE id=? AND tg_user_id=?", (booking_id, cq.from_user.id))
    row = cur.fetchone(); conn.close()
    if not row:
        return await cq.message.answer("Запись не найдена.")
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="Да, отменить", callback_data=f"usr:cancel_yes:{booking_id}"),
        InlineKeyboardButton(text="Нет", callback_data=f"usr:cancel_no")
    )
    await cq.message.answer(f"Отменить запись #{booking_id} от {row['date']} {row['time']}?", reply_markup=kb.as_markup())


@router_misc.callback_query(F.data.startswith("usr:cancel_yes:"))
async def usr_cancel_yes(cq: CallbackQuery):
    await safe_cb_answer(cq)
    booking_id = int(cq.data.split(":")[2])
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT date, time FROM bookings WHERE id=? AND tg_user_id=?", (booking_id, cq.from_user.id))
    row = cur.fetchone()
    if not row:
        conn.close(); return await cq.message.answer("Запись не найдена или уже отменена.")
    cur.execute("DELETE FROM bookings WHERE id=?", (booking_id,))
    conn.commit(); conn.close()
    await cq.message.answer("Ваша запись отменена. Если нужно — запишитесь заново.", reply_markup=main_reply_kb)
    for admin_id in ADMIN_CHAT_IDS:
        try:
            await cq.message.bot.send_message(admin_id, f"❌ Клиент отменил запись #{booking_id} ({row['date']} {row['time']}).")
        except Exception as e:
            print("[USR_CANCEL_NOTIFY_ERROR]", e)


@router_misc.callback_query(F.data == "usr:cancel_no")
async def usr_cancel_no(cq: CallbackQuery):
    await safe_cb_answer(cq)
    await cq.message.answer("Ок, запись не отменяли.", reply_markup=main_reply_kb)


# AI (как было)
class AiFSM(StatesGroup):
    chat = State()

# Photo documentation states
class PhotoUploadStates(StatesGroup):
    waiting_photo_type = State()
    waiting_photo = State()
    waiting_caption = State()

# Document management states  
class DocumentStates(StatesGroup):
    waiting_doc_type = State()

# Broadcast states
class BroadcastStates(StatesGroup):
    waiting_message_type = State()
    waiting_text = State()
    waiting_photo = State()
    waiting_caption = State()
    confirm_send = State()

# Removed duplicate handler - using global menu interceptor
# @router_misc.message(F.text == "🧠 Помощник")
async def ai_start(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(AiFSM.chat)
    await m.answer(
        "Я ассистент автосервиса. Спросите о записях, услугах, как добраться, что входит в диагностику и т.д.\n"
        "Чтобы выйти — напишите «меню».",
        reply_markup=main_reply_kb
    )

@router_misc.message(AiFSM.chat, F.text)
async def ai_chat(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    if text.lower() in {"меню","выход"}:
        await state.clear()
        return await m.answer("Готово. Выберите действие из меню ниже.", reply_markup=main_reply_kb)
    name = get_user_profile(m.from_user.id).get("name")
    reply = await ai_answer(text, name)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="↩ В меню", callback_data="back_to_menu"))
    if reply:
        await state.update_data(last_q=text, last_a=reply)
        await m.answer(reply, reply_markup=kb.as_markup())
    else:
        await state.update_data(last_q=text, last_a=None)
        await m.answer(
            "Ассистент сейчас недоступен. Могу передать ваш вопрос администратору.",
            reply_markup=kb.as_markup()
        )

# Fallback
@router_misc.message(StateFilter(None))
async def fallback(message: Message, state: FSMContext):
    is_command = bool(message.text and message.text.startswith("/"))
    if is_command or (message.text in MENU_TEXTS) or message.reply_to_message:
        return
    ensure_user(message.from_user.id)
    await message.answer("Выберите действие из меню ниже.", reply_markup=main_reply_kb)

# =========================
# PHOTO DOCUMENTATION HANDLERS
# =========================

@router_admin.message(Command("photos"))
async def admin_photos_menu(message: Message):
    """Admin menu for photo documentation."""
    if message.from_user.id not in ADMIN_CHAT_IDS:
        return await message.answer("⛔ Доступ только для админов.")
    
    kb = InlineKeyboardBuilder()
    kb.button(text="📸 Добавить фото", callback_data="admin_add_photo")
    kb.button(text="🖼️ Посмотреть фото", callback_data="admin_view_photos")
    kb.button(text="📋 Генерировать отчет", callback_data="admin_generate_report")
    kb.adjust(1)
    
    await message.answer(
        "📸 <b>Фотодокументация</b>\n\n"
        "Выберите действие:",
        reply_markup=kb.as_markup()
    )

@router_admin.callback_query(F.data == "admin_add_photo")
async def admin_add_photo_start(cb: CallbackQuery, state: FSMContext):
    """Start photo upload process."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    
    # Get recent bookings for selection
    with db_connection() as cur:
        cur.execute("""
            SELECT id, name, phone, car, service_type, date, time
            FROM bookings 
            WHERE date >= date('now', '-7 days')
            ORDER BY date DESC, time DESC
            LIMIT 10
        """)
        recent_bookings = cur.fetchall()
    
    if not recent_bookings:
        return await cb.message.answer("Нет недавних записей для добавления фото.")
    
    kb = InlineKeyboardBuilder()
    for booking in recent_bookings:
        text = f"#{booking['id']} {booking['name']} - {booking['car']} ({fmt_date_ru(booking['date'])})"
        kb.button(text=text, callback_data=f"select_booking_photo:{booking['id']}")
    kb.adjust(1)
    
    await cb.message.answer(
        "📸 <b>Выберите запись для добавления фото:</b>",
        reply_markup=kb.as_markup()
    )

@router_admin.callback_query(F.data.startswith("select_booking_photo:"))
async def select_booking_for_photo(cb: CallbackQuery, state: FSMContext):
    """Select booking and photo type."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    booking_id = int(cb.data.split(":")[1])
    await cb.answer()
    
    # Save booking_id to state
    await state.update_data(booking_id=booking_id)
    await state.set_state(PhotoUploadStates.waiting_photo_type)
    
    # Show photo type selection
    kb = InlineKeyboardBuilder()
    for photo_type, display_name in PhotoDocumentationManager.PHOTO_TYPES.items():
        kb.button(text=display_name, callback_data=f"photo_type:{photo_type}")
    kb.adjust(2)
    
    await cb.message.answer(
        f"📸 <b>Выбрана запись #{booking_id}</b>\n\n"
        "Выберите тип фото:",
        reply_markup=kb.as_markup()
    )

@router_admin.callback_query(PhotoUploadStates.waiting_photo_type, F.data.startswith("photo_type:"))
async def select_photo_type(cb: CallbackQuery, state: FSMContext):
    """Select photo type and request photo."""
    photo_type = cb.data.split(":")[1]
    await cb.answer()
    
    # Save photo type to state
    await state.update_data(photo_type=photo_type)
    await state.set_state(PhotoUploadStates.waiting_photo)
    
    type_name = PhotoDocumentationManager.PHOTO_TYPES.get(photo_type, photo_type)
    
    # Create updated keyboard with current selection highlighted and option to change
    kb = InlineKeyboardBuilder()
    for p_type, display_name in PhotoDocumentationManager.PHOTO_TYPES.items():
        if p_type == photo_type:
            kb.button(text=f"✅ {display_name}", callback_data=f"photo_type:{p_type}")
        else:
            kb.button(text=display_name, callback_data=f"photo_type:{p_type}")
    kb.button(text="❌ Отменить", callback_data="cancel_photo_upload")
    kb.adjust(2)
    
    try:
        await cb.message.edit_text(
            f"📸 <b>Выбрано: {type_name}</b>\n\n"
            "Отправьте фотографию (или несколько фото по очереди):\n\n"
            "💡 Чтобы изменить тип фото, нажмите на другую кнопку выше.",
            reply_markup=kb.as_markup()
        )
    except Exception:
        await cb.message.answer(
            f"📸 <b>Выбрано: {type_name}</b>\n\n"
            "Отправьте фотографию (или несколько фото по очереди):\n\n"
            "💡 Чтобы изменить тип фото, нажмите на другую кнопку выше.",
            reply_markup=kb.as_markup()
        )

# Allow changing photo type even when waiting for photo
@router_admin.callback_query(PhotoUploadStates.waiting_photo, F.data.startswith("photo_type:"))
async def change_photo_type(cb: CallbackQuery, state: FSMContext):
    """Allow changing photo type while waiting for photo."""
    # Reuse the same logic as initial selection
    await select_photo_type(cb, state)

@router_admin.callback_query(F.data == "cancel_photo_upload")
async def cancel_photo_upload(cb: CallbackQuery, state: FSMContext):
    """Cancel photo upload process."""
    await cb.answer()
    await state.clear()
    
    try:
        await cb.message.edit_text(
            "❌ <b>Загрузка фото отменена</b>\n\n"
            "Возвращаемся в меню фотодокументации."
        )
    except Exception:
        await cb.message.answer(
            "❌ <b>Загрузка фото отменена</b>\n\n"
            "Возвращаемся в меню фотодокументации."
        )
    
    # Return to photo management menu
    kb = InlineKeyboardBuilder()
    kb.button(text="📸 Добавить фото", callback_data="admin_add_photo")
    kb.button(text="🖼️ Посмотреть фото", callback_data="admin_view_photos")
    kb.button(text="📋 Генерировать отчет", callback_data="admin_generate_report")
    kb.adjust(1)
    
    await cb.message.answer(
        "📸 <b>Фотодокументация</b>\n\n"
        "Выберите действие:",
        reply_markup=kb.as_markup()
    )

@router_admin.message(PhotoUploadStates.waiting_photo, F.photo)
async def receive_photo(message: Message, state: FSMContext):
    """Receive and save photo."""
    data = await state.get_data()
    booking_id = data['booking_id']
    photo_type = data['photo_type']
    
    # Get the largest photo
    photo = message.photo[-1]
    
    # Get booking info for user_id
    with db_connection() as cur:
        cur.execute("SELECT tg_user_id FROM bookings WHERE id = ?", (booking_id,))
        booking = cur.fetchone()
        
        if not booking:
            await message.answer("Ошибка: запись не найдена")
            await state.clear()
            return
        
        tg_user_id = booking['tg_user_id']
    
    # Save photo
    photo_id = PhotoDocumentationManager.save_photo(
        booking_id=booking_id,
        tg_user_id=tg_user_id,
        photo_type=photo_type,
        file_id=photo.file_id,
        file_unique_id=photo.file_unique_id,
        caption=message.caption or "",
        uploaded_by=message.from_user.id
    )
    
    if photo_id:
        type_name = PhotoDocumentationManager.PHOTO_TYPES.get(photo_type, photo_type)
        
        # Create control keyboard
        kb = InlineKeyboardBuilder()
        # Photo type change buttons
        for p_type, display_name in PhotoDocumentationManager.PHOTO_TYPES.items():
            if p_type == photo_type:
                kb.button(text=f"✅ {display_name}", callback_data=f"photo_type:{p_type}")
            else:
                kb.button(text=display_name, callback_data=f"photo_type:{p_type}")
        # Control buttons
        kb.button(text="✅ Завершить", callback_data="finish_photo_upload")
        kb.button(text="❌ Отменить", callback_data="cancel_photo_upload")
        kb.adjust(2)
        
        await message.answer(
            f"✅ <b>Фото сохранено!</b>\n\n"
            f"🏷️ Тип: {type_name}\n"
            f"📋 Запись: #{booking_id}\n\n"
            f"📸 Можете отправить еще фото того же типа\n"
            f"🔄 Или изменить тип фото, нажав на кнопку выше",
            reply_markup=kb.as_markup()
        )
    else:
        await message.answer("❌ Ошибка сохранения фото. Попробуйте еще раз.")

@router_admin.callback_query(F.data == "finish_photo_upload")
async def finish_photo_upload_callback(cb: CallbackQuery, state: FSMContext):
    """Finish photo upload process via button."""
    await cb.answer()
    await state.clear()
    
    try:
        await cb.message.edit_text(
            "✅ <b>Загрузка фото завершена!</b>\n\n"
            "Фотодокументация сохранена в базе данных."
        )
    except Exception:
        await cb.message.answer(
            "✅ <b>Загрузка фото завершена!</b>\n\n"
            "Фотодокументация сохранена в базе данных."
        )

@router_admin.message(PhotoUploadStates.waiting_photo, F.text)
async def handle_photo_text_commands(message: Message, state: FSMContext):
    """Handle specific text commands during photo upload."""
    text = message.text.lower().strip() if message.text else ""
    
    # Only respond to specific completion commands
    if text in ['готово', 'стоп', 'завершить', 'done', 'finish']:
        await state.clear()
        await message.answer(
            "✅ <b>Загрузка фото завершена!</b>\n\n"
            "Фотодокументация сохранена в базе данных.",
            reply_markup=main_reply_kb
        )
    else:
        # For any other text, just remind about photo upload
        data = await state.get_data()
        photo_type = data.get('photo_type', 'unknown')
        type_name = PhotoDocumentationManager.PHOTO_TYPES.get(photo_type, photo_type)
        
        await message.answer(
            f"📸 Ожидаю фотографию для категории: <b>{type_name}</b>\n\n"
            "💡 Используйте кнопки выше для смены типа фото или завершения."
        )

# Client photo viewing
@router_base.message(F.text == "🖼️ Мои фото")
async def view_client_photos(message: Message):
    """Show client's photo gallery."""
    photos = PhotoDocumentationManager.get_client_photos(message.from_user.id, limit=20)
    
    if not photos:
        return await message.answer(
            "🖼️ У вас пока нет фотодокументации.\n\n"
            "Фото будут добавляться автоматически после обслуживания."
        )
    
    # Group photos by booking
    bookings_photos = {}
    for photo in photos:
        booking_id = photo['booking_id']
        if booking_id not in bookings_photos:
            bookings_photos[booking_id] = []
        bookings_photos[booking_id].append(photo)
    
    # Send photos grouped by booking
    for booking_id, booking_photos in list(bookings_photos.items())[:5]:  # Limit to 5 recent bookings
        first_photo = booking_photos[0]
        header = f"📋 <b>Запись #{booking_id}</b>\n"
        if first_photo['service_type']:
            header += f"🔧 {first_photo['service_type']}\n"
        if first_photo['date']:
            header += f"📅 {fmt_date_ru(first_photo['date'])}\n"
        header += f"🚗 {first_photo['car'] or 'Не указано'}\n\n"
        
        await message.answer(header)
        
        # Send photos with captions
        for photo in booking_photos[:10]:  # Limit to 10 photos per booking
            try:
                photo_type_name = PhotoDocumentationManager.PHOTO_TYPES.get(photo['photo_type'], photo['photo_type'])
                caption = f"{photo_type_name}"
                if photo['caption']:
                    caption += f"\n{photo['caption']}"
                
                await message.bot.send_photo(
                    chat_id=message.chat.id,
                    photo=photo['file_id'],
                    caption=caption
                )
            except Exception as e:
                logger.error(f"Error sending photo {photo['id']}: {e}")

# =========================
# DOCUMENT GENERATION HANDLERS  
# =========================

@router_admin.callback_query(F.data == "admin_generate_report")
async def admin_generate_report_start(cb: CallbackQuery):
    """Start report generation process."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    
    # Get recent completed bookings
    with db_connection() as cur:
        cur.execute("""
            SELECT id, name, phone, car, service_type, date, time, repair_status
            FROM bookings 
            WHERE repair_status = 'done'
            AND date >= date('now', '-30 days')
            ORDER BY date DESC
            LIMIT 15
        """)
        completed_bookings = cur.fetchall()
    
    if not completed_bookings:
        return await cb.message.answer("Нет завершенных работ за последние 30 дней.")
    
    kb = InlineKeyboardBuilder()
    for booking in completed_bookings:
        text = f"#{booking['id']} {booking['name']} - {booking['service_type']} ({fmt_date_ru(booking['date'])})"
        kb.button(text=text, callback_data=f"generate_report:{booking['id']}")
    kb.adjust(1)
    
    await cb.message.answer(
        "📋 <b>Выберите запись для генерации отчета:</b>",
        reply_markup=kb.as_markup()
    )

@router_admin.callback_query(F.data.startswith("generate_report:"))
async def generate_service_report(cb: CallbackQuery, state: FSMContext):
    """Generate service report with options for standard or custom."""
    booking_id = int(cb.data.split(":")[1])
    await cb.answer()
    
    # Store booking ID in state
    await state.update_data(booking_id=booking_id)
    
    # Offer report type selection
    kb = InlineKeyboardBuilder()
    kb.button(text="📋 Стандартный отчет", callback_data=f"report_type:standard:{booking_id}")
    kb.button(text="📝 Детальный отчет", callback_data=f"report_type:custom:{booking_id}")
    kb.adjust(1)
    
    await cb.message.answer(
        "📋 <b>Выберите тип отчета:</b>\n\n"
        "• <b>Стандартный</b> - базовая информация о выполненной услуге\n"
        "• <b>Детальный</b> - подробное описание работ, запчастей и примечаний",
        reply_markup=kb.as_markup()
    )

# Report type selection handler
@router_admin.callback_query(F.data.startswith("report_type:"))
async def select_report_type(cb: CallbackQuery, state: FSMContext):
    """Handle report type selection."""
    _, report_type, booking_id = cb.data.split(":")
    booking_id = int(booking_id)
    await cb.answer()
    
    if report_type == "standard":
        # Generate standard report immediately
        report_content = DocumentManager.create_service_report(booking_id, cb.from_user.id)
        
        if report_content == "Запись не найдена":
            return await cb.message.answer("❌ Ошибка: запись не найдена")
        
        await cb.message.answer(report_content)
        await send_report_photos_and_options(cb.message, booking_id)
        
    elif report_type == "custom":
        # Start custom report creation process
        await state.update_data(booking_id=booking_id)
        await cb.message.answer(
            "🛠 <b>Создание детального отчета</b>\n\n"
            "📝 Укажите подробное описание выполненных работ:\n\n"
            "<i>Пример: Замена масла и масляного фильтра, диагностика тормозной системы, регулировка развал-схождения</i>"
        )
        await state.set_state(CustomReportFSM.repair_works)

# Custom report FSM handlers
@router_admin.message(CustomReportFSM.repair_works, F.text)
async def custom_report_repair_works(message: Message, state: FSMContext):
    """Collect repair works description."""
    repair_works = message.text.strip()
    await state.update_data(repair_works=repair_works)
    
    await message.answer(
        "🔧 <b>Описание работ принято!</b>\n\n"
        "📦 Теперь укажите использованные запчасти и материалы:\n\n"
        "<i>Пример: Масло моторное 5W-30 (4л), фильтр масляный Mann W75/3, тормозная жидкость DOT4 (0.5л)</i>"
    )
    await state.set_state(CustomReportFSM.parts_used)

@router_admin.message(CustomReportFSM.parts_used, F.text)
async def custom_report_parts_used(message: Message, state: FSMContext):
    """Collect parts and materials description."""
    parts_used = message.text.strip()
    await state.update_data(parts_used=parts_used)
    
    await message.answer(
        "📦 <b>Запчасти и материалы записаны!</b>\n\n"
        "📝 Добавьте дополнительные примечания и рекомендации:\n\n"
        "<i>Пример: Рекомендуется замена тормозных колодок через 5000 км, следующее ТО через 10000 км</i>"
    )
    await state.set_state(CustomReportFSM.notes)

@router_admin.message(CustomReportFSM.notes, F.text)
async def custom_report_notes(message: Message, state: FSMContext):
    """Collect additional notes and generate report."""
    notes = message.text.strip()
    data = await state.get_data()
    
    booking_id = data['booking_id']
    repair_works = data['repair_works']
    parts_used = data['parts_used']
    
    # Generate custom report
    report_content = DocumentManager.create_custom_service_report(
        booking_id, repair_works, parts_used, notes, message.from_user.id
    )
    
    if report_content == "Запись не найдена":
        await message.answer("❌ Ошибка: запись не найдена")
        await state.clear()
        return
    
    await message.answer("✅ <b>Детальный отчет создан!</b>\n\n" + report_content)
    await send_report_photos_and_options(message, booking_id)
    await state.clear()

# Helper function to send photos and options
async def send_report_photos_and_options(message, booking_id: int):
    """Send report photos and client sending options."""
    photos = PhotoDocumentationManager.get_booking_photos(booking_id)
    
    if photos:
        await message.answer(f"📸 <b>Приложенные фотографии ({len(photos)} шт.):</b>")
        
        for photo in photos[:5]:  # Limit to 5 photos
            try:
                photo_type_name = PhotoDocumentationManager.PHOTO_TYPES.get(photo['photo_type'], photo['photo_type'])
                caption = f"{photo_type_name}"
                if photo['caption']:
                    caption += f"\n{photo['caption']}"
                
                await message.bot.send_photo(
                    chat_id=message.chat.id,
                    photo=photo['file_id'],
                    caption=caption
                )
            except Exception as e:
                logger.error(f"Error sending report photo {photo['id']}: {e}")
    
    # Option to send to client
    kb = InlineKeyboardBuilder()
    kb.button(text="📨 Отправить клиенту", callback_data=f"send_report_to_client:{booking_id}")
    kb.adjust(1)
    
    await message.answer(
        "✅ <b>Отчет готов!</b>",
        reply_markup=kb.as_markup()
    )

# Send report to client handler
@router_admin.callback_query(F.data.startswith("send_report_to_client:"))
async def send_report_to_client(cb: CallbackQuery):
    """Send generated report to client."""
    booking_id = int(cb.data.split(":")[1])
    await cb.answer()
    
    # Get booking and client info
    with db_connection() as cur:
        cur.execute(
            "SELECT tg_user_id, name FROM bookings WHERE id = ?",
            (booking_id,)
        )
        booking = cur.fetchone()
        
        if not booking:
            return await cb.message.answer("❌ Ошибка: запись не найдена")
    
    # Generate and send report to client (use standard report for client)
    report_content = DocumentManager.create_service_report(booking_id, cb.from_user.id)
    
    try:
        # Send report to client
        await cb.message.bot.send_message(
            chat_id=booking['tg_user_id'],
            text=f"📋 <b>Отчет о выполненных работах</b>\n\n{report_content}"
        )
        
        # Send photos to client
        photos = PhotoDocumentationManager.get_booking_photos(booking_id)
        if photos:
            for photo in photos:
                try:
                    photo_type_name = PhotoDocumentationManager.PHOTO_TYPES.get(photo['photo_type'], photo['photo_type'])
                    caption = f"{photo_type_name}"
                    if photo['caption']:
                        caption += f"\n{photo['caption']}"
                    
                    await cb.message.bot.send_photo(
                        chat_id=booking['tg_user_id'],
                        photo=photo['file_id'],
                        caption=caption
                    )
                except Exception as e:
                    logger.error(f"Error sending photo to client: {e}")
        
        await cb.message.answer(
            f"✅ <b>Отчет отправлен клиенту!</b>\n\n"
            f"👤 {booking['name']}\n"
            f"📋 Запись #{booking_id}"
        )
        
        # Add to client history if possible
        try:
            add_user_history(
                booking['tg_user_id'],
                'report_sent',
                booking_id=booking_id,
                description=f"Service report sent for booking #{booking_id}"
            )
        except Exception:
            pass
        
    except Exception as e:
        logger.error(f"Error sending report to client: {e}")
        await cb.message.answer("❌ Ошибка отправки клиенту. Проверьте логи.")

# Admin menu callback handlers
@router_admin.callback_query(F.data == "admin_stats")
async def admin_stats_callback(cb: CallbackQuery):
    """Statistics via callback."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    # Call existing stats function
    fake_message = type('Message', (), {
        'from_user': cb.from_user,
        'answer': cb.message.answer
    })()
    await admin_stats(fake_message)

@router_admin.callback_query(F.data == "admin_clients")
async def admin_clients_callback(cb: CallbackQuery):
    """Clients database via callback."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    # Call existing clients list function
    fake_message = type('Message', (), {
        'from_user': cb.from_user,
        'answer': cb.message.answer
    })()
    await admin_clients_list(fake_message)

# =========================
# ENHANCED BROADCAST FUNCTIONALITY
# =========================

@router_admin.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_start(cb: CallbackQuery, state: FSMContext):
    """Start broadcast message creation."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    await state.set_state(BroadcastStates.waiting_message_type)
    
    kb = InlineKeyboardBuilder()
    kb.button(text="📝 Только текст", callback_data="broadcast_type:text")
    kb.button(text="📸 Фото + текст", callback_data="broadcast_type:photo")
    kb.button(text="❌ Отмена", callback_data="broadcast_cancel")
    kb.adjust(1)
    
    await cb.message.answer(
        "📢 <b>Создание рассылки</b>\n\n"
        "Выберите тип сообщения:",
        reply_markup=kb.as_markup()
    )

@router_admin.callback_query(BroadcastStates.waiting_message_type, F.data.startswith("broadcast_type:"))
async def select_broadcast_type(cb: CallbackQuery, state: FSMContext):
    """Select broadcast type (text or photo)."""
    broadcast_type = cb.data.split(":")[1]
    await cb.answer()
    
    await state.update_data(broadcast_type=broadcast_type)
    
    if broadcast_type == "text":
        await state.set_state(BroadcastStates.waiting_text)
        await cb.message.answer(
            "📝 <b>Текстовая рассылка</b>\n\n"
            "Напишите текст сообщения для рассылки:"
        )
    else:  # photo
        await state.set_state(BroadcastStates.waiting_photo)
        await cb.message.answer(
            "📸 <b>Фото рассылка</b>\n\n"
            "Отправьте фотографию:"
        )

@router_admin.callback_query(F.data == "broadcast_cancel")
async def cancel_broadcast(cb: CallbackQuery, state: FSMContext):
    """Cancel broadcast creation."""
    await cb.answer()
    await state.clear()
    
    await cb.message.answer(
        "❌ <b>Рассылка отменена</b>\n\n"
        "Возвращаемся в админ-меню.",
        reply_markup=admin_menu_kb()
    )

@router_admin.message(BroadcastStates.waiting_text, F.text)
async def receive_broadcast_text(message: Message, state: FSMContext):
    """Receive text for broadcast."""
    text = message.text.strip()
    
    if len(text) > 4000:
        return await message.answer(
            "❌ Текст слишком длинный. Максимум 4000 символов."
        )
    
    await state.update_data(broadcast_text=text)
    await state.set_state(BroadcastStates.confirm_send)
    
    # Preview message
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Отправить", callback_data="broadcast_confirm")
    kb.button(text="✏️ Изменить", callback_data="broadcast_type:text")
    kb.button(text="❌ Отмена", callback_data="broadcast_cancel")
    kb.adjust(1)
    
    await message.answer(
        f"🔍 <b>Предпросмотр сообщения:</b>\n\n{text}\n\n"
        "Подтвердите отправку:",
        reply_markup=kb.as_markup()
    )

@router_admin.message(BroadcastStates.waiting_photo, F.photo)
async def receive_broadcast_photo(message: Message, state: FSMContext):
    """Receive photo for broadcast."""
    photo = message.photo[-1]  # Get largest photo
    caption = message.caption or ""
    
    await state.update_data(
        broadcast_photo_id=photo.file_id,
        broadcast_caption=caption
    )
    await state.set_state(BroadcastStates.waiting_caption)
    
    if caption:
        # If caption was provided with photo, go directly to confirmation
        await finalize_photo_broadcast(message, state, caption)
    else:
        # Ask for caption
        await message.answer(
            "📝 <b>Подпись к фото</b>\n\n"
            "Напишите текст, который будет отправлен вместе с фото:\n"
            "(Или отправьте '-' для отправки без текста)"
        )

@router_admin.message(BroadcastStates.waiting_caption, F.text)
async def receive_broadcast_caption(message: Message, state: FSMContext):
    """Receive caption for photo broadcast."""
    caption = message.text.strip() if message.text.strip() != "-" else ""
    await finalize_photo_broadcast(message, state, caption)

async def finalize_photo_broadcast(message: Message, state: FSMContext, caption: str):
    """Finalize photo broadcast with caption."""
    if len(caption) > 1000:
        return await message.answer(
            "❌ Подпись слишком длинная. Максимум 1000 символов."
        )
    
    await state.update_data(broadcast_caption=caption)
    await state.set_state(BroadcastStates.confirm_send)
    
    data = await state.get_data()
    photo_id = data['broadcast_photo_id']
    
    # Preview photo with caption
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Отправить", callback_data="broadcast_confirm")
    kb.button(text="✏️ Изменить текст", callback_data="broadcast_edit_caption")
    kb.button(text="📷 Другое фото", callback_data="broadcast_type:photo")
    kb.button(text="❌ Отмена", callback_data="broadcast_cancel")
    kb.adjust(1)
    
    preview_caption = f"🔍 <b>Предпросмотр фото-рассылки:</b>\n\n{caption}" if caption else "🔍 <b>Предпросмотр фото-рассылки</b>"
    
    await message.answer_photo(
        photo=photo_id,
        caption=preview_caption,
        reply_markup=kb.as_markup()
    )

@router_admin.callback_query(F.data == "broadcast_edit_caption")
async def edit_broadcast_caption(cb: CallbackQuery, state: FSMContext):
    """Edit caption for photo broadcast."""
    await cb.answer()
    await state.set_state(BroadcastStates.waiting_caption)
    
    await cb.message.answer(
        "✏️ <b>Изменение подписи</b>\n\n"
        "Напишите новый текст для фото:\n"
        "(Или отправьте '-' для отправки без текста)"
    )

@router_admin.callback_query(F.data == "broadcast_confirm")
async def confirm_broadcast(cb: CallbackQuery, state: FSMContext):
    """Confirm and send broadcast."""
    await cb.answer()
    
    data = await state.get_data()
    broadcast_type = data.get('broadcast_type')
    
    # Get all active users
    try:
        with db_connection() as cur:
            cur.execute("SELECT uid FROM users WHERE name IS NOT NULL")
            user_ids = [row['uid'] for row in cur.fetchall()]
        
        if not user_ids:
            await cb.message.answer("❌ Нет активных пользователей для рассылки.")
            await state.clear()
            return
        
        await cb.message.answer(f"📤 <b>Начинаю рассылку...</b>\n\n📊 Получателей: {len(user_ids)}")
        
        sent_count = 0
        failed_count = 0
        
        if broadcast_type == "text":
            text = data['broadcast_text']
            
            for user_id in user_ids:
                try:
                    await cb.message.bot.send_message(
                        chat_id=user_id,
                        text=text,
                        reply_markup=main_reply_kb
                    )
                    sent_count += 1
                except Exception as e:
                    logger.error(f"Failed to send broadcast to {user_id}: {e}")
                    failed_count += 1
                
                # Small delay to avoid rate limits
                await asyncio.sleep(0.05)
        
        else:  # photo broadcast
            photo_id = data['broadcast_photo_id']
            caption = data.get('broadcast_caption', '')
            
            for user_id in user_ids:
                try:
                    await cb.message.bot.send_photo(
                        chat_id=user_id,
                        photo=photo_id,
                        caption=caption,
                        reply_markup=main_reply_kb
                    )
                    sent_count += 1
                except Exception as e:
                    logger.error(f"Failed to send photo broadcast to {user_id}: {e}")
                    failed_count += 1
                
                # Small delay to avoid rate limits
                await asyncio.sleep(0.05)
        
        # Report results
        result_text = f"✅ <b>Рассылка завершена!</b>\n\n"
        result_text += f"✅ Отправлено: {sent_count}\n"
        if failed_count > 0:
            result_text += f"❌ Ошибок: {failed_count}"
        
        await cb.message.answer(result_text, reply_markup=admin_menu_kb())
        
    except Exception as e:
        logger.error(f"Broadcast error: {e}")
        await cb.message.answer("❌ Ошибка при выполнении рассылки.")
    
    await state.clear()

# Enhanced booking management
@router_admin.callback_query(F.data.startswith("admin_bookings:"))
async def admin_bookings_category(cb: CallbackQuery):
    """Show bookings by category with enhanced display."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    category = cb.data.split(":")[1]
    await cb.answer()
    
    try:
        with db_connection() as cur:
            # Define queries for different categories
            if category == "upcoming":
                cur.execute("""
                    SELECT id, date, time, name, phone, car, service_type, status, repair_status, 
                           tg_user_id, comment, total_cost, vin, mileage
                    FROM bookings 
                    WHERE date >= date('now') 
                    AND status IN ('new', 'approved') 
                    AND repair_status NOT IN ('done', 'canceled')
                    ORDER BY date, time
                    LIMIT 20
                """)
                title = "📅 <b>Предстоящие записи</b>"
                
            elif category == "in_progress":
                cur.execute("""
                    SELECT id, date, time, name, phone, car, service_type, status, repair_status,
                           tg_user_id, comment, total_cost, vin, mileage
                    FROM bookings 
                    WHERE repair_status = 'in_progress'
                    ORDER BY date, time
                    LIMIT 20
                """)
                title = "🛠 <b>Записи в работе</b>"
                
            elif category == "completed":
                cur.execute("""
                    SELECT id, date, time, name, phone, car, service_type, status, repair_status,
                           tg_user_id, comment, total_cost, vin, mileage
                    FROM bookings 
                    WHERE repair_status = 'done'
                    ORDER BY date DESC, time DESC
                    LIMIT 20
                """)
                title = "✅ <b>Выполненные записи</b>"
                
            elif category == "cancelled":
                cur.execute("""
                    SELECT id, date, time, name, phone, car, service_type, status, repair_status,
                           tg_user_id, comment, total_cost, vin, mileage
                    FROM bookings 
                    WHERE status = 'canceled' OR repair_status = 'canceled'
                    ORDER BY date DESC, time DESC
                    LIMIT 20
                """)
                title = "❌ <b>Отмененные записи</b>"
            else:
                return await cb.message.answer("❌ Неизвестная категория")
            
            bookings = cur.fetchall()
            
        if not bookings:
            await cb.message.answer(f"{title}\n\nЗаписей в данной категории нет.")
            return
            
        # Send header
        await cb.message.answer(f"{title}\n\nВсего найдено: {len(bookings)}")
        
        # Send each booking with appropriate controls
        for booking in bookings:
            await send_formatted_booking(cb.message, dict(booking), category)
            
    except Exception as e:
        logger.error(f"Failed to get bookings by category: {e}")
        await cb.message.answer("❌ Ошибка получения данных")


async def send_formatted_booking(message, booking: dict, category: str):
    """Send beautifully formatted booking with context-appropriate controls."""
    
    # Format booking details
    status_badge = BOOKING_STATUS_BADGE.get(booking.get('status'), '⚪')
    repair_badge = REPAIR_STATUS_BADGE.get(booking.get('repair_status'), '—')
    cost_info = f"\n💰 Стоимость: {money_rub(booking.get('total_cost'))}" if booking.get('total_cost') else ""
    
    text = f"""
🆔 <b>Запись #{booking['id']}</b>

👤 <b>Клиент:</b> {booking.get('name', 'Неизвестно')}
📞 <b>Телефон:</b> {booking.get('phone', '—')}
🚗 <b>Автомобиль:</b> {booking.get('car', '—')}
🔧 <b>Услуга:</b> {booking.get('service_type', '—')}
📅 <b>Дата:</b> {fmt_date_ru(booking['date'])} в {fmt_time_hhmm(booking['time'])}
📄 <b>Статус:</b> {status_badge}
🛠 <b>Ремонт:</b> {repair_badge}{cost_info}
    """
    
    if booking.get('comment'):
        text += f"\n📝 Комментарий: {booking['comment']}"
    
    if booking.get('vin'):
        text += f"\n🔢 VIN: {booking['vin']}"
    
    if booking.get('mileage'):
        text += f"\n📏 Пробег: {booking['mileage']} км"
    
    # Create appropriate control keyboard based on category
    kb = InlineKeyboardBuilder()
    
    if category == "upcoming":
        kb.button(text="✅ Подтвердить", callback_data=f"adm:approve:{booking['id']}")
        kb.button(text="🛠 В работу", callback_data=f"adm:work:{booking['id']}")
        kb.button(text="📅 Перенести", callback_data=f"adm:move:{booking['id']}")
        kb.button(text="⏱ Продолжительность", callback_data=f"extend_time:{booking['id']}")
        kb.button(text="❌ Отменить", callback_data=f"adm:cancel:{booking['id']}")
        kb.adjust(2)
        
    elif category == "in_progress":
        kb.button(text="📋 Генерировать отчет", callback_data=f"generate_report:{booking['id']}")
        kb.button(text="🏁 Завершить (цена)", callback_data=f"adm:done:{booking['id']}")
        kb.button(text="⏱ Продолжительность", callback_data=f"extend_time:{booking['id']}")
        kb.adjust(1)
        
    elif category == "completed":
        kb.button(text="📸 Посмотреть фото", callback_data=f"view_booking_photos:{booking['id']}")
        kb.button(text="📋 Отчет", callback_data=f"generate_report:{booking['id']}")
        kb.adjust(1)
    
    # Add client communication button for all categories
    if category != "cancelled":
        kb.button(text="💬 Ответить клиенту", callback_data=f"adm:rstart:{booking['tg_user_id']}:{booking['id']}")
    
    await message.answer(text, reply_markup=kb.as_markup())

# =========================
# ENHANCED ADMIN MANAGEMENT  
# =========================

@router_admin.callback_query(F.data == "admin_photos")
async def admin_photos_callback(cb: CallbackQuery):
    """Photo documentation via callback."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    # Call existing photos menu function
    fake_message = type('Message', (), {
        'from_user': cb.from_user,
        'answer': cb.message.answer
    })()
    await admin_photos_menu(fake_message)

@router_admin.callback_query(F.data == "admin_free_slots")
async def admin_free_slots_callback(cb: CallbackQuery):
    """Free slots via callback."""
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.answer("⛔ Нет доступа")
    
    await cb.answer()
    
    today = datetime.now(timezone.utc).date()
    lines = []
    
    with db_connection() as cur:
        for i in range(7):
            d = today + timedelta(days=i)
            iso = d.isoformat()
            cur.execute("SELECT time FROM bookings WHERE date=?", (iso,))
            taken = {r['time'] for r in cur.fetchall()}
            free = [t for t in TIME_SLOTS if t not in taken]
            title = f"<b>{human_date(datetime.combine(d, datetime.min.time()))}</b>"
            lines.append(f"{title}\n{', '.join(free) if free else 'Нет свободных слотов'}")
    
    while lines:
        chunk = lines[:10]
        lines = lines[10:]
        await cb.message.answer("\n\n".join(chunk))
# =========================
# ENHANCED REMINDER SYSTEM WITH MOSCOW TIMEZONE
# =========================

async def enhanced_reminders_job(bot: Bot):
    """Enhanced reminder system with proper Moscow timezone handling."""
    while True:
        try:
            # Get current time in Moscow timezone
            moscow_now = datetime.now(NotificationManager.MOSCOW_TZ)
            
            # Check for pending reminders
            with db_connection() as cur:
                cur.execute("""
                    SELECT br.id, br.booking_id, br.reminder_time, br.reminder_type,
                           b.tg_user_id, b.name, b.service_type, b.date, b.time, b.car
                    FROM booking_reminders br
                    JOIN bookings b ON br.booking_id = b.id
                    WHERE br.status = 'pending'
                    AND datetime(br.reminder_time) <= datetime('now', '+5 minutes')
                    AND datetime(br.reminder_time) >= datetime('now', '-5 minutes')
                """)
                
                reminders = cur.fetchall()
                
                for reminder in reminders:
                    try:
                        reminder_time = datetime.fromisoformat(reminder['reminder_time'])
                        if reminder_time.tzinfo is None:
                            reminder_time = reminder_time.replace(tzinfo=NotificationManager.MOSCOW_TZ)
                        
                        # Check if it's time to send (within 1 minute window)
                        time_diff = abs((moscow_now - reminder_time).total_seconds())
                        if time_diff <= 300:  # 5 minutes window
                            
                            # Create reminder message
                            if reminder['reminder_type'] == '24h':
                                reminder_text = (
                                    f"🔔 <b>Напоминание о записи</b>\n\n"
                                    f"🚗 {reminder['service_type']}\n"
                                    f"📅 Завтра, {fmt_date_ru(reminder['date'])} в {fmt_time_hhmm(reminder['time'])}\n"
                                    f"🏢 Адрес: {ADDRESS}\n\n"
                                    f"Подготовьте документы на автомобиль и приезжайте вовремя!"
                                )
                            else:  # 2h reminder
                                reminder_text = (
                                    f"⏰ <b>Напоминание о записи</b>\n\n"
                                    f"🚗 {reminder['service_type']}\n"
                                    f"📅 Через 2 часа, {fmt_date_ru(reminder['date'])} в {fmt_time_hhmm(reminder['time'])}\n"
                                    f"🏢 Адрес: {ADDRESS}\n"
                                    f"📞 Телефон: {PHONE_NUMBER}\n\n"
                                    f"Отправляйтесь в путь!"
                                )
                            
                            # Send reminder
                            kb = InlineKeyboardBuilder()
                            kb.button(text="📍 Маршрут", url=MAP_URL)
                            kb.button(text="📞 Позвонить", url=f"tel:{PHONE_NUMBER}")
                            kb.adjust(1)
                            
                            await bot.send_message(
                                reminder['tg_user_id'],
                                reminder_text,
                                reply_markup=kb.as_markup()
                            )
                            
                            # Mark as sent
                            cur.execute("""
                                UPDATE booking_reminders 
                                SET status='sent', sent_at=datetime('now') 
                                WHERE id=?
                            """, (reminder['id'],))
                            
                            logger.info(f"Sent {reminder['reminder_type']} reminder for booking {reminder['booking_id']}")
                            
                    except Exception as e:
                        logger.error(f"Failed to send reminder {reminder['id']}: {e}")
                        # Mark as failed
                        cur.execute("""
                            UPDATE booking_reminders 
                            SET status='failed' 
                            WHERE id=?
                        """, (reminder['id'],))
                
                # Check for 4-month maintenance reminders
                await check_maintenance_reminders(bot, cur)
                
        except Exception as e:
            logger.error(f"Reminders job error: {e}")
        
        # Wait 30 seconds before next check
        await asyncio.sleep(30)

async def check_maintenance_reminders(bot: Bot, cur):
    """Check and send 4-month maintenance reminders."""
    try:
        # Find clients whose last service was 4+ months ago
        four_months_ago = datetime.now(timezone.utc) - timedelta(days=120)
        
        cur.execute("""
            SELECT DISTINCT b.tg_user_id, u.name, u.car, MAX(b.date) as last_visit
            FROM bookings b
            JOIN users u ON b.tg_user_id = u.uid
            WHERE b.status IN ('approved', 'done')
            AND b.repair_status = 'done'
            AND datetime(b.date) <= ?
            AND b.tg_user_id NOT IN (
                SELECT tg_user_id FROM maintenance_reminders 
                WHERE status IN ('sent', 'snoozed') 
                AND datetime(created_at) > datetime('now', '-30 days')
            )
            GROUP BY b.tg_user_id, u.name, u.car
            HAVING MAX(datetime(b.date)) <= ?
        """, (four_months_ago.date().isoformat(), four_months_ago.date().isoformat()))
        
        clients_for_reminder = cur.fetchall()
        
        for client in clients_for_reminder:
            try:
                client_data = {
                    'tg_user_id': client['tg_user_id'],
                    'name': client['name'],
                    'car': client['car'],
                    'last_visit': client['last_visit']
                }
                
                await NotificationManager.send_maintenance_reminder(bot, client_data)
                
                # Record the reminder
                cur.execute("""
                    INSERT INTO maintenance_reminders 
                    (tg_user_id, last_service_date, next_reminder_date, status)
                    VALUES (?, ?, ?, 'sent')
                """, (
                    client['tg_user_id'],
                    client['last_visit'],
                    (datetime.now(timezone.utc) + timedelta(days=30)).date().isoformat()
                ))
                
            except Exception as e:
                logger.error(f"Failed to send maintenance reminder to {client['tg_user_id']}: {e}")
                
    except Exception as e:
        logger.error(f"Maintenance reminders check error: {e}")

@router_admin.message(Command("broadcast"))
async def broadcast_cmd(m: Message):
    if m.from_user.id not in ADMIN_CHAT_IDS:
        return
    text = (m.text or "").partition(" ")[2].strip()
    if not text:
        return await m.answer("Использование: /broadcast Текст рассылки")
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT uid FROM users")
    user_ids = [row[0] for row in cur.fetchall()]
    conn.close()
    sent = 0
    for uid in user_ids:
        try:
            await m.bot.send_message(uid, text)
            sent += 1
        except Exception as e:
            print("[BROADCAST_ERR]", uid, e)
        await asyncio.sleep(0.05)
    await m.answer(f"Готово. Отправлено: {sent}")






@router_admin.callback_query(F.data == "admin_parts_list")
async def admin_parts_list(cb: CallbackQuery):
    await safe_cb_answer(cb)
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.message.answer("⛔ Доступ только для админов.")
    
    try:
        with db_connection() as cur:
            # Get parts statistics
            cur.execute("""
                SELECT 
                    status,
                    COUNT(*) as count,
                    SUM(CASE WHEN final_price IS NOT NULL THEN final_price ELSE 0 END) as revenue
                FROM parts_requests 
                GROUP BY status
                ORDER BY 
                    CASE status 
                        WHEN 'new' THEN 1
                        WHEN 'in_progress' THEN 2
                        WHEN 'ordered' THEN 3
                        WHEN 'ready' THEN 4
                        WHEN 'delivered' THEN 5
                        WHEN 'closed' THEN 6
                        WHEN 'canceled' THEN 7
                        ELSE 8
                    END
            """)
            stats = cur.fetchall()
            
            # Calculate total revenue from completed parts
            total_revenue = sum(row['revenue'] for row in stats if row['status'] in ['delivered', 'closed'])
            total_parts = sum(row['count'] for row in stats)
            
            # Statistics header
            stats_text = (
                f"📦 <b>Заявки на запчасти</b>\n\n"
                f"📊 Общая статистика:\n"
                f"• Всего заявок: {total_parts}\n"
                f"• Выручка: {money_rub(total_revenue)}\n\n"
            )
            
            # Status breakdown
            if stats:
                stats_text += "📝 <b>По статусам:</b>\n"
                for stat in stats:
                    badge = PARTS_STATUS_BADGE.get(stat['status'], stat['status'])
                    revenue_info = f" • {money_rub(stat['revenue'])}" if stat['revenue'] > 0 else ""
                    stats_text += f"• {badge}: {stat['count']}{revenue_info}\n"
            
            await cb.message.answer(stats_text)
            
            # Show recent parts requests (limit 10)
            cur.execute("""
                SELECT id, created_at, name, phone, car, vin, part_category, 
                       description, status, quoted_price, final_price
                FROM parts_requests 
                ORDER BY id DESC 
                LIMIT 10
            """)
            rows = cur.fetchall()
            
            if not rows:
                return await cb.message.answer("📦 Заявок на запчасти пока нет.")
            
            await cb.message.answer(f"📝 <b>Последние {len(rows)} заявок:</b>")
            
            for r in rows:
                st_badge = PARTS_STATUS_BADGE.get(r['status'], r['status'])
                
                # Price information
                price_info = ""
                if r['quoted_price']:
                    price_info += f"\n💰 Предложено: {money_rub(r['quoted_price'])}"
                if r['final_price']:
                    price_info += f"\n💵 Оплачено: {money_rub(r['final_price'])}"
                
                txt = (
                    f"📦 #{r['id']} • {st_badge}\n"
                    f"{fmt_dt_ru(r['created_at'])}\n"
                    f"{r['name']} ({r['phone']})\n"
                    f"{r['car']}\n"
                    f"VIN: {r['vin'] or '—'}\n"
                    f"Категория: {r['part_category']}\n"
                    f"Комментарий: {r['description'] or '—'}"
                    f"{price_info}"
                )
                await cb.message.answer(txt, reply_markup=admin_parts_controls_kb(r['id']))
                
    except Exception as e:
        logger.error(f"Admin parts list error: {e}")
        await cb.message.answer("❌ Ошибка при загрузке заявок.")
# =========================

# New handler for viewing closed parts requests
@router_admin.callback_query(F.data == "admin_parts_closed")
async def admin_parts_closed(cb: CallbackQuery):
    await safe_cb_answer(cb)
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.message.answer("⛔ Доступ только для админов.")
    
    try:
        with db_connection() as cur:
            # Get closed parts statistics
            cur.execute("""
                SELECT 
                    COUNT(*) as total_closed,
                    SUM(CASE WHEN final_price IS NOT NULL THEN final_price ELSE 0 END) as total_revenue,
                    AVG(CASE WHEN final_price IS NOT NULL THEN final_price ELSE 0 END) as avg_price
                FROM parts_requests 
                WHERE status='closed'
            """)
            stats = cur.fetchone()
            
            if not stats or stats['total_closed'] == 0:
                return await cb.message.answer(
                    "🏁 <b>Закрытые заявки на запчасти</b>\n\n"
                    "Пока нет закрытых заявок."
                )
            
            total_closed = stats['total_closed']
            total_revenue = stats['total_revenue'] or 0
            avg_price = stats['avg_price'] or 0
            
            # Statistics header
            stats_text = (
                f"🏁 <b>Закрытые заявки на запчасти</b>\n\n"
                f"📊 <b>Статистика:</b>\n"
                f"• Всего закрыто: {total_closed}\n"
                f"• Общая выручка: {money_rub(total_revenue)}\n"
                f"• Средняя стоимость: {money_rub(avg_price)}\n\n"
            )
            
            await cb.message.answer(stats_text)
            
            # Show recent closed parts requests (limit 15)
            cur.execute("""
                SELECT id, created_at, name, phone, car, vin, part_category, 
                       description, quoted_price, final_price
                FROM parts_requests 
                WHERE status='closed'
                ORDER BY id DESC 
                LIMIT 15
            """)
            rows = cur.fetchall()
            
            if rows:
                await cb.message.answer(f"📋 <b>Последние {len(rows)} закрытых заявок:</b>")
                
                for r in rows:
                    # Price comparison
                    price_info = ""
                    if r['quoted_price'] and r['final_price']:
                        diff = r['final_price'] - r['quoted_price']
                        if diff > 0:
                            price_info = f"\n📈 Превышение: +{money_rub(diff)}"
                        elif diff < 0:
                            price_info = f"\n📉 Экономия: {money_rub(abs(diff))}"
                        else:
                            price_info = "\n🎣 Точно по предложению"
                    elif r['final_price']:
                        price_info = f"\n💵 Итоговая сумма: {money_rub(r['final_price'])}"
                    
                    txt = (
                        f"🏁 #{r['id']} • <b>Закрыто</b>\n"
                        f"{fmt_dt_ru(r['created_at'])}\n"
                        f"{r['name']} ({r['phone']})\n"
                        f"{r['car']}\n"
                        f"VIN: {r['vin'] or '—'}\n"
                        f"Категория: {r['part_category']}\n"
                        f"Комментарий: {r['description'] or '—'}"
                        f"{price_info}"
                    )
                    await cb.message.answer(txt)
                    
    except Exception as e:
        logger.error(f"Admin closed parts error: {e}")
        await cb.message.answer("❌ Ошибка при загрузке закрытых заявок.")
# =========================
# App bootstrap: создаём Bot/Dispatcher, регистрируем роутеры и стартуем polling
# =========================
async def main():
    """Main application entry point with enhanced features."""
    try:
        # Initialize database with new schema
        db_init()
        
        # Create bot with security settings
        session = AiohttpSession(timeout=30)
        bot = Bot(
            token=BOT_TOKEN,
            default=DefaultBotProperties(parse_mode=PARSE_MODE),
            session=session,
        )
        
        dp = Dispatcher()
        
        # Register routers
        dp.include_router(router_base)
        dp.include_router(router_booking)
        dp.include_router(router_parts)
        dp.include_router(router_admin)
        dp.include_router(router_misc)
        
        # Start enhanced reminders system
        asyncio.create_task(enhanced_reminders_job(bot))
        
        logger.info("AutoService Bot started with enhanced features:")
        logger.info("- Client history tracking")
        logger.info("- Moscow timezone notifications")
        logger.info("- Google Sheets sync for changes")
        logger.info("- 4-month maintenance reminders")
        logger.info("- Enhanced admin dashboard")
        
        await dp.start_polling(bot)
        
    except Exception as e:
        logger.error(f"Bot startup failed: {e}")
        raise


if __name__ == "__main__":
    import asyncio
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Bot stopped.")



# =============================
# Listings & pagination (client/admin)
# =============================
PAGE_SIZE = 5

STATUS_BADGE = {
    "new": "🕘 Новая",
    "approved": "🟢 Подтверждена",
    "in_progress": "🛠 В работе",
    "rescheduled": "🗓 Перенесена",
    "done": "🏁 Завершена",
    "closed": "✅ Закрыта",
    "canceled": "✖️ Отменена",
}

def fetch_bookings(user_id: int | None, status: str | None, page: int, page_size: int = PAGE_SIZE):
    offset = max(page, 0) * page_size
    conn = db_connect(); cur = conn.cursor()
    where, params = [], []
    if user_id is not None:
        where.append("tg_user_id=?"); params.append(user_id)
    if status == "active":
        where.append("status IN ('new','approved','in_progress','rescheduled')")
    elif status == "done":
        where.append("status IN ('done','closed')")
    elif status == "canceled":
        where.append("status='canceled'")
    q = "SELECT id, date, time, service_type, status FROM bookings"
    if where: q += " WHERE " + " AND ".join(where)
    q += " ORDER BY date DESC, time DESC LIMIT ? OFFSET ?"
    params += [page_size, offset]
    cur.execute(q, tuple(params))
    rows = cur.fetchall()
    cq = "SELECT COUNT(*) FROM bookings" + (" WHERE " + " AND ".join(where) if where else "")
    cur.execute(cq, tuple(params[:-2]))
    total = cur.fetchone()[0]
    conn.close()
    return rows, total

def render_booking_line(r):
    bid, date_iso, hhmm, service, status = r
    return f"#{bid} • {fmt_date_ru(date_iso)} {fmt_time_hhmm(hhmm)} • {service} • {STATUS_BADGE.get(status, status)}"

@router_base.message(F.text == "📒 Мои записи")
@router_base.message(Command("my"))
async def my_bookings_paged(message: Message):
    await show_client_bookings(message, status="active", page=0)

async def show_client_bookings(message_or_cb, status: str, page: int):
    uid = message_or_cb.from_user.id
    rows, total = fetch_bookings(user_id=uid, status=status, page=page)
    if not rows:
        text = "Записей пока нет." if status=="active" else "Нет записей."
    else:
        lines = [render_booking_line(r) for r in rows]
        text = "Ваши записи:\n" + "\n".join(lines)
    b = InlineKeyboardBuilder()
    b.row(
        InlineKeyboardButton(text=("• Активные" if status=="active" else "Активные"), callback_data="my:active:0"),
        InlineKeyboardButton(text=("• Завершённые" if status=="done" else "Завершённые"), callback_data="my:done:0"),
        InlineKeyboardButton(text=("Отменённые" if status!="canceled" else "• Отменённые"), callback_data="my:canceled:0"),
    )
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    prev_page = max(page-1, 0)
    next_page = min(page+1, max(pages-1, 0))
    b.row(
        InlineKeyboardButton(text="◀️", callback_data=f"my:{status}:{prev_page}"),
        InlineKeyboardButton(text=f"{page+1}/{max(pages,1)}", callback_data="noop"),
        InlineKeyboardButton(text="▶️", callback_data=f"my:{status}:{next_page}"),
    )
    kb = b.as_markup()
    if isinstance(message_or_cb, CallbackQuery):
        await safe_edit_text(message_or_cb.message, text, reply_markup=kb)
    else:
        await message_or_cb.answer(text, reply_markup=kb)

@router_base.callback_query(F.data.startswith("my:"))
async def my_bookings_cb2(cb: CallbackQuery):
    _, status, page = cb.data.split(":")
    await show_client_bookings(cb, status, int(page))

# Removed old large admin panel commands - using enhanced admin_bookings system only


@router_admin.message(Command("diag_relay"))
@router_misc.message(Command("diag_relay"))
async def cmd_diag_relay(message: Message):
    if message.from_user.id not in ADMIN_CHAT_IDS:
        return
    ok = 0; fail = 0
    for admin_id in ADMIN_CHAT_IDS:
        try:
            await message.bot.send_message(admin_id, "🔔 Диагностика релея: тестовое сообщение от бота.")
            ok += 1
        except Exception as e:
            print("[RELAY_DIAG_FAIL]", admin_id, e); fail += 1
    await message.answer(f"Диагностика релея: успешно {ok}, ошибок {fail}. "
                         f"Важно: каждый админ должен нажать /start в ЛС с ботом ИЛИ добавить бота в общий админ-чат.",
                         reply_markup=main_reply_kb)



# Updated: Enhanced admin menu system - no more duplicates

# Removed old admin list callback handlers - using enhanced admin_bookings system only



async def notify_client_approved(bot: Bot, booking: dict):
    await notify_client_booking(bot, booking, "✅ Ваша запись подтверждена")

async def notify_client_canceled(bot: Bot, booking: dict):
    await notify_client_booking(bot, booking, "❌ Ваша запись отменена администратором")

async def notify_client_rescheduled(bot: Bot, booking: dict):
    await notify_client_booking(bot, booking, "🔁 Ваша запись перенесена")

# HINT: убедись, что в main() у тебя включены все роутеры и релей идёт ПОСЛЕДНИМ:
# dp.include_router(router_admin); dp.include_router(router_user); dp.include_router(router_misc)


# Removed _parse_filters helper function - no longer needed

# Removed old alist command - using enhanced admin_bookings system only


# ===== Admin inline menu callbacks (adm:*) =====
# Updated: All duplicate admin handlers removed - using enhanced system only

# Removed duplicate admin list callback handlers - using enhanced admin_bookings system only
# ===== /Admin inline menu callbacks =====


@router_admin.message(Command("summary"))
async def admin_summary(message: Message):
    if message.from_user.id not in ADMIN_CHAT_IDS:
        return
    today = datetime.now(LOCAL_TZ).date()
    tomorrow = today + timedelta(days=1)
    week_to = today + timedelta(days=7)

    def count_where(where, params):
        conn = db_connect(); cur = conn.cursor()
        try:
            q = "SELECT status, COALESCE(repair_status, status) AS rstat, COUNT(*) FROM bookings"
            if where:
                q += " WHERE " + " AND ".join(where)
            q += " GROUP BY status, rstat"
            cur.execute(q, params)
            return cur.fetchall()
        finally:
            conn.close()

    # today
    t_rows = count_where(["date = ?"], [today.isoformat()])
    # tomorrow
    tm_rows = count_where(["date = ?"], [tomorrow.isoformat()])
    # week
    w_rows = count_where(["date >= ? AND date <= ?"], [today.isoformat(), week_to.isoformat()])

    def fmt(rows):
        if not rows: return "—"
        return ", ".join([f"{a or '—'}/{b or '—'}: {c}" for a,b,c in rows])

    text = (
        "<b>Сводка</b>\n"
        f"Сегодня: {fmt(t_rows)}\n"
        f"Завтра: {fmt(tm_rows)}\n"
        f"7 дней: {fmt(w_rows)}"
    )
    await message.answer(text)


class AdminBusyFSM(StatesGroup):
    wait_end = State()

@router_admin.callback_query(F.data.startswith("adm:rstart:"))
async def adm_reply_start(cq: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cq)
    if cq.from_user.id not in ADMIN_CHAT_IDS:
        return await cq.message.answer("⛔ Только для админов.")
    parts = cq.data.split(":")
    uid = None
    if len(parts) >= 3 and parts[2].isdigit():
        uid = int(parts[2])
    if not uid:
        return await cq.message.answer("Не удалось определить клиента для ответа.")
    await state.set_state(AdminReplyFSM.text)
    await state.update_data(reply_uid=uid)
    await cq.message.reply(f"Напишите ответ клиенту (id={uid}) одним сообщением:")
@router_admin.message(AdminReplyFSM.text)
async def adm_reply_finish(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_CHAT_IDS:
        return await m.answer("⛔ Только для админов.")
    data = await state.get_data()
    uid = int(data.get("reply_uid"))
    text = (m.text or "").strip()
    if not text:
        return await m.answer("Пустой ответ не отправлен. Напишите текст или /cancel.")
    await state.clear()
    try:
        await m.bot.send_message(uid, f"Ответ администратора:\n{text}", reply_markup=main_reply_kb)
        try:
            await prompt_client_reply(m.bot, uid, "Можете ответить прямо здесь…")
        except Exception:
            pass
        await m.answer("✅ Ответ отправлен клиенту.")
    except Exception as e:
        print("[ADMIN_REPLY_SEND_ERR]", e)
        await m.answer("Не удалось отправить ответ клиенту.")


def _get_booking_start_dt(booking_id: int):
    b = _get_booking(booking_id)
    if not b:
        raise ValueError("Бронь не найдена")
    start_dt = _dt_from(b["date"], b["time"])
    return b["date"], b["time"], start_dt

@router_admin.callback_query(F.data.startswith("adm:busyto:"))
async def adm_busyto_start(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.message.answer("Нет доступа.")
    booking_id = int(cb.data.split(":")[2])
    await state.update_data(busy_booking_id=booking_id)
    await cb.message.answer(
        "Введите время конца работ <b>сегодня</b> формата <b>HH:MM</b> (напр., 16:30)\n"
        "или отправьте <b>+минуты</b> (напр., +60)."
    )
    await state.set_state(AdminBusyFSM.wait_end)

@router_admin.message(AdminBusyFSM.wait_end)
async def adm_busyto_apply(m: Message, state: FSMContext):
    data = await state.get_data()
    booking_id = int(data.get("busy_booking_id"))
    try:
        date_iso, time_hhmm, start_dt = _get_booking_start_dt(booking_id)
    except Exception:
        await state.clear(); return await m.answer("Бронь не найдена.")
    raw = (m.text or "").strip()
    new_duration = None
    if raw.startswith("+"):
        try:
            extra = int(raw[1:])
            conn = db_connect(); cur = conn.cursor()
            cur.execute("SELECT COALESCE(duration_min,60) FROM bookings WHERE id=?", (booking_id,))
            base = cur.fetchone()[0]; conn.close()
            new_duration = max(15, int(base) + extra)
        except Exception:
            return await m.answer("Не понял число минут. Пример: +60")
    else:
        try:
            hh, mm = map(int, raw.split(":"))
            end_dt = start_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if end_dt <= start_dt:
                return await m.answer("Время конца не может быть раньше старта.")
            new_duration = int((end_dt - start_dt).total_seconds() // 60)
        except Exception:
            return await m.answer("Формат времени HH:MM или +минуты. Примеры: 16:30 или +90")
    conn = db_connect(); cur = conn.cursor()
    cur.execute("UPDATE bookings SET duration_min=? WHERE id=?", (new_duration, booking_id))
    conn.commit(); conn.close()
    await m.answer(f"Обновил длительность: {new_duration} минут. Слоты будут перекрыты.")
    await state.clear()

@router_admin.callback_query(F.data.startswith("adm:uhist:"))
async def adm_user_history(cb: CallbackQuery):
    await safe_cb_answer(cb)
    if cb.from_user.id not in ADMIN_CHAT_IDS:
        return await cb.message.answer("Нет доступа.")
    uid = int(cb.data.split(":")[2])
    rows = fetch_user_history(uid, limit=30)
    if not rows:
        return await cb.message.answer("История клиента пуста.")
    lines = []
    for r in rows:
        dt, etype, bid, desc, car, vin, mileage, cost = r
        badge = {"booking_done":"🏁","booking_canceled":"✖️","parts_requested":"📦","parts_delivered":"🚚"}.get(etype, "•")
        extra = []
        if bid: extra.append(f"#{bid}")
        if car: extra.append(car)
        if vin: extra.append(f"VIN {vin}")
        if mileage: extra.append(f"{mileage} км")
        if cost: extra.append(f"{cost} ₽")
        tail = " • ".join(extra) if extra else ""
        lines.append(f"{badge} {fmt_dt_ru(dt) if 'fmt_dt_ru' in globals() else dt} — {desc or etype}{(' — ' + tail) if tail else ''}")
    await cb.message.answer("📜 История клиента:\n" + "\n".join(lines))


async def _delete_admin_cards_for_booking(bot: Bot, booking_id: int):
    try:
        conn = db_connect(); cur = conn.cursor()
        cur.execute("SELECT user_id, message_id FROM notifications WHERE booking_id=? AND type='admin_booking_card'", (booking_id,))
        rows = cur.fetchall(); conn.close()
        for n in rows:
            try:
                await bot.delete_message(chat_id=n["user_id"], message_id=n["message_id"])
            except Exception as e:
                print("[DEL_ADMIN_CARD_ERROR]", e)
    except Exception as e:
        print("[DEL_ADMIN_CARD_FETCH_ERROR]", e)

# NOTE: Call await _delete_admin_cards_for_booking(<bot>, booking_id) inside your adm:cancel handler after updating DB.


async def send_admin_booking_card(bot: Bot, admin_id: int, text: str, booking_id: int, user_id: int, reply_markup=None):
    msg = await bot.send_message(chat_id=admin_id, text=text, reply_markup=reply_markup)
    try:
        save_notification(booking_id=booking_id, user_id=admin_id, message_id=msg.message_id, type_="admin_booking_card")
    except Exception as e:
        print("[NOTIFY_SAVE_ERR]", e)
    return msg
