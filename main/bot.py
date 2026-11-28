"""Асинхронный Telegram booking-бот на aiogram 3 и SQLite."""

from __future__ import annotations

import asyncio
import calendar
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import os
import random
import re
import sqlite3
import socket
import time as system_time
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlparse
from zoneinfo import ZoneInfo

from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    BufferedInputFile,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    Message,
    MenuButtonCommands,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = Path(os.getenv("DB_PATH", "data/bookings.sqlite3"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip() or "https://bot-1794061166-8774-xojio.bothost.tech/"
WEBAPP_HOST = os.getenv("WEBAPP_HOST", "0.0.0.0").strip() or "0.0.0.0"
WEBAPP_PORT = int(os.getenv("WEBAPP_PORT") or os.getenv("PORT", "3000"))
WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
APP_TIMEZONE = ZoneInfo(os.getenv("APP_TIMEZONE", "Europe/Moscow"))
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}
WEEKDAY_WORKING_HOURS = ("18:00", "19:00", "20:00", "21:00", "22:00", "23:00")
WEEKEND_WORKING_HOURS = tuple(f"{hour:02d}:00" for hour in range(9, 24))
SLOT_COLUMNS = 2
PENDING_ADMIN_DESCRIPTION: dict[int, tuple[str, str, int, int]] = {}
PENDING_BOOKING_DESCRIPTION: dict[int, tuple[str, Optional[str], int, int, int]] = {}
MAX_BOOKING_DESCRIPTION_LENGTH = 500
CALENDAR_SCREEN_IDS: dict[int, tuple[int, int]] = {}
ADMIN_SCREEN_IDS: dict[int, tuple[int, int]] = {}
KEYBOARD_SET_USER_IDS: set[int] = set()


def working_hours_for(day: date) -> tuple[str, ...]:
    """В будни доступны 18:00–23:00, в выходные — 09:00–23:00."""
    return WEEKEND_WORKING_HOURS if day.weekday() >= 5 else WEEKDAY_WORKING_HOURS


async def delete_message_quietly(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramAPIError:
        pass


async def configure_bot_menu(bot: Bot) -> None:
    """Показывает команды в системной кнопке Menu; список зависит от роли."""
    public_commands = [
        BotCommand(command="start", description="Открыть календарь"),
        BotCommand(command="calendar", description="Показать календарь"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="cancel", description="Отменить текущий ввод"),
    ]
    await bot.set_my_commands(public_commands, scope=BotCommandScopeDefault())
    admin_commands = public_commands + [
        BotCommand(command="admin", description="Управление календарём"),
        BotCommand(command="commands", description="Команды управления"),
        BotCommand(command="today", description="Настроить сегодняшний день"),
    ]
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    for admin_id in ADMIN_IDS:
        await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
        await configure_admin_menu_button(bot, admin_id)


async def configure_admin_menu_button(bot: Bot, admin_id: int) -> None:
    """Ставит администратору кнопку запуска Mini App и подтверждает настройку."""
    report_url = WEBAPP_URL.rstrip("/") + "/"
    if urlparse(report_url).scheme != "https":
        await bot.set_chat_menu_button(chat_id=admin_id, menu_button=MenuButtonCommands())
        logger.warning("WEBAPP_URL не HTTPS; кнопка сводки не настроена для admin_id=%s", admin_id)
        return
    try:
        await bot.set_chat_menu_button(
            chat_id=admin_id,
            menu_button=MenuButtonWebApp(
                text="Открыть сводку", web_app=WebAppInfo(url=report_url)
            ),
        )
        configured = await bot.get_chat_menu_button(chat_id=admin_id)
        if isinstance(configured, MenuButtonWebApp):
            logger.info("Кнопка Mini App настроена для администратора %s: %s", admin_id, configured.text)
        else:
            logger.error("Telegram не подтвердил кнопку Mini App для администратора %s: %s", admin_id, configured.type)
    except TelegramAPIError as error:
        logger.error("Не удалось настроить Mini App-кнопку для администратора %s: %s", admin_id, error)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("booking_bot")
router = Router()
calendar.setfirstweekday(calendar.MONDAY)


class DeleteIncomingMessagesMiddleware(BaseMiddleware):
    """Delete private-chat user messages, but keep their update for the handler."""

    async def __call__(self, handler, event, data):
        if isinstance(event, Message) and event.chat.type == "private" and event.from_user:
            bot = data.get("bot") or event.bot
            await delete_message_quietly(bot, event.chat.id, event.message_id)
        return await handler(event, data)


router.message.outer_middleware(DeleteIncomingMessagesMiddleware())

WEEKDAYS = ("ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС")
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
MONTH_TITLES = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)


def connect_db() -> sqlite3.Connection:
    """Открывает соединение. Контекстный менеджер вызывающая функция закрывает явно."""
    connection = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def init_db() -> None:
    """Создаёт таблицы и заполняет пустую БД демонстрационным расписанием."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = connect_db()
    try:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS slots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slot_date TEXT NOT NULL,
                slot_time TEXT NOT NULL,
                booked_by INTEGER,
                description TEXT,
                importance TEXT NOT NULL DEFAULT 'обычная'
                    CHECK (importance IN ('обычная', 'важная', 'срочная')),
                booked_name TEXT,
                booked_username TEXT,
                booking_source TEXT NOT NULL DEFAULT 'telegram',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(slot_date, slot_time)
            );
            CREATE INDEX IF NOT EXISTS idx_slots_date ON slots(slot_date);
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slot_id INTEGER NOT NULL UNIQUE REFERENCES slots(id),
                user_id INTEGER NOT NULL,
                booked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        # Миграция существующей БД: добавляем описание и метку важности.
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(slots)")}
        if "description" not in columns:
            connection.execute("ALTER TABLE slots ADD COLUMN description TEXT")
        if "importance" not in columns:
            connection.execute("ALTER TABLE slots ADD COLUMN importance TEXT NOT NULL DEFAULT 'обычная'")
        if "booked_name" not in columns:
            connection.execute("ALTER TABLE slots ADD COLUMN booked_name TEXT")
        if "booked_username" not in columns:
            connection.execute("ALTER TABLE slots ADD COLUMN booked_username TEXT")
        if "booking_source" not in columns:
            connection.execute("ALTER TABLE slots ADD COLUMN booking_source TEXT NOT NULL DEFAULT 'telegram'")

        # Однократная очистка старого демо-календаря. Маркер не даёт
        # случайно удалить реальные записи при следующих перезапусках.
        today = date.today()
        end_day = today + timedelta(days=59)
        cleaned = connection.execute(
            "SELECT 1 FROM app_meta WHERE key = 'calendar_clean_v1'"
        ).fetchone()
        if not cleaned:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "DELETE FROM bookings WHERE slot_id IN (SELECT id FROM slots WHERE slot_date BETWEEN ? AND ?)",
                    (today.isoformat(), end_day.isoformat()),
                )
                connection.execute(
                    "DELETE FROM slots WHERE slot_date BETWEEN ? AND ?",
                    (today.isoformat(), end_day.isoformat()),
                )
                rows = [
                    (slot_day.isoformat(), value)
                    for offset in range(60)
                    for slot_day in (today + timedelta(days=offset),)
                    for value in working_hours_for(slot_day)
                ]
                connection.executemany(
                    "INSERT INTO slots(slot_date, slot_time) VALUES (?, ?)", rows
                )
                connection.execute(
                    "INSERT INTO app_meta(key, value) VALUES ('calendar_clean_v1', ?)",
                    (datetime.now().isoformat(timespec="seconds"),),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        else:
            # Добавляем только отсутствующие строки расписания, не трогая
            # занятые слоты и описания.
            rows = [
                (slot_day.isoformat(), value)
                for offset in range(60)
                for slot_day in (today + timedelta(days=offset),)
                for value in working_hours_for(slot_day)
            ]
            connection.executemany(
                "INSERT OR IGNORE INTO slots(slot_date, slot_time) VALUES (?, ?)", rows
            )

        # Убираем из сетки свободные часы старого расписания. Старые занятые
        # слоты сохраняем, чтобы администратор мог завершить или освободить их.
        weekday_placeholders = ", ".join("?" for _ in WEEKDAY_WORKING_HOURS)
        weekend_placeholders = ", ".join("?" for _ in WEEKEND_WORKING_HOURS)
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                f"""DELETE FROM slots
                    WHERE booked_by IS NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM bookings WHERE bookings.slot_id = slots.id
                      )
                      AND (
                          (CAST(strftime('%w', slot_date) AS INTEGER) IN (0, 6)
                           AND slot_time NOT IN ({weekend_placeholders}))
                          OR
                          (CAST(strftime('%w', slot_date) AS INTEGER) NOT IN (0, 6)
                           AND slot_time NOT IN ({weekday_placeholders}))
                      )""",
                (*WEEKEND_WORKING_HOURS, *WEEKDAY_WORKING_HOURS),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    finally:
        connection.close()


def clear_legacy_demo_bookings() -> int:
    """Разово снимает старые случайные брони, оставленные ранней версией бота."""
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        demo_ids = [
            row["id"] for row in connection.execute(
                "SELECT id FROM slots WHERE booked_by < 0 AND description IS NULL"
            )
        ]
        if demo_ids:
            connection.executemany("DELETE FROM bookings WHERE slot_id = ?", ((item,) for item in demo_ids))
            connection.executemany(
                "UPDATE slots SET booked_by = NULL, importance = 'обычная', booked_name = NULL, booked_username = NULL, booking_source = 'telegram' WHERE id = ?",
                ((item,) for item in demo_ids),
            )
        connection.commit()
        return len(demo_ids)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_month_counts(year: int, month: int) -> dict[date, tuple[int, int]]:
    last_day = calendar.monthrange(year, month)[1]
    connection = connect_db()
    try:
        # Достраиваем выбранный месяц: расписание не должно заканчиваться
        # на фиксированном горизонте в 60 дней, заданном при запуске.
        first_day = max(date(year, month, 1), date.today())
        month_end = date(year, month, last_day)
        if first_day <= month_end:
            new_slots = [
                (slot_day.isoformat(), slot_time)
                for offset in range((month_end - first_day).days + 1)
                for slot_day in (first_day + timedelta(days=offset),)
                for slot_time in working_hours_for(slot_day)
            ]
            connection.executemany(
                "INSERT OR IGNORE INTO slots(slot_date, slot_time) VALUES (?, ?)",
                new_slots,
            )
        rows = connection.execute(
            """SELECT slot_date, slot_time, booked_by FROM slots
               WHERE slot_date BETWEEN ? AND ?""",
            (
                date(year, month, 1).isoformat(),
                date(year, month, last_day).isoformat(),
            ),
        ).fetchall()
        today = date.today()
        now = datetime.now().time()
        counts: dict[date, list[int]] = {}
        for row in rows:
            slot_day = date.fromisoformat(row["slot_date"])
            is_working_slot = row["slot_time"] in working_hours_for(slot_day)
            # Сохраняем в индикации уже существующие брони на прежние часы.
            # Свободные слоты вне актуального расписания при этом не учитываем.
            if not is_working_slot and row["booked_by"] is None:
                continue
            total_free = counts.setdefault(slot_day, [0, 0])
            total_free[1] += 1
            if is_working_slot and row["booked_by"] is None and (
                slot_day > today
                or (slot_day == today and time.fromisoformat(row["slot_time"]) > now)
            ):
                total_free[0] += 1
        return {slot_day: (values[0], values[1]) for slot_day, values in counts.items()}
    finally:
        connection.close()


def get_day_slots(day: date) -> list[sqlite3.Row]:
    connection = connect_db()
    try:
        return connection.execute(
            "SELECT slot_time, booked_by, description, importance, booked_name, booked_username FROM slots WHERE slot_date = ? ORDER BY slot_time",
            (day.isoformat(),),
        ).fetchall()
    finally:
        connection.close()


def build_booking_report() -> tuple[bytes, int, int, list[tuple[str, int]]]:
    """CSV со сводкой по дням и времени и всеми активными записями."""
    connection = connect_db()
    try:
        bookings = connection.execute(
            """SELECT s.slot_date, s.slot_time, s.booked_by, s.description,
                      s.importance, s.booked_name, s.booked_username,
                      COALESCE(b.booked_at, s.created_at) AS booked_at,
                      s.booking_source
               FROM slots AS s LEFT JOIN bookings AS b ON b.slot_id = s.id
               WHERE s.booked_by IS NOT NULL
               ORDER BY s.slot_date, s.slot_time"""
        ).fetchall()
        report_now = datetime.now(APP_TIMEZONE).replace(tzinfo=None)
        bookings = [
            row for row in bookings
            if datetime.combine(
                date.fromisoformat(row["slot_date"]), time.fromisoformat(row["slot_time"])
            ) >= report_now
        ]
    finally:
        connection.close()

    by_day: dict[str, int] = {}
    by_time: dict[str, int] = {}
    for booking in bookings:
        by_day[booking["slot_date"]] = by_day.get(booking["slot_date"], 0) + 1
        by_time[booking["slot_time"]] = by_time.get(booking["slot_time"], 0) + 1
    daily = sorted(by_day.items())
    hourly = sorted(by_time.items())

    def safe_cell(value: object) -> str:
        text = "" if value is None else str(value)
        if text.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + text
        return text

    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";", lineterminator="\n")
    writer.writerow([
        "Раздел", "Дата", "День недели", "Время", "Количество", "Тип",
        "Важность", "Описание", "Имя", "Username", "Telegram ID", "Дата записи",
    ])
    writer.writerow(["Сводка по дням"])
    for day_value, count in daily:
        selected_day = date.fromisoformat(day_value)
        writer.writerow(["День", day_value, WEEKDAYS[selected_day.weekday()], "", count])
    writer.writerow(["Сводка по времени"])
    for slot_time, count in hourly:
        writer.writerow(["Время", "", "", slot_time, count])
    writer.writerow(["Все активные брони и блокировки"])
    for booking in bookings:
        user_id = int(booking["booked_by"])
        selected_day = date.fromisoformat(booking["slot_date"])
        writer.writerow([
            "Запись", booking["slot_date"], WEEKDAYS[selected_day.weekday()],
            booking["slot_time"], 1,
            "Блокировка администратора" if user_id < 0 else (
                "Запись создана администратором"
                if booking["booking_source"] == "miniapp" else "Бронь клиента"
            ),
            safe_cell(booking["importance"]), safe_cell(booking["description"]),
            safe_cell(booking["booked_name"]), safe_cell(booking["booked_username"]),
            user_id if user_id > 0 and booking["booking_source"] != "miniapp" else "",
            safe_cell(booking["booked_at"]),
        ])
    return output.getvalue().encode("utf-8-sig"), len(bookings), len(daily), hourly


def validate_miniapp_init_data(init_data: str) -> Optional[int]:
    """Проверяет подпись Telegram и возвращает подтверждённый ID пользователя."""
    if not init_data or len(init_data) > 16_384 or not BOT_TOKEN:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        values = dict(pairs)
        if len(values) != len(pairs):
            return None
        received_hash = values.pop("hash", "")
        if len(received_hash) != 64:
            return None
        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(values.items())
        )
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected_hash = hmac.new(
            secret_key, data_check_string.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_hash, received_hash):
            return None
        auth_date = int(values.get("auth_date", "0"))
        now = int(system_time.time())
        if auth_date <= 0 or auth_date > now + 60 or now - auth_date > 86_400:
            return None
        user = json.loads(values.get("user", "{}"))
        user_id = int(user["id"])
        return user_id if user_id > 0 else None
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def get_miniapp_report_data() -> dict[str, object]:
    """Возвращает занятые слоты с отметкой, прошла ли дата и время записи."""
    connection = connect_db()
    try:
        rows = connection.execute(
            """SELECT s.id, s.slot_date, s.slot_time, s.booked_by, s.description,
                      s.importance, s.booked_name, s.booked_username,
                      COALESCE(b.booked_at, s.created_at) AS booked_at,
                      s.booking_source
               FROM slots AS s LEFT JOIN bookings AS b ON b.slot_id = s.id
               WHERE s.booked_by IS NOT NULL
               ORDER BY s.slot_date, s.slot_time"""
        ).fetchall()
    finally:
        connection.close()

    by_day: dict[str, int] = {}
    by_time: dict[str, int] = {}
    bookings: list[dict[str, object]] = []
    admin_block_count = 0
    customer_ids: set[str] = set()
    report_now = datetime.now(APP_TIMEZONE).replace(tzinfo=None)
    for row in rows:
        selected_day = date.fromisoformat(row["slot_date"])
        is_past = datetime.combine(
            selected_day, time.fromisoformat(row["slot_time"])
        ) < report_now
        user_id = int(row["booked_by"])
        is_block = user_id < 0
        if not is_block:
            if row["booking_source"] == "miniapp":
                customer_identity = row["booked_username"] or row["booked_name"] or f"admin-{user_id}"
                customer_ids.add(f"manual:{customer_identity.casefold()}")
            else:
                customer_ids.add(f"telegram:{user_id}")
        admin_block_count += int(is_block)
        by_day[row["slot_date"]] = by_day.get(row["slot_date"], 0) + 1
        by_time[row["slot_time"]] = by_time.get(row["slot_time"], 0) + 1
        bookings.append({
            "slot_id": row["id"],
            "date": row["slot_date"],
            "weekday": WEEKDAYS[selected_day.weekday()],
            "time": row["slot_time"],
            "kind": "block" if is_block else "booking",
            "source": row["booking_source"],
            "importance": row["importance"],
            "description": row["description"] or "Описание не задано",
            "client": "Блокировка администратора" if is_block else (row["booked_name"] or "Клиент"),
            "username": row["booked_username"] or "",
            "user_id": user_id if not is_block and row["booking_source"] != "miniapp" else None,
            "booked_at": row["booked_at"] or "",
            "past": is_past,
        })

    return {
        "generated_at": datetime.now(APP_TIMEZONE).isoformat(timespec="minutes"),
        "summary": {
            "total": len(bookings),
            "days": len(by_day),
            "customers": len(customer_ids),
            "blocks": admin_block_count,
        },
        "days": [
            {"date": day_value, "weekday": WEEKDAYS[date.fromisoformat(day_value).weekday()], "count": count}
            for day_value, count in sorted(by_day.items())
        ],
        "hours": [{"time": slot_time, "count": count} for slot_time, count in sorted(by_time.items())],
        "bookings": bookings,
    }


def miniapp_admin_id(request: web.Request) -> tuple[Optional[int], Optional[web.Response]]:
    user_id = validate_miniapp_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user_id is None:
        return None, web.json_response({"error": "Не удалось подтвердить Telegram-пользователя."}, status=401)
    if not admin_only(user_id):
        return None, web.json_response({"error": "Отчёт доступен только администраторам."}, status=403)
    return user_id, None


def miniapp_available_slots(day: date) -> dict[str, object]:
    """Возвращает рабочие часы дня с актуальной занятостью из SQLite."""
    now = datetime.now(APP_TIMEZONE).replace(tzinfo=None)
    if day < now.date():
        return {"date": day.isoformat(), "slots": [], "all_day_available": False}

    hours = working_hours_for(day)
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany(
            "INSERT OR IGNORE INTO slots(slot_date, slot_time) VALUES (?, ?)",
            ((day.isoformat(), slot_time) for slot_time in hours),
        )
        rows = connection.execute(
            "SELECT slot_time, booked_by FROM slots WHERE slot_date = ? ORDER BY slot_time",
            (day.isoformat(),),
        ).fetchall()
        slots = []
        for row in rows:
            slot_time = row["slot_time"]
            if slot_time not in hours:
                continue
            is_future = datetime.combine(day, time.fromisoformat(slot_time)) > now
            slots.append({
                "time": slot_time,
                "available": row["booked_by"] is None and is_future,
            })
        all_day_available = bool(slots) and all(slot["available"] for slot in slots)
        connection.commit()
        return {
            "date": day.isoformat(),
            "slots": slots,
            "all_day_available": all_day_available,
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def create_miniapp_booking(
    day: date,
    slot_time: Optional[str],
    end_time: Optional[str],
    all_day: bool,
    description: str,
    importance: str,
    client_name: str,
    client_username: Optional[str],
    admin_id: int,
) -> tuple[bool, str]:
    """Атомарно создаёт клиентскую запись на слот или все часы дня."""
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        now = datetime.now(APP_TIMEZONE).replace(tzinfo=None)
        if day < now.date():
            connection.rollback()
            return False, "past"

        working_hours = working_hours_for(day)
        if all_day:
            target_times = list(working_hours)
        elif slot_time in working_hours:
            start_index = working_hours.index(slot_time)
            start_minutes = int(slot_time[:2]) * 60 + int(slot_time[3:])
            if not end_time or end_time == slot_time:
                duration = 1
            else:
                end_minutes = int(end_time[:2]) * 60 + int(end_time[3:])
                if end_time == "00:00":
                    end_minutes = 24 * 60
                duration_minutes = end_minutes - start_minutes
                if duration_minutes <= 0 or duration_minutes % 60:
                    connection.rollback()
                    return False, "invalid_time"
                duration = duration_minutes // 60
            target_times = list(working_hours[start_index:start_index + duration])
            if len(target_times) != duration:
                connection.rollback()
                return False, "invalid_time"
            target_end_minutes = start_minutes + duration * 60
            requested_end_minutes = (
                int(end_time[:2]) * 60 + int(end_time[3:])
                if end_time and end_time != slot_time else start_minutes + 60
            )
            if end_time == "00:00" and end_time != slot_time:
                requested_end_minutes = 24 * 60
            if requested_end_minutes != target_end_minutes:
                connection.rollback()
                return False, "invalid_time"
        else:
            connection.rollback()
            return False, "invalid_time"

        if any(datetime.combine(day, time.fromisoformat(value)) <= now for value in target_times):
            connection.rollback()
            return False, "past"

        connection.executemany(
            "INSERT OR IGNORE INTO slots(slot_date, slot_time) VALUES (?, ?)",
            ((day.isoformat(), value) for value in target_times),
        )
        placeholders = ", ".join("?" for _ in target_times)
        rows = connection.execute(
            f"""SELECT id, slot_time, booked_by FROM slots
                WHERE slot_date = ? AND slot_time IN ({placeholders})
                ORDER BY slot_time""",
            (day.isoformat(), *target_times),
        ).fetchall()
        if len(rows) != len(target_times):
            connection.rollback()
            return False, "unavailable"
        if any(row["booked_by"] is not None for row in rows):
            connection.rollback()
            return False, "occupied"

        slot_ids = [row["id"] for row in rows]
        id_placeholders = ", ".join("?" for _ in slot_ids)
        changed = connection.execute(
            f"""UPDATE slots
                SET booked_by = ?, booked_name = ?, booked_username = ?,
                    description = ?, importance = ?, booking_source = 'miniapp'
                WHERE id IN ({id_placeholders}) AND booked_by IS NULL""",
            (
                admin_id, client_name, client_username, description, importance,
                *slot_ids,
            ),
        ).rowcount
        if changed != len(slot_ids):
            connection.rollback()
            return False, "occupied"
        connection.executemany(
            "INSERT INTO bookings(slot_id, user_id) VALUES (?, ?)",
            ((slot_id, admin_id) for slot_id in slot_ids),
        )
        connection.commit()
        return True, "ok"
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


async def miniapp_availability_api(request: web.Request) -> web.Response:
    _, error = miniapp_admin_id(request)
    if error:
        return error
    day_value = request.query.get("date", "")
    selected_day = parse_day(day_value)
    if selected_day is None:
        return web.json_response({"error": "Укажите корректную дату."}, status=400)
    payload = await asyncio.to_thread(miniapp_available_slots, selected_day)
    return web.json_response(payload, dumps=lambda value: json.dumps(value, ensure_ascii=False))


async def miniapp_create_booking_api(request: web.Request) -> web.Response:
    admin_id, error = miniapp_admin_id(request)
    if error:
        return error
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        return web.json_response({"error": "Некорректный формат запроса."}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "Некорректные данные записи."}, status=400)

    day_value = payload.get("date")
    selected_day = parse_day(day_value) if isinstance(day_value, str) else None
    if selected_day is None:
        return web.json_response({"error": "Укажите корректную дату."}, status=400)
    all_day = payload.get("all_day", False)
    if not isinstance(all_day, bool):
        return web.json_response({"error": "Некорректный режим записи."}, status=400)
    slot_time = payload.get("start_time", payload.get("time"))
    end_time = payload.get("end_time")
    if not all_day:
        if not isinstance(slot_time, str):
            return web.json_response({"error": "Выберите начало записи."}, status=400)
        try:
            parsed_time = datetime.strptime(slot_time, "%H:%M").time()
            if parsed_time.strftime("%H:%M") != slot_time:
                raise ValueError
        except ValueError:
            return web.json_response({"error": "Укажите корректное начало интервала."}, status=400)
        if end_time is not None and end_time != "":
            if not isinstance(end_time, str):
                return web.json_response({"error": "Некорректный конец интервала."}, status=400)
            try:
                parsed_end_time = datetime.strptime(end_time, "%H:%M").time()
                if parsed_end_time.strftime("%H:%M") != end_time:
                    raise ValueError
            except ValueError:
                return web.json_response({"error": "Укажите корректный конец интервала."}, status=400)
        else:
            end_time = slot_time

    description = payload.get("description")
    if not isinstance(description, str) or not description.strip() or len(description.strip()) > MAX_BOOKING_DESCRIPTION_LENGTH:
        return web.json_response({"error": "Заполните описание (до 500 символов)."}, status=400)
    importance = payload.get("importance", "обычная")
    if not isinstance(importance, str) or importance not in {"обычная", "важная", "срочная"}:
        return web.json_response({"error": "Выберите корректную важность."}, status=400)
    client_name = payload.get("client_name")
    if not isinstance(client_name, str) or not client_name.strip() or len(client_name.strip()) > 100:
        return web.json_response({"error": "Укажите имя клиента (до 100 символов)."}, status=400)
    raw_username = payload.get("client_username", "")
    if not isinstance(raw_username, str) or len(raw_username.strip()) > 33:
        return web.json_response({"error": "Некорректный Telegram username."}, status=400)
    client_username = raw_username.strip().removeprefix("@").strip() or None
    if client_username and not re.fullmatch(r"[A-Za-z0-9_]{5,32}", client_username):
        return web.json_response({"error": "Username должен содержать 5–32 латинских символа, цифры или _."}, status=400)

    created, reason = await asyncio.to_thread(
        create_miniapp_booking,
        selected_day,
        slot_time if isinstance(slot_time, str) else None,
        end_time if isinstance(end_time, str) else None,
        all_day,
        description.strip(),
        importance,
        client_name.strip(),
        client_username,
        admin_id,
    )
    if not created:
        errors = {
            "past": ("Дата или время уже прошли.", 400),
            "invalid_time": ("Это время не входит в расписание на выбранный день.", 400),
            "occupied": ("В это время уже есть запись. Обновите список свободных часов.", 409),
            "unavailable": ("Выбранное время сейчас недоступно.", 409),
        }
        message, status = errors.get(reason, ("Не удалось создать запись.", 400))
        return web.json_response({"error": message}, status=status)
    return web.json_response({"ok": True})


async def miniapp_index(request: web.Request) -> web.StreamResponse:
    response = web.FileResponse(WEBAPP_DIR / "index.html")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' https://telegram.org 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
        "font-src 'self' data:"
    )
    return response


async def miniapp_report_api(request: web.Request) -> web.Response:
    _, error = miniapp_admin_id(request)
    if error:
        return error
    payload = await asyncio.to_thread(get_miniapp_report_data)
    response = web.json_response(payload, dumps=lambda value: json.dumps(value, ensure_ascii=False))
    response.headers["Cache-Control"] = "no-store, private"
    return response


def update_miniapp_bookings(
    slot_ids: list[int],
    description: str,
    importance: str,
    new_date: Optional[date] = None,
    new_time: Optional[time] = None,
) -> tuple[bool, str]:
    """Атомарно редактирует запись и при необходимости переносит весь интервал."""
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        placeholders = ", ".join("?" for _ in slot_ids)
        source_rows = connection.execute(
            f"""SELECT id, slot_date, slot_time, booked_by, booked_name, booked_username,
                       booking_source
                FROM slots WHERE id IN ({placeholders}) AND booked_by IS NOT NULL
                ORDER BY slot_date, slot_time""",
            slot_ids,
        ).fetchall()
        if len(source_rows) != len(slot_ids):
            connection.rollback()
            return False, "missing"

        source_day = source_rows[0]["slot_date"]
        booked_by = source_rows[0]["booked_by"]
        source_times = [row["slot_time"] for row in source_rows]
        if any(row["slot_date"] != source_day or row["booked_by"] != booked_by for row in source_rows):
            connection.rollback()
            return False, "invalid_group"
        if any(
            (int(right[:2]) * 60 + int(right[3:]))
            - (int(left[:2]) * 60 + int(left[3:])) != 60
            for left, right in zip(source_times, source_times[1:])
        ):
            connection.rollback()
            return False, "invalid_group"

        target_day = new_date or date.fromisoformat(source_day)
        target_start = new_time or time.fromisoformat(source_times[0])
        if target_start.minute or target_start.second or target_start.microsecond:
            connection.rollback()
            return False, "invalid_schedule"
        start_minutes = target_start.hour * 60
        target_times = [
            f"{(start_minutes + offset * 60) // 60:02d}:{(start_minutes + offset * 60) % 60:02d}"
            for offset in range(len(source_rows))
        ]
        if start_minutes + len(source_rows) * 60 > 24 * 60:
            connection.rollback()
            return False, "invalid_schedule"
        same_location = (
            target_day.isoformat() == source_day and target_times == source_times
        )
        if same_location:
            changed = connection.execute(
                f"""UPDATE slots SET description = ?, importance = ?
                    WHERE id IN ({placeholders}) AND booked_by IS NOT NULL""",
                (description, importance, *slot_ids),
            ).rowcount
            if changed != len(slot_ids):
                connection.rollback()
                return False, "missing"
            connection.commit()
            return True, "ok"
        if any(value not in working_hours_for(target_day) for value in target_times):
            connection.rollback()
            return False, "invalid_schedule"

        # Историческую дату тоже можно выбрать: при необходимости создаём
        # в ней только целевые часы, но лишь внутри установленного расписания.
        connection.executemany(
            "INSERT OR IGNORE INTO slots(slot_date, slot_time) VALUES (?, ?)",
            ((target_day.isoformat(), value) for value in target_times),
        )
        target_placeholders = ", ".join("?" for _ in target_times)
        target_rows = connection.execute(
            f"""SELECT id, slot_time, booked_by FROM slots
                WHERE slot_date = ? AND slot_time IN ({target_placeholders})
                ORDER BY slot_time""",
            (target_day.isoformat(), *target_times),
        ).fetchall()
        source_id_set = set(slot_ids)
        if len(target_rows) != len(target_times):
            connection.rollback()
            return False, "invalid_schedule"
        if any(
            row["booked_by"] is not None and row["id"] not in source_id_set
            for row in target_rows
        ):
            connection.rollback()
            return False, "occupied"

        old_bookings = connection.execute(
            f"""SELECT slot_id, user_id, booked_at FROM bookings
                WHERE slot_id IN ({placeholders})""",
            slot_ids,
        ).fetchall()
        old_bookings_by_slot = {row["slot_id"]: row for row in old_bookings}
        first = source_rows[0]
        connection.execute(
            f"""UPDATE slots SET booked_by = NULL, description = NULL,
                      importance = 'обычная', booked_name = NULL, booked_username = NULL,
                      booking_source = 'telegram'
                WHERE id IN ({placeholders})""",
            slot_ids,
        )
        connection.execute(
            f"DELETE FROM bookings WHERE slot_id IN ({placeholders})", slot_ids
        )
        target_ids = [row["id"] for row in target_rows]
        target_id_placeholders = ", ".join("?" for _ in target_ids)
        connection.execute(
            f"""UPDATE slots SET booked_by = ?, description = ?, importance = ?,
                      booked_name = ?, booked_username = ?, booking_source = ?
                WHERE id IN ({target_id_placeholders})""",
            (
                booked_by, description, importance, first["booked_name"],
                first["booked_username"], first["booking_source"], *target_ids,
            ),
        )
        if old_bookings_by_slot:
            source_ids_in_order = [row["id"] for row in source_rows]
            connection.executemany(
                "INSERT INTO bookings(slot_id, user_id, booked_at) VALUES (?, ?, ?)",
                (
                    (
                        target_id,
                        old_bookings_by_slot[source_id]["user_id"],
                        old_bookings_by_slot[source_id]["booked_at"],
                    )
                    for source_id, target_id in zip(source_ids_in_order, target_ids)
                    if source_id in old_bookings_by_slot
                ),
            )
        connection.commit()
        return True, "ok"
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def delete_miniapp_bookings(slot_ids: list[int]) -> bool:
    """Атомарно освобождает один или несколько связанных слотов записи."""
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        placeholders = ", ".join("?" for _ in slot_ids)
        busy_slots = connection.execute(
            f"SELECT id FROM slots WHERE id IN ({placeholders}) AND booked_by IS NOT NULL",
            slot_ids,
        ).fetchall()
        if len(busy_slots) != len(slot_ids):
            connection.rollback()
            return False
        connection.execute(
            f"DELETE FROM bookings WHERE slot_id IN ({placeholders})", slot_ids
        )
        connection.execute(
            f"""UPDATE slots SET booked_by = NULL, description = NULL,
                      importance = 'обычная', booked_name = NULL, booked_username = NULL,
                      booking_source = 'telegram'
                WHERE id IN ({placeholders})""",
            slot_ids,
        )
        connection.commit()
        return True
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


async def miniapp_update_booking_api(request: web.Request) -> web.Response:
    _, error = miniapp_admin_id(request)
    if error:
        return error
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        return web.json_response({"error": "Некорректный формат запроса."}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "Некорректные данные записи."}, status=400)
    slot_ids = parse_miniapp_slot_ids(payload)
    if slot_ids is None:
        return web.json_response({"error": "Не выбрана запись."}, status=400)
    description = payload.get("description")
    importance = payload.get("importance")
    if not isinstance(description, str) or len(description.strip()) > MAX_BOOKING_DESCRIPTION_LENGTH:
        return web.json_response({"error": "Описание должно содержать не более 500 символов."}, status=400)
    if importance not in {"обычная", "важная", "срочная"}:
        return web.json_response({"error": "Выберите корректную важность."}, status=400)
    date_value = payload.get("date")
    time_value = payload.get("time")
    if (date_value is None) != (time_value is None):
        return web.json_response({"error": "Укажите и новую дату, и время начала."}, status=400)
    new_date: Optional[date] = None
    new_time: Optional[time] = None
    if date_value is not None:
        if not isinstance(date_value, str) or not isinstance(time_value, str):
            return web.json_response({"error": "Некорректная дата или время."}, status=400)
        try:
            new_date = date.fromisoformat(date_value)
            new_time = datetime.strptime(time_value, "%H:%M").time()
            if new_date.isoformat() != date_value or new_time.strftime("%H:%M") != time_value:
                raise ValueError
        except ValueError:
            return web.json_response({"error": "Некорректная дата или время."}, status=400)
    changed, reason = await asyncio.to_thread(
        update_miniapp_bookings,
        slot_ids,
        description.strip(),
        importance,
        new_date,
        new_time,
    )
    if not changed:
        errors = {
            "missing": ("Запись уже снята или не найдена.", 404),
            "occupied": ("Выбранное время уже занято. Выберите свободный интервал.", 409),
            "invalid_schedule": ("Интервал целиком не помещается в рабочее время этого дня.", 400),
            "invalid_group": ("Не удалось определить единый интервал записи.", 400),
        }
        message, status = errors.get(reason, ("Не удалось обновить запись.", 400))
        return web.json_response({"error": message}, status=status)
    return web.json_response({"ok": True})


async def miniapp_delete_booking_api(request: web.Request) -> web.Response:
    _, error = miniapp_admin_id(request)
    if error:
        return error
    try:
        payload = await request.json()
    except (json.JSONDecodeError, web.HTTPException):
        return web.json_response({"error": "Не удалось определить запись."}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "Не удалось определить запись."}, status=400)
    slot_ids = parse_miniapp_slot_ids(payload)
    if slot_ids is None:
        return web.json_response({"error": "Не удалось определить запись."}, status=400)
    deleted = await asyncio.to_thread(delete_miniapp_bookings, slot_ids)
    if not deleted:
        return web.json_response({"error": "Запись уже снята или не найдена."}, status=404)
    return web.json_response({"ok": True})


def parse_miniapp_slot_ids(payload: dict[str, object]) -> Optional[list[int]]:
    """Принимает как одну запись, так и сгруппированный диапазон слотов."""
    raw_ids = payload.get("slot_ids")
    if raw_ids is None:
        raw_ids = [payload.get("slot_id")]
    if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 32:
        return None
    slot_ids: list[int] = []
    try:
        for value in raw_ids:
            if isinstance(value, bool):
                return None
            slot_id = int(value)
            if slot_id <= 0:
                return None
            slot_ids.append(slot_id)
    except (TypeError, ValueError):
        return None
    return slot_ids if len(slot_ids) == len(set(slot_ids)) else None


async def miniapp_healthcheck(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def start_miniapp_server() -> Optional[web.AppRunner]:
    if not WEBAPP_URL:
        logger.warning("WEBAPP_URL не задан; кнопка отчёта откроет CSV вместо Mini App")
        return None
    parsed_url = urlparse(WEBAPP_URL)
    if parsed_url.scheme != "https" or not parsed_url.hostname:
        raise RuntimeError("WEBAPP_URL должен быть публичным HTTPS URL")
    if not (WEBAPP_DIR / "index.html").is_file():
        raise RuntimeError(f"Не найден интерфейс отчёта: {WEBAPP_DIR / 'index.html'}")

    base_path = parsed_url.path.rstrip("/")
    app = web.Application(client_max_size=32 * 1024)
    app.router.add_get(f"{base_path}/", miniapp_index)
    app.router.add_get(f"{base_path}/api/report", miniapp_report_api)
    app.router.add_get(f"{base_path}/api/booking/availability", miniapp_availability_api)
    app.router.add_post(f"{base_path}/api/booking/create", miniapp_create_booking_api)
    app.router.add_post(f"{base_path}/api/booking/update", miniapp_update_booking_api)
    app.router.add_post(f"{base_path}/api/booking/delete", miniapp_delete_booking_api)
    app.router.add_get(f"{base_path}/healthz", miniapp_healthcheck)
    runner = web.AppRunner(app, access_log=logger)
    await runner.setup()
    site = web.TCPSite(runner, host=WEBAPP_HOST, port=WEBAPP_PORT)
    await site.start()
    logger.info("Mini App server запущен на %s:%s%s", WEBAPP_HOST, WEBAPP_PORT, base_path or "/")
    return runner


def book_slot(
    day: date,
    slot_time: str,
    user_id: int,
    first_name: str = "",
    last_name: Optional[str] = None,
    username: Optional[str] = None,
    description: str = "",
) -> bool:
    """Условное обновление в транзакции сериализует конкурирующие бронирования."""
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not is_booking_time_open(day, slot_time):
            connection.rollback()
            return False
        slot = connection.execute(
            "SELECT id FROM slots WHERE slot_date = ? AND slot_time = ? AND booked_by IS NULL",
            (day.isoformat(), slot_time),
        ).fetchone()
        if slot is None:
            connection.rollback()
            return False
        changed = connection.execute(
            """UPDATE slots
               SET booked_by = ?, booked_name = ?, booked_username = ?, description = ?
               WHERE id = ? AND booked_by IS NULL""",
            (
                user_id,
                " ".join(part for part in (first_name, last_name) if part).strip() or None,
                username,
                description,
                slot["id"],
            ),
        ).rowcount
        if changed != 1:
            connection.rollback()
            return False
        connection.execute(
            "INSERT INTO bookings(slot_id, user_id) VALUES (?, ?)", (slot["id"], user_id)
        )
        connection.commit()
        return True
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def book_entire_day(
    day: date,
    user_id: int,
    first_name: str,
    last_name: Optional[str],
    username: Optional[str],
    description: str,
) -> int:
    """Бронирует весь день только если каждый его слот ещё свободен."""
    connection = connect_db()
    client_name = " ".join(part for part in (first_name, last_name) if part).strip() or None
    working_hours = working_hours_for(day)
    placeholders = ", ".join("?" for _ in working_hours)
    try:
        connection.execute("BEGIN IMMEDIATE")
        slots = connection.execute(
            f"""SELECT id, slot_time, booked_by FROM slots
                WHERE slot_date = ? AND slot_time IN ({placeholders})
                ORDER BY slot_time""",
            (day.isoformat(), *working_hours),
        ).fetchall()
        if not slots or any(
            slot["booked_by"] is not None or not is_booking_time_open(day, slot["slot_time"])
            for slot in slots
        ):
            connection.rollback()
            return 0

        connection.execute(
            f"""UPDATE slots
               SET booked_by = ?, booked_name = ?, booked_username = ?, description = ?
               WHERE slot_date = ? AND booked_by IS NULL
                 AND slot_time IN ({placeholders})""",
            (user_id, client_name, username, description, day.isoformat(), *working_hours),
        )
        connection.executemany(
            "INSERT INTO bookings(slot_id, user_id) VALUES (?, ?)",
            ((slot["id"], user_id) for slot in slots),
        )
        connection.commit()
        return len(slots)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def admin_book_slot(day: date, slot_time: str, description: str, importance: str) -> bool:
    """Администратор вручную помечает слот занятым/недоступным."""
    connection = connect_db()
    try:
        changed = connection.execute(
            """UPDATE slots SET booked_by = -1, description = ?, importance = ?,
                      booked_name = 'Администратор', booked_username = NULL
               WHERE slot_date = ? AND slot_time = ? AND booked_by IS NULL""",
            (description or None, importance, day.isoformat(), slot_time),
        ).rowcount
        return changed == 1
    finally:
        connection.close()


def update_slot_note(day: date, slot_time: str, description: str, importance: str) -> bool:
    connection = connect_db()
    try:
        changed = connection.execute(
            """UPDATE slots SET description = ?, importance = ?
               WHERE slot_date = ? AND slot_time = ? AND booked_by IS NOT NULL""",
            (description or None, importance, day.isoformat(), slot_time),
        ).rowcount
        return changed == 1
    finally:
        connection.close()


def release_slot(day: date, slot_time: str) -> bool:
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        slot = connection.execute(
            "SELECT id FROM slots WHERE slot_date = ? AND slot_time = ? AND booked_by IS NOT NULL",
            (day.isoformat(), slot_time),
        ).fetchone()
        if slot is None:
            connection.rollback()
            return False
        connection.execute("DELETE FROM bookings WHERE slot_id = ?", (slot["id"],))
        connection.execute(
            "UPDATE slots SET booked_by = NULL, description = NULL, importance = 'обычная', booked_name = NULL, booked_username = NULL, booking_source = 'telegram' WHERE id = ?",
            (slot["id"],),
        )
        connection.commit()
        return True
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def release_day(day: date) -> int:
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        ids = [row["id"] for row in connection.execute(
            "SELECT id FROM slots WHERE slot_date = ? AND booked_by IS NOT NULL", (day.isoformat(),)
        )]
        if ids:
            connection.executemany("DELETE FROM bookings WHERE slot_id = ?", ((item,) for item in ids))
            connection.execute(
                "UPDATE slots SET booked_by = NULL, description = NULL, importance = 'обычная', booked_name = NULL, booked_username = NULL, booking_source = 'telegram' WHERE slot_date = ?",
                (day.isoformat(),),
            )
        connection.commit()
        return len(ids)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + month - 1 + delta
    return index // 12, index % 12 + 1


def parse_day(value: str) -> Optional[date]:
    try:
        parsed = date.fromisoformat(value)
        return parsed if parsed.isoformat() == value else None
    except ValueError:
        return None


def is_booking_time_open(day: date, slot_time: str) -> bool:
    if day < date.today():
        return False
    if day > date.today():
        return True
    try:
        return datetime.strptime(slot_time, "%H:%M").time() > datetime.now().time()
    except ValueError:
        return False


def availability_mark(free: int, total: int) -> str:
    """Возвращает наглядный статус с учётом числа занятых слотов дня."""
    if total <= 0 or free <= 0:
        return "❌"
    busy = max(0, total - free)
    if free <= 2 or busy / total >= 0.4:
        return "🟡"
    return "🟢"


def month_keyboard(year: int, month: int) -> InlineKeyboardMarkup:
    counts = get_month_counts(year, month)
    today = date.today()
    rows = [[InlineKeyboardButton(text=name, callback_data="ignore") for name in WEEKDAYS]]
    for week in calendar.monthcalendar(year, month):
        row = []
        for number in week:
            if number == 0:
                row.append(InlineKeyboardButton(text=" ", callback_data="ignore"))
                continue
            current = date(year, month, number)
            free, total = counts.get(current, (0, 0))
            if current < today:
                label, callback = f"{number}·", "ignore"
            else:
                status = availability_mark(free, total)
                label = f"{number}{status}"
                callback = "ignore" if status == "❌" else f"day:{current.isoformat()}"
            row.append(InlineKeyboardButton(text=label, callback_data=callback))
        # В каждой неделе строго семь кнопок.
        rows.append(row)
    previous = shift_month(year, month, -1)
    following = shift_month(year, month, 1)
    rows.append([
        InlineKeyboardButton(text="⬅️ Пред.", callback_data=f"month:{previous[0]:04d}-{previous[1]:02d}"),
        InlineKeyboardButton(text="След. ➡️", callback_data=f"month:{following[0]:04d}-{following[1]:02d}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def start_keyboard(year: int, month: int, is_admin: bool) -> InlineKeyboardMarkup:
    rows = month_keyboard(year, month).inline_keyboard
    return InlineKeyboardMarkup(inline_keyboard=rows)


def main_reply_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    button_text = "🗓 Управление календарём" if is_admin else "📅 Календарь"
    buttons = [[KeyboardButton(text=button_text)]]
    buttons.append([KeyboardButton(text="📖 Помощь")])
    return ReplyKeyboardMarkup(
        keyboard=buttons,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите действие",
    )


def slots_keyboard(day: date) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    current_row: list[InlineKeyboardButton] = []
    day_slots = [slot for slot in get_day_slots(day) if slot["slot_time"] in working_hours_for(day)]
    for slot in day_slots:
        slot_time = slot["slot_time"]
        slot_free = slot["booked_by"] is None
        slot_open = slot_free and is_booking_time_open(day, slot_time)
        if not slot_free:
            button_text = f"🔒 {slot_time}"
        elif slot_open:
            button_text = f"🕒 {slot_time}"
        else:
            button_text = f"⌛ {slot_time}"
        button = InlineKeyboardButton(
            text=button_text,
            callback_data=f"book:{day.isoformat()}:{slot_time}" if slot_open else "ignore",
        )
        current_row.append(button)
        if len(current_row) == SLOT_COLUMNS:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)
    if day_slots and all(
        slot["booked_by"] is None and is_booking_time_open(day, slot["slot_time"])
        for slot in day_slots
    ):
        rows.append([InlineKeyboardButton(
            text="📅 Забронировать весь день",
            callback_data=f"bookday:{day.isoformat()}",
        )])
    elif day_slots:
        rows.append([InlineKeyboardButton(text="🔒 Весь день уже недоступен", callback_data="ignore")])
    rows.append([InlineKeyboardButton(text="📅 К календарю", callback_data=f"back:{day.isoformat()}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def month_text(year: int, month: int) -> str:
    return (
        f"📅 {MONTH_TITLES[month - 1]} {year}\n"
        "🟢 свободно · 🟡 мало мест · ❌ занято · · прошло"
    )


def day_text(day: date) -> str:
    return f"🕒 Свободное время на {day.day} {MONTHS[day.month - 1]}"


def admin_only(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def importance_mark(value: str) -> str:
    return {"обычная": "▫️", "важная": "❗", "срочная": "🚨"}.get(value, "▫️")


def admin_day_report(day: date) -> str:
    slots = get_day_slots(day)
    busy = [slot for slot in slots if slot["booked_by"] is not None]
    lines = [f"📋 Занятость за {day.isoformat()}"]
    if not busy:
        lines.append("Занятых слотов нет.")
    for slot in busy:
        desc = slot["description"] or "описание не задано"
        if slot["booked_by"] == -1:
            owner = "администраторская блокировка"
        else:
            owner = slot["booked_name"] or "Клиент"
            if slot["booked_username"]:
                owner += f" (@{slot['booked_username']})"
        lines.append(
            f"{importance_mark(slot['importance'])} {slot['slot_time']} — {slot['importance']}\n"
            f"   {desc}\n   {owner}"
        )
    lines.append("\nКоманды: /busy ДАТА ВРЕМЯ ВАЖНОСТЬ описание; /importance ДАТА ВРЕМЯ обычная|важная|срочная; /release ДАТА ВРЕМЯ; /release_day ДАТА")
    return "\n".join(lines)


def parse_importance(value: str) -> Optional[str]:
    aliases = {"обычная": "обычная", "важная": "важная", "срочная": "срочная"}
    return aliases.get(value.casefold())


def update_slot_description(day: date, slot_time: str, description: str) -> bool:
    connection = connect_db()
    try:
        changed = connection.execute(
            "UPDATE slots SET description = ? WHERE slot_date = ? AND slot_time = ? AND booked_by IS NOT NULL",
            (description or None, day.isoformat(), slot_time),
        ).rowcount
        return changed == 1
    finally:
        connection.close()


def update_slot_importance(day: date, slot_time: str, importance: str) -> bool:
    connection = connect_db()
    try:
        changed = connection.execute(
            "UPDATE slots SET importance = ? WHERE slot_date = ? AND slot_time = ? AND booked_by IS NOT NULL",
            (importance, day.isoformat(), slot_time),
        ).rowcount
        return changed == 1
    finally:
        connection.close()


def admin_calendar_keyboard(year: int, month: int) -> InlineKeyboardMarkup:
    counts = get_month_counts(year, month)
    today = date.today()
    rows = [[InlineKeyboardButton(text=name, callback_data="ignore") for name in WEEKDAYS]]
    for week in calendar.monthcalendar(year, month):
        row = []
        for number in week:
            if number == 0:
                row.append(InlineKeyboardButton(text=" ", callback_data="ignore"))
                continue
            day = date(year, month, number)
            free, total = counts.get(day, (0, 0))
            status = availability_mark(free, total)
            row.append(InlineKeyboardButton(
                text=f"{number}{status}",
                callback_data=f"admin:day:{day.isoformat()}",
            ))
        rows.append(row)
    prev_year, prev_month = shift_month(year, month, -1)
    next_year, next_month = shift_month(year, month, 1)
    rows.append([
        InlineKeyboardButton(text="⬅️ Пред.", callback_data=f"admin:month:{prev_year:04d}-{prev_month:02d}"),
        InlineKeyboardButton(text="Сегодня", callback_data=f"admin:day:{today.isoformat()}"),
        InlineKeyboardButton(text="След. ➡️", callback_data=f"admin:month:{next_year:04d}-{next_month:02d}"),
    ])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="admin:panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_day_keyboard(day: date) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for slot in get_day_slots(day):
        busy = slot["booked_by"] is not None
        icon = importance_mark(slot["importance"]) if busy else "➕"
        label = f"{icon} {slot['slot_time']}" + (" · занято" if busy else " · свободно")
        rows.append([InlineKeyboardButton(
            text=label,
            callback_data=f"admin:slot:{day.isoformat()}:{slot['slot_time']}",
        )])
    rows.append([InlineKeyboardButton(text="🔓 Освободить весь день", callback_data=f"admin:confirmday:{day.isoformat()}")])
    rows.append([InlineKeyboardButton(text="🔙 К выбору даты", callback_data=f"admin:month:{day:%Y-%m}")])
    rows.append([InlineKeyboardButton(text="⚙️ Команды", callback_data="admin:commands")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_day_text(day: date) -> str:
    slots = get_day_slots(day)
    busy = [slot for slot in slots if slot["booked_by"] is not None]
    lines = [f"📋 {day.isoformat()}", f"Занято: {len(busy)} из {len(slots)} слотов", ""]
    if busy:
        for slot in busy:
            lines.append(f"{importance_mark(slot['importance'])} {slot['slot_time']} — {slot['importance']}")
            lines.append(f"   {slot['description'] or 'Описание не задано'}")
    else:
        lines.append("Занятых слотов нет.")
    lines.extend(["", "Нажмите время для блокировки, просмотра или изменения записи."])
    return "\n".join(lines)


def get_slot(day: date, slot_time: str) -> Optional[sqlite3.Row]:
    connection = connect_db()
    try:
        return connection.execute(
            "SELECT slot_time, booked_by, description, importance, booked_name, booked_username FROM slots WHERE slot_date = ? AND slot_time = ?",
            (day.isoformat(), slot_time),
        ).fetchone()
    finally:
        connection.close()


def save_slot_profile(day: date, slot_time: str, name: str, username: Optional[str]) -> None:
    connection = connect_db()
    try:
        connection.execute(
            "UPDATE slots SET booked_name = ?, booked_username = ? WHERE slot_date = ? AND slot_time = ? AND booked_by > 0",
            (name or None, username, day.isoformat(), slot_time),
        )
    finally:
        connection.close()


def client_profile_html(slot: sqlite3.Row) -> str:
    user_id = int(slot["booked_by"])
    if user_id < 0:
        return "👤 Администраторская блокировка"
    full_name = (slot["booked_name"] or "Клиент").strip()
    username = slot["booked_username"]
    profile_url = f"https://t.me/{username}" if username else f"tg://user?id={user_id}"
    result = f'👤 <a href="{profile_url}">{html.escape(full_name)}</a>'
    if username:
        safe_username = html.escape(username, quote=True)
        result += f'\n🔗 <a href="https://t.me/{safe_username}">@{safe_username}</a>'
    else:
        result += "\n🔗 @username не указан · <a href=\"" + profile_url + "\">Открыть профиль</a>"
    return result


def admin_slot_text(day: date, slot_time: str, slot: sqlite3.Row) -> str:
    if slot["booked_by"] is None:
        return f"🟢 {day.isoformat()} в {slot_time}\nСлот свободен. Его можно закрыть для записи."
    return (
        f"🔒 {day.isoformat()} в {slot_time}\n"
        f"Важность: {slot['importance']}\n"
        f"Описание: {html.escape(slot['description'] or 'не задано')}\n"
        f"{client_profile_html(slot)}\n\nВыберите действие:"
    )


def admin_slot_keyboard(day: date, slot_time: str, busy: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if busy:
        rows.append([InlineKeyboardButton(text="📝 Изменить описание", callback_data=f"admin:desc:{day.isoformat()}:{slot_time}")])
        rows.extend([
            [InlineKeyboardButton(text=f"{importance_mark(value)} {value.title()}", callback_data=f"admin:importance:{day.isoformat()}:{slot_time}:{value}")]
            for value in ("обычная", "важная", "срочная")
        ])
        rows.append([InlineKeyboardButton(text="🧹 Освободить слот", callback_data=f"admin:confirmrelease:{day.isoformat()}:{slot_time}")])
    else:
        rows.append([InlineKeyboardButton(text="⛔ Отметить занятым", callback_data=f"admin:block:{day.isoformat()}:{slot_time}")])
    rows.append([InlineKeyboardButton(text="🔙 К списку времени", callback_data=f"admin:day:{day.isoformat()}")])
    rows.append([InlineKeyboardButton(text="⚙️ Команды", callback_data="admin:commands")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def edit_calendar(callback: CallbackQuery, year: int, month: int) -> None:
    await callback.message.edit_text(month_text(year, month), reply_markup=month_keyboard(year, month))


async def edit_slots(callback: CallbackQuery, day: date) -> None:
    await callback.message.edit_text(day_text(day), reply_markup=slots_keyboard(day))


async def ignore_handler(callback: CallbackQuery) -> None:
    # Старые клавиатуры могли содержать красные кнопки из-за отсутствия
    # записей в БД. Нажатие на такую ячейку перерисует выбранный месяц.
    lines = (callback.message.text or "").splitlines()
    header = lines[0].removeprefix("📅 ").split() if lines else []
    if len(header) == 2 and header[0] in MONTH_TITLES and header[1].isdigit():
        await callback.answer("Обновляю календарь…")
        try:
            await edit_calendar(
                callback, int(header[1]), MONTH_TITLES.index(header[0]) + 1
            )
        except TelegramBadRequest as error:
            if "message is not modified" not in str(error).lower():
                raise
        return
    await callback.answer()


@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    today = date.today()
    user_id = message.from_user.id
    is_admin = admin_only(user_id)
    if is_admin:
        await configure_admin_menu_button(message.bot, user_id)
    if message.from_user:
        logger.info("Получен /start от Telegram user_id=%s", user_id)
    if user_id not in KEYBOARD_SET_USER_IDS:
        await message.answer(
            "Выберите свободную дату в календаре ниже. Кнопки быстрого доступа — под строкой ввода.",
            reply_markup=main_reply_keyboard(is_admin),
        )
        KEYBOARD_SET_USER_IDS.add(user_id)
    old_screen = CALENDAR_SCREEN_IDS.get(user_id)
    screen_message = None
    if old_screen:
        try:
            await message.bot.edit_message_text(
                chat_id=old_screen[0],
                message_id=old_screen[1],
                text=month_text(today.year, today.month),
                reply_markup=start_keyboard(today.year, today.month, is_admin),
            )
            screen_message = old_screen
        except TelegramBadRequest:
            pass
    if screen_message is None:
        sent = await message.answer(
            month_text(today.year, today.month),
            reply_markup=start_keyboard(today.year, today.month, is_admin),
        )
        screen_message = (sent.chat.id, sent.message_id)
    CALENDAR_SCREEN_IDS[user_id] = screen_message


@router.message(F.text == "📅 Календарь")
@router.message(F.text == "/calendar")
async def calendar_menu_button(message: Message) -> None:
    today = date.today()
    old_screen = CALENDAR_SCREEN_IDS.get(message.from_user.id)
    if old_screen:
        try:
            await message.bot.edit_message_text(
                chat_id=old_screen[0], message_id=old_screen[1],
                text=month_text(today.year, today.month),
                reply_markup=month_keyboard(today.year, today.month),
            )
            return
        except TelegramBadRequest:
            pass
    sent = await message.answer(month_text(today.year, today.month), reply_markup=month_keyboard(today.year, today.month))
    CALENDAR_SCREEN_IDS[message.from_user.id] = (sent.chat.id, sent.message_id)


@router.message(F.text == "🗓 Управление календарём")
@router.message(F.text == "🛠 Админ-панель")  # совместимость со старой клавиатурой до следующего /start
async def admin_menu_button(message: Message) -> None:
    if not admin_only(message.from_user.id):
        await message.answer("У вас нет доступа к админ-панели.")
        return
    await show_admin_home(message)


@router.message(F.text == "⚙️ Команды")
@router.message(F.text == "/commands")
async def admin_commands_button(message: Message) -> None:
    if not admin_only(message.from_user.id):
        return
    await show_admin_commands(message)


@router.message(F.text == "📊 Отчёт по броням")
async def admin_report_button(message: Message) -> None:
    if not admin_only(message.from_user.id):
        return
    await show_admin_report(message)


@router.message(F.text == "/today")
async def admin_today_command(message: Message) -> None:
    if not admin_only(message.from_user.id):
        await message.answer("Команда доступна только администраторам.")
        return
    today = date.today()
    old_screen = ADMIN_SCREEN_IDS.get(message.from_user.id)
    if old_screen:
        try:
            await message.bot.edit_message_text(
                chat_id=old_screen[0],
                message_id=old_screen[1],
                text=admin_day_text(today),
                reply_markup=admin_day_keyboard(today),
            )
            return
        except TelegramBadRequest:
            pass
    sent = await message.answer(admin_day_text(today), reply_markup=admin_day_keyboard(today))
    ADMIN_SCREEN_IDS[message.from_user.id] = (sent.chat.id, sent.message_id)


async def show_admin_home(target: Message | CallbackQuery) -> None:
    text = "🗓 Управление календарём\n\nВыберите действие:"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📆 Расписание и занятость", callback_data=f"admin:month:{date.today():%Y-%m}")],
        [InlineKeyboardButton(text="📋 Занятость сегодня", callback_data=f"admin:day:{date.today().isoformat()}")],
        [InlineKeyboardButton(text="📊 Отчёт по броням", callback_data="admin:report")],
        [InlineKeyboardButton(text="⚙️ Команды", callback_data="admin:commands")],
    ])
    if isinstance(target, CallbackQuery):
        ADMIN_SCREEN_IDS[target.from_user.id] = (target.message.chat.id, target.message.message_id)
        await target.message.edit_text(text, reply_markup=keyboard)
    else:
        old_screen = ADMIN_SCREEN_IDS.get(target.from_user.id)
        if old_screen:
            try:
                await target.bot.edit_message_text(
                    chat_id=old_screen[0], message_id=old_screen[1], text=text, reply_markup=keyboard
                )
                return
            except TelegramBadRequest:
                pass
        sent = await target.answer(text, reply_markup=keyboard)
        ADMIN_SCREEN_IDS[target.from_user.id] = (sent.chat.id, sent.message_id)


async def show_admin_commands(target: Message | CallbackQuery) -> None:
    text = "⚙️ Команды управления\nВыберите действие, затем дату и время кнопками:"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 Настроить сегодня", callback_data="admin:cmd:today")],
        [InlineKeyboardButton(text="📆 Выбрать дату", callback_data="admin:cmd:calendar")],
        [InlineKeyboardButton(text="⛔ Закрыть свободный слот", callback_data="admin:cmd:block")],
        [InlineKeyboardButton(text="✏️ Описание и важность", callback_data="admin:cmd:edit")],
        [InlineKeyboardButton(text="🔓 Освободить слот или день", callback_data="admin:cmd:release")],
        [InlineKeyboardButton(text="📊 Отчёт по броням", callback_data="admin:report")],
        [InlineKeyboardButton(text="🏠 Управление календарём", callback_data="admin:panel")],
    ])
    if isinstance(target, CallbackQuery):
        ADMIN_SCREEN_IDS[target.from_user.id] = (target.message.chat.id, target.message.message_id)
        await target.message.edit_text(text, reply_markup=keyboard)
        return
    old_screen = ADMIN_SCREEN_IDS.get(target.from_user.id)
    if old_screen:
        try:
            await target.bot.edit_message_text(
                chat_id=old_screen[0], message_id=old_screen[1], text=text, reply_markup=keyboard
            )
            return
        except TelegramBadRequest:
            pass
    sent = await target.answer(text, reply_markup=keyboard)
    ADMIN_SCREEN_IDS[target.from_user.id] = (sent.chat.id, sent.message_id)


@router.callback_query(F.data == "admin:report")
async def admin_report_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    ADMIN_SCREEN_IDS[callback.from_user.id] = (callback.message.chat.id, callback.message.message_id)
    await callback.answer()
    await show_admin_report(callback)


async def show_admin_report(target: Message | CallbackQuery) -> None:
    report_buttons: list[list[InlineKeyboardButton]] = []
    if WEBAPP_URL and urlparse(WEBAPP_URL).scheme == "https":
        report_buttons.append([
            InlineKeyboardButton(
                text="📊 Открыть сводку",
                web_app=WebAppInfo(url=WEBAPP_URL.rstrip("/") + "/"),
            )
        ])
    else:
        report_buttons.append([
            InlineKeyboardButton(text="⚠️ Настроить Mini App", callback_data="admin:report:setup")
        ])
    report_buttons.extend([
        [InlineKeyboardButton(text="📥 Скачать CSV-отчёт", callback_data="admin:report:download")],
        [InlineKeyboardButton(text="🔙 Назад к управлению", callback_data="admin:panel")],
    ])
    text = (
        "📊 Сводка по записям\n\n"
        "Нажмите «Открыть сводку» внизу чата. Там собраны занятые дни и часы, "
        "клиенты, описания и поиск. Таблицу можно скачать кнопкой «Скачать CSV-отчёт»."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=report_buttons)
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=keyboard)
        return
    old_screen = ADMIN_SCREEN_IDS.get(target.from_user.id)
    if old_screen:
        try:
            await target.bot.edit_message_text(
                chat_id=old_screen[0], message_id=old_screen[1], text=text,
                reply_markup=keyboard,
            )
            return
        except TelegramBadRequest:
            pass
    sent = await target.answer(text, reply_markup=keyboard)
    ADMIN_SCREEN_IDS[target.from_user.id] = (sent.chat.id, sent.message_id)


@router.callback_query(F.data == "admin:report:setup")
async def admin_report_setup_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    await callback.answer(
        "Для запуска Mini App нужен публичный HTTPS адрес в WEBAPP_URL и настроенный HTTPS reverse proxy.",
        show_alert=True,
    )


@router.callback_query(F.data == "admin:report:download")
async def admin_report_download_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    await callback.answer("Формирую отчёт…")
    report, booking_count, day_count, by_time = await asyncio.to_thread(build_booking_report)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M")
    caption = (
        f"Отчёт сформирован {datetime.now():%d.%m.%Y %H:%M}.\n"
        f"Активных броней и блокировок: {booking_count}; дней с занятостью: {day_count}; "
        f"временных слотов с записями: {len(by_time)}."
    )
    await callback.message.answer_document(
        BufferedInputFile(report, filename=f"booking-report-{timestamp}.csv"),
        caption=caption,
    )


@router.callback_query(F.data == "admin:panel")
async def admin_panel_callback(callback: CallbackQuery) -> None:
    if not admin_only(callback.from_user.id):
        await callback.answer(f"Ваш Telegram ID: {callback.from_user.id}", show_alert=True)
        await callback.message.answer(
            f"Ваш Telegram ID: `{callback.from_user.id}`\n"
            "Передайте его владельцу бота для добавления в ADMIN_IDS, затем нажмите /start.",
            parse_mode="Markdown",
        )
        return
    await callback.answer()
    await show_admin_home(callback)


async def require_admin(callback: CallbackQuery) -> bool:
    if not admin_only(callback.from_user.id):
        await callback.answer("Доступ только администраторам.", show_alert=True)
        return False
    return True


@router.callback_query(F.data == "admin:commands")
async def admin_commands_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    await callback.answer()
    await show_admin_commands(callback)


@router.callback_query(F.data.startswith("admin:cmd:"))
async def admin_command_action(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    action = callback.data.removeprefix("admin:cmd:")
    if action == "today":
        selected = date.today()
        await callback.answer()
        await callback.message.edit_text(
            admin_day_text(selected), reply_markup=admin_day_keyboard(selected)
        )
        return
    titles = {
        "calendar": "Выберите дату для просмотра и настройки слотов.",
        "block": "Закрытие времени: выберите дату, затем свободный слот.",
        "edit": "Изменение записи: выберите дату, затем занятый слот.",
        "release": "Освобождение времени: выберите дату и занятый слот или весь день.",
    }
    if action not in titles:
        await callback.answer("Неизвестная команда.", show_alert=True)
        return
    await callback.answer()
    today = date.today()
    await callback.message.edit_text(
        titles[action],
        reply_markup=admin_calendar_keyboard(today.year, today.month),
    )


@router.callback_query(F.data.startswith("admin:month:"))
async def admin_month_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    value = callback.data.removeprefix("admin:month:")
    try:
        parsed = datetime.strptime(value, "%Y-%m")
        if parsed.strftime("%Y-%m") != value:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный месяц.", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text(
        "📆 Выберите дату. 🟢 свободно · 🟡 мало мест · ❌ занято:",
        reply_markup=admin_calendar_keyboard(parsed.year, parsed.month),
    )


@router.callback_query(F.data.startswith("admin:day:"))
async def admin_day_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    selected = parse_day(callback.data.removeprefix("admin:day:"))
    if selected is None:
        await callback.answer("Некорректная дата.", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text(admin_day_text(selected), reply_markup=admin_day_keyboard(selected))


@router.callback_query(F.data.startswith("admin:slot:"))
async def admin_slot_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    PENDING_ADMIN_DESCRIPTION.pop(callback.from_user.id, None)
    parts = callback.data.removeprefix("admin:slot:").split(":", 1)
    if len(parts) != 2:
        await callback.answer("Некорректный слот.", show_alert=True)
        return
    selected = parse_day(parts[0])
    slot_time = parts[1]
    slot = await asyncio.to_thread(get_slot, selected, slot_time) if selected else None
    if slot is None:
        await callback.answer("Слот не найден.", show_alert=True)
        await callback.message.edit_text("Слот не найден.")
        return
    await callback.answer()
    busy = slot["booked_by"] is not None
    if busy:
        if slot["booked_by"] > 0 and (not slot["booked_name"] or not slot["booked_username"]):
            try:
                profile = await callback.bot.get_chat(slot["booked_by"])
                profile_name = " ".join(part for part in (profile.first_name, profile.last_name) if part).strip()
                profile_username = profile.username
                if profile_name or profile_username:
                    await asyncio.to_thread(save_slot_profile, selected, slot_time, profile_name, profile_username)
                    slot = await asyncio.to_thread(get_slot, selected, slot_time)
            except (TelegramBadRequest, TelegramNetworkError):
                logger.info("Профиль клиента %s недоступен через Telegram API", slot["booked_by"])
            slot = await asyncio.to_thread(get_slot, selected, slot_time)
    text = admin_slot_text(selected, slot_time, slot)
    await callback.message.edit_text(
        text,
        reply_markup=admin_slot_keyboard(selected, slot_time, busy),
        parse_mode="HTML" if busy else None,
        link_preview_options=LinkPreviewOptions(is_disabled=True) if busy else None,
    )


@router.callback_query(F.data.startswith("admin:block:"))
async def admin_block_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    parts = callback.data.removeprefix("admin:block:").split(":", 1)
    selected = parse_day(parts[0]) if len(parts) == 2 else None
    if selected is None:
        await callback.answer("Некорректный слот.", show_alert=True)
        return
    ok = await asyncio.to_thread(admin_book_slot, selected, parts[1], "Заблокировано администратором", "обычная")
    if not ok:
        await callback.answer("Слот уже занят или не найден.", show_alert=True)
        return
    await callback.answer("Слот заблокирован")
    await callback.message.edit_text(
        f"🔒 {selected.isoformat()} в {parts[1]}\nСлот закрыт для клиентов. Добавьте описание или измените важность.",
        reply_markup=admin_slot_keyboard(selected, parts[1], True),
    )


@router.callback_query(F.data.startswith("admin:importance:"))
async def admin_importance_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    parts = callback.data.removeprefix("admin:importance:").split(":")
    if len(parts) != 4:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    selected = parse_day(parts[0])
    slot_time = parts[1] + ":" + parts[2]
    importance = parse_importance(parts[3])
    if not selected or not importance:
        await callback.answer("Некорректная дата или важность.", show_alert=True)
        return
    await callback.answer()
    await asyncio.to_thread(update_slot_importance, selected, slot_time, importance)
    slot = await asyncio.to_thread(get_slot, selected, slot_time)
    if slot is None or slot["booked_by"] is None:
        await callback.message.edit_text("Слот уже освободили.")
        return
    client_info = client_profile_html(slot)
    await callback.message.edit_text(
        f"🔒 {selected.isoformat()} в {slot_time}\nВажность: {slot['importance']}\n"
        f"Описание: {html.escape(slot['description'] or 'не задано')}\n{client_info}\n\nВыберите действие:",
        reply_markup=admin_slot_keyboard(selected, slot_time, True),
        parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


@router.callback_query(F.data.startswith("admin:confirmrelease:"))
async def admin_confirm_release_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    parts = callback.data.removeprefix("admin:confirmrelease:").split(":", 1)
    selected = parse_day(parts[0]) if len(parts) == 2 else None
    if not selected:
        await callback.answer("Некорректный слот.", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text(
        f"Снять занятость {selected.isoformat()} в {parts[1]}? Слот снова станет доступен клиентам.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Да, освободить", callback_data=f"admin:release:{selected.isoformat()}:{parts[1]}")],
            [InlineKeyboardButton(text="Отмена", callback_data=f"admin:slot:{selected.isoformat()}:{parts[1]}")],
        ]),
    )


@router.callback_query(F.data.startswith("admin:release:"))
async def admin_release_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    parts = callback.data.removeprefix("admin:release:").split(":", 1)
    selected = parse_day(parts[0]) if len(parts) == 2 else None
    if not selected:
        await callback.answer("Некорректный слот.", show_alert=True)
        return
    await callback.answer()
    await asyncio.to_thread(release_slot, selected, parts[1])
    await callback.message.edit_text(
        f"✅ Слот {parts[1]} освобождён. Он снова доступен для бронирования.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 К расписанию дня", callback_data=f"admin:day:{selected.isoformat()}")
        ]]),
    )


@router.callback_query(F.data.startswith("admin:confirmday:"))
async def admin_confirm_release_day(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    value = callback.data.removeprefix("admin:confirmday:")
    selected = parse_day(value)
    if not selected:
        await callback.answer("Некорректная дата.", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text(
        f"Освободить все занятые слоты за {selected.isoformat()}?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Да, освободить день", callback_data=f"admin:releaseall:{value}")],
            [InlineKeyboardButton(text="Отмена", callback_data=f"admin:day:{value}")],
        ]),
    )


@router.callback_query(F.data.startswith("admin:releaseall:"))
async def admin_release_day_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    selected = parse_day(callback.data.removeprefix("admin:releaseall:"))
    if not selected:
        await callback.answer("Некорректная дата.", show_alert=True)
        return
    await callback.answer()
    count = await asyncio.to_thread(release_day, selected)
    await callback.message.edit_text(
        f"✅ Освобождено слотов: {count}.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 К расписанию дня", callback_data=f"admin:day:{selected.isoformat()}")
        ]]),
    )


@router.callback_query(F.data.startswith("admin:desc:"))
async def admin_description_prompt(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    parts = callback.data.removeprefix("admin:desc:").split(":", 1)
    selected = parse_day(parts[0]) if len(parts) == 2 else None
    if not selected:
        await callback.answer("Некорректный слот.", show_alert=True)
        return
    await callback.answer()
    PENDING_ADMIN_DESCRIPTION[callback.from_user.id] = (
        selected.isoformat(), parts[1], callback.message.chat.id, callback.message.message_id
    )
    await callback.message.edit_text(
        f"📝 Отправьте новое описание для {selected.isoformat()} в {parts[1]} отдельным сообщением.\n"
        "Для отмены нажмите кнопку ниже.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔙 Назад к записи", callback_data=f"admin:slot:{selected.isoformat()}:{parts[1]}")
        ]]),
    )


@router.message(F.text == "/cancel")
async def cancel_admin_description(message: Message) -> None:
    booking = PENDING_BOOKING_DESCRIPTION.pop(message.from_user.id, None)
    admin_edit = PENDING_ADMIN_DESCRIPTION.pop(message.from_user.id, None)
    if booking:
        day_value, _, chat_id, screen_id, prompt_id = booking
        selected = parse_day(day_value)
        await delete_message_quietly(message.bot, chat_id, prompt_id)
        if selected:
            try:
                await message.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=screen_id,
                    text=month_text(selected.year, selected.month),
                    reply_markup=month_keyboard(selected.year, selected.month),
                )
            except TelegramBadRequest:
                pass
    elif admin_edit:
        day_value, slot_time, chat_id, screen_id = admin_edit
        selected = parse_day(day_value)
        slot = await asyncio.to_thread(get_slot, selected, slot_time) if selected else None
        if selected and slot:
            await message.bot.edit_message_text(
                chat_id=chat_id,
                message_id=screen_id,
                text=admin_slot_text(selected, slot_time, slot),
                reply_markup=admin_slot_keyboard(selected, slot_time, slot["booked_by"] is not None),
                parse_mode="HTML" if slot["booked_by"] is not None else None,
                link_preview_options=LinkPreviewOptions(is_disabled=True) if slot["booked_by"] is not None else None,
            )
    await delete_message_quietly(message.bot, message.chat.id, message.message_id)


@router.message(F.text & ~F.text.startswith("/") & (F.text != "📖 Помощь") & (F.text != "📚 Помощь") & (F.text != "Помощь"))
async def save_admin_description(message: Message) -> None:
    booking = PENDING_BOOKING_DESCRIPTION.get(message.from_user.id)
    if booking:
        day_value, slot_time, chat_id, message_id, prompt_id = booking
        description = (message.text or "").strip()
        if not description:
            await message.answer("Описание обязательно. Отправьте его текстом или /cancel для отмены.")
            await delete_message_quietly(message.bot, message.chat.id, message.message_id)
            return
        if len(description) > MAX_BOOKING_DESCRIPTION_LENGTH:
            await message.answer(
                f"Описание слишком длинное. Максимум {MAX_BOOKING_DESCRIPTION_LENGTH} символов."
            )
            await delete_message_quietly(message.bot, message.chat.id, message.message_id)
            return
        selected = parse_day(day_value)
        if selected is None or selected < date.today():
            PENDING_BOOKING_DESCRIPTION.pop(message.from_user.id, None)
            await message.answer("Дата уже недоступна. Начните запись заново через /start.")
            await delete_message_quietly(message.bot, message.chat.id, message.message_id)
            await delete_message_quietly(message.bot, chat_id, prompt_id)
            return
        try:
            if slot_time is None:
                count = await asyncio.to_thread(
                    book_entire_day,
                    selected,
                    message.from_user.id,
                    message.from_user.first_name,
                    message.from_user.last_name,
                    message.from_user.username,
                    description,
                )
                success = count > 0
            else:
                success = await asyncio.to_thread(
                    book_slot,
                    selected,
                    slot_time,
                    message.from_user.id,
                    message.from_user.first_name,
                    message.from_user.last_name,
                    message.from_user.username,
                    description,
                )
                count = 1 if success else 0
        except sqlite3.Error:
            logger.exception("Не удалось сохранить бронирование с описанием")
            await message.answer("Не удалось сохранить запись. Попробуйте ещё раз или отправьте /cancel.")
            await delete_message_quietly(message.bot, message.chat.id, message.message_id)
            return

        PENDING_BOOKING_DESCRIPTION.pop(message.from_user.id, None)
        if success:
            if slot_time is None:
                confirmation = (
                    f"✅ Забронирован весь день: {selected.isoformat()}\n"
                    f"Временных слотов: {count}\nОписание: {description}\n\n"
                    f"{month_text(selected.year, selected.month)}"
                )
            else:
                confirmation = (
                    f"✅ Вы записаны на {selected.day} {MONTHS[selected.month - 1]} в {slot_time}.\n"
                    f"Описание: {description}\n\n{month_text(selected.year, selected.month)}"
                )
            await message.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=confirmation,
                reply_markup=month_keyboard(selected.year, selected.month),
            )
        else:
            try:
                await message.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=(
                        "⚠️ Слот или часть дня уже заняли. Обновил календарь.\n\n"
                        f"{month_text(selected.year, selected.month)}"
                    ),
                    reply_markup=month_keyboard(selected.year, selected.month),
                )
            except TelegramBadRequest:
                logger.info("Не удалось обновить экран слотов после конфликта")
        await delete_message_quietly(message.bot, chat_id, prompt_id)
        await delete_message_quietly(message.bot, message.chat.id, message.message_id)
        return

    pending = PENDING_ADMIN_DESCRIPTION.get(message.from_user.id)
    if not pending or not admin_only(message.from_user.id):
        return
    day_value, slot_time, chat_id, screen_id = pending
    selected = parse_day(day_value)
    if selected:
        await asyncio.to_thread(update_slot_description, selected, slot_time, message.text.strip())
        slot = await asyncio.to_thread(get_slot, selected, slot_time)
        if slot:
            await message.bot.edit_message_text(
                chat_id=chat_id,
                message_id=screen_id,
                text=admin_slot_text(selected, slot_time, slot),
                reply_markup=admin_slot_keyboard(selected, slot_time, slot["booked_by"] is not None),
                parse_mode="HTML" if slot["booked_by"] is not None else None,
                link_preview_options=LinkPreviewOptions(is_disabled=True) if slot["booked_by"] is not None else None,
            )
    PENDING_ADMIN_DESCRIPTION.pop(message.from_user.id, None)
    await delete_message_quietly(message.bot, message.chat.id, message.message_id)


@router.message(F.text == "/myid")
async def my_id_handler(message: Message) -> None:
    await message.answer(f"Ваш Telegram ID: {message.from_user.id}")


@router.message(F.text == "/help")
@router.message(F.text == "📖 Помощь")
@router.message(F.text == "📚 Помощь")
@router.message(F.text == "Помощь")
async def user_help(message: Message) -> None:
    await message.answer(
        "📖 <b>Руководство пользователя</b>\nВыберите нужный раздел:",
        reply_markup=guide_keyboard(message.from_user.id),
        parse_mode="HTML",
    )


def guide_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="📗 Инструкция клиента", callback_data="guide:client")]]
    if admin_only(user_id):
        rows.append([InlineKeyboardButton(text="🛠 Инструкция администратора", callback_data="guide:admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def guide_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="↩️ К разделам руководства", callback_data="guide:menu")
    ]])


CLIENT_GUIDE = (
    "📗 <b>Инструкция для клиента</b>\n"
    "1. Отправьте /start и выберите свободный день.\n"
    "2. Нажмите доступное время 🕒 или «Забронировать весь день», если все слоты свободны.\n"
    "3. Отправьте обязательное описание бронирования (до 500 символов).\n"
    "4. Дождитесь подтверждения. Для отмены ввода отправьте /cancel.\n\n"
    "В календаре: 🟢 — свободно, 🟡 — осталось мало мест, ❌ — мест нет, · — прошедший день. Полностью занятый день выбрать нельзя.\n"
    "Если слот одновременно выбрал другой человек, бот сообщит об этом и обновит расписание."
)

ADMIN_GUIDE = (
    "🛠 <b>Инструкция администратора</b>\n"
    "Нажмите нижнюю кнопку «Управление календарём». Выберите расписание или занятость сегодня, затем дату и слот. Красные и полностью занятые даты тоже открываются для настроек. Кнопка «Сегодня» сразу открывает настройки текущей даты.\n"
    "Карточка показывает клиента, описание и важность. В сводке можно изменить описание и важность, а также перенести запись на другую дату и время: длительность сгруппированного интервала сохранится. Прошедшие записи доступны при выборе произвольного периода. В календаре можно закрыть свободное время или освободить слот/день с подтверждением.\n\n"
    "Клиенты могут бронировать отдельное время или весь день, только если все слоты на этот день свободны; описание обязательно.\n\n"
    "Административные действия находятся в нижней кнопке «Команды». Выберите операцию и следуйте кнопкам даты и времени. Для выхода из ввода описания используйте «Отмена»."
)


@router.callback_query(F.data == "guide:menu")
async def guide_menu_callback(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.edit_text(
        "📖 <b>Руководство пользователя</b>\nВыберите нужный раздел:",
        reply_markup=guide_keyboard(callback.from_user.id),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "guide:client")
async def guide_client_callback(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.edit_text(CLIENT_GUIDE, reply_markup=guide_back_keyboard(), parse_mode="HTML")


@router.callback_query(F.data == "guide:admin")
async def guide_admin_callback(callback: CallbackQuery) -> None:
    if not admin_only(callback.from_user.id):
        await callback.answer("Раздел доступен только администраторам.", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text(ADMIN_GUIDE, reply_markup=guide_back_keyboard(), parse_mode="HTML")


@router.message(F.text.startswith("/admin"))
async def admin_help(message: Message) -> None:
    if not admin_only(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    await show_admin_home(message)


@router.message(F.text.startswith("/day"))
async def admin_day(message: Message) -> None:
    if not admin_only(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    parts = (message.text or "").split()
    selected = parse_day(parts[1]) if len(parts) == 2 else None
    if selected is None:
        await message.answer("Формат: /day YYYY-MM-DD")
        return
    await message.answer(await asyncio.to_thread(admin_day_report, selected))


@router.message(F.text.startswith("/busy"))
async def admin_busy(message: Message) -> None:
    if not admin_only(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    parts = (message.text or "").split(maxsplit=4)
    if len(parts) < 4:
        await message.answer("Формат: /busy YYYY-MM-DD HH:MM обычная|важная|срочная описание")
        return
    selected = parse_day(parts[1])
    importance = parse_importance(parts[3])
    try:
        valid_time = datetime.strptime(parts[2], "%H:%M").strftime("%H:%M") == parts[2]
    except ValueError:
        valid_time = False
    if selected is None or not valid_time or importance is None:
        await message.answer("Проверьте дату, время и важность. Важность: обычная, важная или срочная.")
        return
    ok = await asyncio.to_thread(admin_book_slot, selected, parts[2], parts[4] if len(parts) > 4 else "", importance)
    await message.answer("Слот отмечен занятым.\n" + await asyncio.to_thread(admin_day_report, selected) if ok else "Слот не найден или уже занят.")


@router.message(F.text.startswith("/importance"))
async def admin_importance(message: Message) -> None:
    if not admin_only(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    parts = (message.text or "").split(maxsplit=4)
    if len(parts) < 4:
        await message.answer("Формат: /importance YYYY-MM-DD HH:MM обычная|важная|срочная описание")
        return
    selected = parse_day(parts[1])
    importance = parse_importance(parts[3])
    try:
        valid_time = datetime.strptime(parts[2], "%H:%M").strftime("%H:%M") == parts[2]
    except ValueError:
        valid_time = False
    if selected is None or not valid_time or importance is None:
        await message.answer("Проверьте дату, время и важность.")
        return
    ok = await asyncio.to_thread(update_slot_note, selected, parts[2], parts[4] if len(parts) > 4 else "", importance)
    await message.answer("Пометка обновлена.\n" + await asyncio.to_thread(admin_day_report, selected) if ok else "Занятый слот не найден.")


@router.message(F.text.startswith("/release_day"))
async def admin_release_day(message: Message) -> None:
    if not admin_only(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    parts = (message.text or "").split()
    selected = parse_day(parts[1]) if len(parts) == 2 else None
    if selected is None:
        await message.answer("Формат: /release_day YYYY-MM-DD")
        return
    count = await asyncio.to_thread(release_day, selected)
    await message.answer(f"Освобождено слотов: {count}.\n" + await asyncio.to_thread(admin_day_report, selected))


@router.message(F.text.startswith("/release"))
async def admin_release(message: Message) -> None:
    if not admin_only(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    parts = (message.text or "").split()
    selected = parse_day(parts[1]) if len(parts) == 3 else None
    try:
        valid_time = len(parts) == 3 and datetime.strptime(parts[2], "%H:%M").strftime("%H:%M") == parts[2]
    except ValueError:
        valid_time = False
    if selected is None or not valid_time:
        await message.answer("Формат: /release YYYY-MM-DD HH:MM")
        return
    ok = await asyncio.to_thread(release_slot, selected, parts[2])
    await message.answer("Слот освобождён.\n" + await asyncio.to_thread(admin_day_report, selected) if ok else "Занятый слот не найден.")


@router.callback_query(F.data == "ignore")
async def ignore_callback(callback: CallbackQuery) -> None:
    await ignore_handler(callback)


@router.callback_query(F.data.startswith("month:"))
async def month_handler(callback: CallbackQuery) -> None:
    value = callback.data.removeprefix("month:")
    try:
        parsed = datetime.strptime(value, "%Y-%m")
        if parsed.strftime("%Y-%m") != value:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный месяц.", show_alert=True)
        return
    await callback.answer()
    try:
        await edit_calendar(callback, parsed.year, parsed.month)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


@router.callback_query(F.data.startswith("day:"))
async def day_handler(callback: CallbackQuery) -> None:
    selected = parse_day(callback.data.removeprefix("day:"))
    if selected is None or selected < date.today():
        await callback.answer("Эту дату выбрать нельзя.", show_alert=True)
        return
    slots = await asyncio.to_thread(get_day_slots, selected)
    slots = [slot for slot in slots if slot["slot_time"] in working_hours_for(selected)]
    if not any(
        slot["booked_by"] is None and is_booking_time_open(selected, slot["slot_time"])
        for slot in slots
    ):
        await callback.answer("На этот день свободных мест нет.", show_alert=True)
        return
    await callback.answer()
    await edit_slots(callback, selected)


@router.callback_query(F.data.startswith("back:"))
async def back_handler(callback: CallbackQuery) -> None:
    selected = parse_day(callback.data.removeprefix("back:"))
    if selected is None:
        await callback.answer("Некорректная дата.", show_alert=True)
        return
    await callback.answer()
    try:
        await edit_calendar(callback, selected.year, selected.month)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


async def prompt_booking_description(
    callback: CallbackQuery,
    selected: date,
    slot_time: Optional[str],
) -> None:
    await callback.answer()
    target = f"слот {slot_time}" if slot_time else "весь день"
    prompt = await callback.message.answer(
        f"Чтобы забронировать {target} на {selected.isoformat()}, укажите описание.\n"
        f"Описание обязательно, максимум {MAX_BOOKING_DESCRIPTION_LENGTH} символов.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="🔙 Назад к времени" if slot_time else "🔙 Назад к календарю",
                callback_data="booking:back",
            )],
            [InlineKeyboardButton(text="✖ Отменить запись", callback_data="booking:cancel")],
        ]),
    )
    PENDING_BOOKING_DESCRIPTION[callback.from_user.id] = (
        selected.isoformat(),
        slot_time,
        callback.message.chat.id,
        callback.message.message_id,
        prompt.message_id,
    )


@router.callback_query(F.data.in_({"booking:back", "booking:cancel"}))
async def booking_prompt_navigation(callback: CallbackQuery) -> None:
    """Возвращает пользователя на предыдущий экран и удаляет вопрос об описании."""
    pending = PENDING_BOOKING_DESCRIPTION.pop(callback.from_user.id, None)
    if pending is None:
        await callback.answer("Этот шаг уже завершён.", show_alert=True)
        return
    day_value, slot_time, chat_id, screen_id, prompt_id = pending
    selected = parse_day(day_value)
    await callback.answer()
    await delete_message_quietly(callback.bot, chat_id, prompt_id)
    if selected is None:
        return
    if callback.data == "booking:back" and slot_time is not None:
        text = day_text(selected)
        markup = slots_keyboard(selected)
    else:
        text = month_text(selected.year, selected.month)
        markup = month_keyboard(selected.year, selected.month)
    try:
        await callback.bot.edit_message_text(
            chat_id=chat_id, message_id=screen_id, text=text, reply_markup=markup
        )
    except TelegramBadRequest:
        # Если исходный календарь уже недоступен, показываем экран заново.
        sent = await callback.bot.send_message(chat_id, text, reply_markup=markup)
        CALENDAR_SCREEN_IDS[callback.from_user.id] = (sent.chat.id, sent.message_id)
@router.callback_query(F.data.startswith("bookday:"))
async def book_day_handler(callback: CallbackQuery) -> None:
    selected = parse_day(callback.data.removeprefix("bookday:"))
    if selected is None or selected < date.today():
        await callback.answer("Эту дату уже нельзя забронировать.", show_alert=True)
        return
    slots = await asyncio.to_thread(get_day_slots, selected)
    slots = [slot for slot in slots if slot["slot_time"] in working_hours_for(selected)]
    if not slots or any(
        slot["booked_by"] is not None or not is_booking_time_open(selected, slot["slot_time"])
        for slot in slots
    ):
        await callback.answer(
            "Весь день можно забронировать, только пока все слоты свободны.",
            show_alert=True,
        )
        try:
            await edit_slots(callback, selected)
        except TelegramBadRequest:
            pass
        return
    await prompt_booking_description(callback, selected, None)


@router.callback_query(F.data.startswith("book:"))
async def book_handler(callback: CallbackQuery) -> None:
    # Дата и время разделены двоеточиями; ограничиваем split на два поля.
    parts = callback.data.removeprefix("book:").split(":", 2)
    if len(parts) != 3:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    selected = parse_day(parts[0])
    slot_time = parts[1] + ":" + parts[2]
    try:
        parsed_time = datetime.strptime(slot_time, "%H:%M")
        if parsed_time.strftime("%H:%M") != slot_time:
            raise ValueError
    except ValueError:
        await callback.answer("Некорректное время.", show_alert=True)
        return
    if selected is None or not is_booking_time_open(selected, slot_time):
        await callback.answer("Эту дату уже нельзя забронировать.", show_alert=True)
        return
    slot = await asyncio.to_thread(get_slot, selected, slot_time)
    if slot is None or slot["booked_by"] is not None:
        await callback.answer("Этот слот уже занят. Выберите другое время.", show_alert=True)
        try:
            await edit_slots(callback, selected)
        except TelegramBadRequest:
            pass
        return
    await prompt_booking_description(callback, selected, slot_time)


async def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN == "put_your_bot_token_here":
        raise RuntimeError("Укажите настоящий BOT_TOKEN в файле .env")
    await asyncio.to_thread(init_db)
    cleared = await asyncio.to_thread(clear_legacy_demo_bookings)
    if cleared:
        logger.info("Снято старых тестовых броней: %d", cleared)
    bot = Bot(token=BOT_TOKEN)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    logger.info("Бот запускается; выполняю подключение к Telegram")
    web_runner: Optional[web.AppRunner] = None
    try:
        web_runner = await start_miniapp_server()
        delay = 2
        while True:
            try:
                await bot.get_me()
                await configure_bot_menu(bot)
                logger.info("Подключение к Telegram установлено")
                delay = 2
                await dispatcher.start_polling(bot, handle_signals=False)
                # start_polling обычно возвращает управление после корректного
                # stop; не запускаем busy loop при неожиданном возврате.
                logger.warning("Polling завершился; повторный запуск через %s сек.", delay)
                await asyncio.sleep(delay)
            except (TelegramNetworkError, OSError, socket.gaierror) as error:
                logger.warning("Telegram недоступен (%s); повтор через %s сек.", error, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
    finally:
        if web_runner is not None:
            await web_runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот остановлен")
