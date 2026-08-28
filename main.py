import asyncio
import csv
import html
import logging
import os
import re
import sqlite3
import tempfile
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

import holidays
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler


BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
BOT_TIMEZONE = os.getenv("BOT_TIMEZONE", "Europe/Moscow")
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DB_PATH = Path(os.getenv("DATABASE_PATH", str(DATA_DIR / "progress_bot.db")))

TZ = ZoneInfo(BOT_TIMEZONE)
router = Router()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("progress_bot")

# Only one owner uses this bot. Sessions are intentionally temporary so an old
# /edit mode cannot accidentally affect data hours later.
SESSIONS: dict[int, dict] = {}
SESSION_TTL = timedelta(minutes=10)


# ----------------------------- Database ------------------------------------

def db_connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Create/migrate tables without deleting data from v1."""
    with db_connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily (
                day TEXT PRIMARY KEY,
                weight REAL,
                photo_file_id TEXT,
                photo_unique_id TEXT,
                calories INTEGER,
                protein REAL,
                fat REAL,
                carbs REAL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS notifications (
                day TEXT NOT NULL,
                kind TEXT NOT NULL,
                sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (day, kind)
            );

            CREATE TABLE IF NOT EXISTS special_days (
                day TEXT PRIMARY KEY,
                label TEXT
            );
            """
        )


def get_setting(key: str) -> str | None:
    with db_connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_setting(key: str, value: str) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def owner_id() -> int | None:
    value = get_setting("owner_id")
    return int(value) if value else None


def owner_chat_id() -> int | None:
    value = get_setting("owner_chat_id")
    return int(value) if value else None


def is_owner(user_id: int) -> bool:
    oid = owner_id()
    return oid is not None and oid == user_id


def ensure_day(day: date) -> None:
    with db_connect() as conn:
        conn.execute("INSERT OR IGNORE INTO daily(day) VALUES(?)", (day.isoformat(),))


def update_day(day: date, **fields) -> None:
    ensure_day(day)
    allowed = {
        "weight",
        "photo_file_id",
        "photo_unique_id",
        "calories",
        "protein",
        "fat",
        "carbs",
    }
    clean = {k: v for k, v in fields.items() if k in allowed}
    if not clean:
        return
    assignments = ", ".join(f"{k} = ?" for k in clean)
    values = list(clean.values()) + [datetime.now(TZ).isoformat(), day.isoformat()]
    with db_connect() as conn:
        conn.execute(
            f"UPDATE daily SET {assignments}, updated_at = ? WHERE day = ?",
            values,
        )


def get_day(day: date) -> sqlite3.Row | None:
    with db_connect() as conn:
        return conn.execute("SELECT * FROM daily WHERE day = ?", (day.isoformat(),)).fetchone()


def clear_field(day: date, field: str) -> bool:
    row = get_day(day)
    if not row:
        return False

    if field == "weight":
        columns = ["weight"]
    elif field == "photo":
        columns = ["photo_file_id", "photo_unique_id"]
    elif field == "kbju":
        columns = ["calories", "protein", "fat", "carbs"]
    else:
        return False

    assignments = ", ".join(f"{column} = NULL" for column in columns)
    with db_connect() as conn:
        conn.execute(
            f"UPDATE daily SET {assignments}, updated_at = ? WHERE day = ?",
            (datetime.now(TZ).isoformat(), day.isoformat()),
        )
    return True


def notification_was_sent(day: date, kind: str) -> bool:
    with db_connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM notifications WHERE day = ? AND kind = ?",
            (day.isoformat(), kind),
        ).fetchone()
        return row is not None


def mark_notification(day: date, kind: str) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO notifications(day, kind) VALUES(?, ?)",
            (day.isoformat(), kind),
        )


def add_special_day(day: date, label: str | None) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO special_days(day, label) VALUES(?, ?) "
            "ON CONFLICT(day) DO UPDATE SET label=excluded.label",
            (day.isoformat(), label or None),
        )


def remove_special_day(day: date) -> bool:
    with db_connect() as conn:
        cur = conn.execute("DELETE FROM special_days WHERE day = ?", (day.isoformat(),))
        return cur.rowcount > 0


def get_special_day(day: date) -> str | None:
    with db_connect() as conn:
        row = conn.execute("SELECT label FROM special_days WHERE day = ?", (day.isoformat(),)).fetchone()
        if not row:
            return None
        return row["label"] or "Особый день"


def list_special_days() -> list[sqlite3.Row]:
    with db_connect() as conn:
        return conn.execute("SELECT day, label FROM special_days ORDER BY day").fetchall()


# ---------------------------- Dates / rules --------------------------------

def now_local() -> datetime:
    return datetime.now(TZ)


def effective_day(moment: datetime | None = None) -> date:
    """The tracking day changes at 05:00, not at midnight."""
    moment = moment or now_local()
    return moment.date() - timedelta(days=1) if moment.hour < 5 else moment.date()


def format_day(day: date) -> str:
    return day.strftime("%d.%m.%Y")


def parse_day(value: str) -> date | None:
    value = value.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


@lru_cache(maxsize=16)
def ru_holidays_for_year(year: int):
    # The holidays package includes the Russian public-holiday calendar and
    # observed/substitute dates when provided by the library for that year.
    return holidays.country_holidays("RU", years=[year])


def day_schedule_kind(day: date) -> tuple[str, str]:
    special = get_special_day(day)
    if special is not None:
        return "special", special

    holiday_calendar = ru_holidays_for_year(day.year)
    if day in holiday_calendar:
        return "holiday", str(holiday_calendar[day])

    if day.weekday() >= 5:
        return "weekend", "выходной"

    return "weekday", "будний день"


def is_progress_complete(day: date) -> bool:
    row = get_day(day)
    return bool(row and row["weight"] is not None and row["photo_file_id"])


def is_progress_completely_empty(day: date) -> bool:
    row = get_day(day)
    return not row or (row["weight"] is None and not row["photo_file_id"])


def kbju_complete(day: date) -> bool:
    row = get_day(day)
    return bool(row and all(row[k] is not None for k in ("calories", "protein", "fat", "carbs")))


# ------------------------------- Sessions ----------------------------------

def get_session(user_id: int) -> dict | None:
    session = SESSIONS.get(user_id)
    if not session:
        return None
    if now_local() > session["expires_at"]:
        SESSIONS.pop(user_id, None)
        return None
    return session


def set_session(user_id: int, mode: str | None = None, target_day: date | None = None) -> None:
    SESSIONS[user_id] = {
        "mode": mode,
        "target_day": target_day,
        "expires_at": now_local() + SESSION_TTL,
    }


def clear_session(user_id: int) -> None:
    SESSIONS.pop(user_id, None)


def session_target_day(user_id: int) -> date:
    session = get_session(user_id)
    if session and session.get("target_day"):
        return session["target_day"]
    return effective_day()


# ------------------------------- Keyboards ---------------------------------

def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📸 Добавить фото", callback_data="add_photo"),
                InlineKeyboardButton(text="⚖️ Добавить вес", callback_data="add_weight"),
            ],
            [
                InlineKeyboardButton(text="🍽 Добавить КБЖУ", callback_data="add_kbju"),
                InlineKeyboardButton(text="📊 Информация", callback_data="info"),
            ],
        ]
    )


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]]
    )


def info_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📈 Последние 7 дней", callback_data="week")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")],
        ]
    )


def edit_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📸 Фото", callback_data="edit_photo"),
                InlineKeyboardButton(text="⚖️ Вес", callback_data="edit_weight"),
            ],
            [InlineKeyboardButton(text="🍽 КБЖУ", callback_data="edit_kbju")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")],
        ]
    )


# ------------------------------ Formatting ---------------------------------

def format_number(value: float | int | None) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return f"{value:g}"


def status_text(day: date) -> str:
    row = get_day(day)
    if not row:
        return (
            f"📊 <b>{format_day(day)}</b>\n\n"
            "⚖️ Вес: —\n"
            "📸 Фото: —\n"
            "🍽 КБЖУ: —"
        )

    nutrition = "—"
    if all(row[k] is not None for k in ("calories", "protein", "fat", "carbs")):
        nutrition = (
            f"{row['calories']} / {format_number(row['protein'])} / "
            f"{format_number(row['fat'])} / {format_number(row['carbs'])}"
        )

    return (
        f"📊 <b>{format_day(day)}</b>\n\n"
        f"⚖️ Вес: {format_number(row['weight'])}{' кг' if row['weight'] is not None else ''}\n"
        f"📸 Фото: {'✅' if row['photo_file_id'] else '—'}\n"
        f"🍽 КБЖУ: {nutrition}"
    )


def week_text(end: date | None = None) -> str:
    end = end or effective_day()
    start = end - timedelta(days=6)
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT * FROM daily WHERE day BETWEEN ? AND ? ORDER BY day",
            (start.isoformat(), end.isoformat()),
        ).fetchall()

    weights = [r["weight"] for r in rows if r["weight"] is not None]
    photos = sum(1 for r in rows if r["photo_file_id"])
    kbju_rows = [r for r in rows if all(r[k] is not None for k in ("calories", "protein", "fat", "carbs"))]

    avg_weight = mean(weights) if weights else None
    delta = weights[-1] - weights[0] if len(weights) >= 2 else None
    avg_kcal = mean([r["calories"] for r in kbju_rows]) if kbju_rows else None

    return (
        f"📈 <b>{format_day(start)} — {format_day(end)}</b>\n\n"
        f"⚖️ Вес: {len(weights)}/7 дней\n"
        f"Средний: {format_number(round(avg_weight, 2) if avg_weight is not None else None)} кг\n"
        f"Изменение: {('—' if delta is None else f'{delta:+.1f} кг')}\n\n"
        f"📸 Фото: {photos}/7 дней\n"
        f"🍽 КБЖУ: {len(kbju_rows)}/7 дней\n"
        f"Средние ккал: {format_number(round(avg_kcal) if avg_kcal is not None else None)}"
    )


def commands_text() -> str:
    return (
        "🧾 <b>Команды</b>\n\n"
        "/today — данные текущего трекинг-дня\n"
        "/info 28.08.2026 — данные за конкретную дату\n"
        "/week — последние 7 дней\n\n"
        "/edit 28.08.2026 — изменить фото / вес / КБЖУ этой даты\n"
        "/delete 28.08.2026 weight — удалить вес\n"
        "/delete 28.08.2026 photo — удалить фото\n"
        "/delete 28.08.2026 kbju — удалить КБЖУ\n\n"
        "/special 10.09.2026 отпуск — добавить особый день\n"
        "/special — список особых дней\n"
        "/special del 10.09.2026 — удалить особый день\n\n"
        "/export 01.08.2026 31.08.2026 — вес + КБЖУ в CSV\n"
        "/export weight 01.08.2026 31.08.2026 — только вес\n"
        "/export kbju 01.08.2026 31.08.2026 — только КБЖУ\n"
        "/export all — вся история\n\n"
        "/cancel — выйти из режима добавления/редактирования\n"
        "/commands — показать этот список\n\n"
        "ℹ️ День переключается в <b>05:00</b>. Всё, что внесено с 00:00 до 04:59, относится к предыдущей дате."
    )


# ------------------------------ Reminders ----------------------------------

def progress_prompt(day: date) -> str:
    row = get_day(day)
    weight_ok = bool(row and row["weight"] is not None)
    photo_ok = bool(row and row["photo_file_id"])
    return (
        "☀️ <b>Вес + фото прогресса</b>\n\n"
        f"⚖️ Вес: {'✅' if weight_ok else 'нужно добавить'}\n"
        f"📸 Фото: {'✅' if photo_ok else 'нужно добавить'}\n\n"
        "Данные попадут в сегодняшнюю запись."
    )


async def send_once(bot: Bot, target_day: date, kind: str, text: str) -> bool:
    chat_id = owner_chat_id()
    if not chat_id or notification_was_sent(target_day, kind):
        return False
    try:
        await bot.send_message(chat_id, text, reply_markup=main_keyboard())
        mark_notification(target_day, kind)
        return True
    except Exception:
        log.exception("Failed to send notification %s for %s", kind, target_day)
        return False


async def weekday_progress_job(bot: Bot) -> None:
    day = now_local().date()
    kind, _ = day_schedule_kind(day)
    if kind != "weekday":
        return
    if is_progress_complete(day):
        return
    await send_once(bot, day, "weekday_progress_0730", progress_prompt(day))


async def late_day_progress_job(bot: Bot) -> None:
    day = now_local().date()
    kind, reason = day_schedule_kind(day)
    if kind == "weekday":
        return
    # User requested the 12:00 reminder on weekends/holidays/special days only
    # if neither weight nor photo has been submitted yet.
    if not is_progress_completely_empty(day):
        return
    reason_label = {
        "weekend": "выходной",
        "holiday": "государственный праздник РФ",
        "special": f"особый день: {html.escape(reason)}",
    }.get(kind, "нерабочий день")
    text = f"🕛 Сегодня {reason_label}.\n\n" + progress_prompt(day)
    await send_once(bot, day, "late_progress_1200", text)


async def nutrition_job(bot: Bot) -> None:
    target = now_local().date() - timedelta(days=1)
    if kbju_complete(target):
        return
    await send_once(
        bot,
        target,
        "nutrition_missing_0100_v2",
        f"⚠️ КБЖУ за <b>{format_day(target)}</b> ещё не внесены.\n"
        "Формат: <b>2000 150 70 180</b>\n\n"
        "До 05:00 запись всё ещё попадёт в этот день.",
    )


async def catch_up(bot: Bot) -> None:
    """Recover recent missed reminders after a container restart, without stale spam."""
    if not owner_chat_id():
        return
    now = now_local()
    current = now.time()
    kind, _ = day_schedule_kind(now.date())

    if kind == "weekday" and time(7, 30) <= current < time(10, 30):
        await weekday_progress_job(bot)
    elif kind != "weekday" and time(12, 0) <= current < time(15, 0):
        await late_day_progress_job(bot)

    if time(1, 0) <= current < time(5, 0):
        await nutrition_job(bot)


# ------------------------------ Permissions --------------------------------

async def reject_if_not_owner(message: Message) -> bool:
    if message.from_user and is_owner(message.from_user.id):
        return False
    await message.answer("Этот бот приватный.")
    return True


async def reject_callback_if_not_owner(callback: CallbackQuery) -> bool:
    if callback.from_user and is_owner(callback.from_user.id):
        return False
    await callback.answer("Нет доступа", show_alert=True)
    return True


# ------------------------------- Commands ----------------------------------

@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    if not message.from_user:
        return

    oid = owner_id()
    if oid is None:
        set_setting("owner_id", str(message.from_user.id))
        set_setting("owner_chat_id", str(message.chat.id))
        await message.answer(
            "✅ Готово. Этот Telegram-аккаунт теперь владелец бота.\n\n"
            "Трекинг-день меняется в <b>05:00</b>.\n"
            "Будни: напоминание о весе + фото в <b>07:30</b>.\n"
            "Выходные / праздники РФ / особые дни: в <b>12:00</b>, если вес и фото ещё не начинал вносить.\n"
            "КБЖУ: проверка в <b>01:00</b>.\n\n"
            "Команды: /commands",
            reply_markup=main_keyboard(),
        )
        return

    if oid != message.from_user.id:
        await message.answer("Этот бот уже привязан к владельцу.")
        return

    set_setting("owner_chat_id", str(message.chat.id))
    clear_session(message.from_user.id)
    await message.answer(
        "Бот работает ✅\n\n" + status_text(effective_day()),
        reply_markup=main_keyboard(),
    )


@router.message(Command("commands", "help"))
async def cmd_commands(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if message.from_user:
        clear_session(message.from_user.id)
    await message.answer(commands_text(), reply_markup=main_keyboard())


@router.message(Command("today"))
async def cmd_today(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if message.from_user:
        clear_session(message.from_user.id)
    await message.answer(status_text(effective_day()), reply_markup=info_keyboard())


@router.message(Command("info"))
async def cmd_info(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if message.from_user:
        clear_session(message.from_user.id)
    parts = (message.text or "").split(maxsplit=1)
    target = effective_day()
    if len(parts) == 2:
        parsed = parse_day(parts[1])
        if not parsed:
            await message.answer("Дата нужна в формате <b>28.08.2026</b>.")
            return
        target = parsed
    await message.answer(status_text(target), reply_markup=info_keyboard())


@router.message(Command("week"))
async def cmd_week(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if message.from_user:
        clear_session(message.from_user.id)
    await message.answer(week_text(), reply_markup=info_keyboard())


@router.message(Command("cancel"))
async def cmd_cancel(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if message.from_user:
        clear_session(message.from_user.id)
    await message.answer("Ок, отменил.", reply_markup=main_keyboard())


@router.message(Command("edit"))
async def cmd_edit(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if not message.from_user:
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Формат: <b>/edit 28.08.2026</b>")
        return
    target = parse_day(parts[1])
    if not target:
        await message.answer("Не понял дату. Пример: <b>/edit 28.08.2026</b>")
        return

    set_session(message.from_user.id, mode=None, target_day=target)
    await message.answer(
        f"✏️ Редактируем <b>{format_day(target)}</b>.\n\n"
        "Выбери, что изменить. Можно также сразу прислать фото, вес или КБЖУ.\n"
        "Режим автоматически закроется через 10 минут.",
        reply_markup=edit_keyboard(),
    )


DELETE_ALIASES = {
    "weight": "weight",
    "вес": "weight",
    "photo": "photo",
    "фото": "photo",
    "kbju": "kbju",
    "кбжу": "kbju",
}


@router.message(Command("delete"))
async def cmd_delete(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if message.from_user:
        clear_session(message.from_user.id)
    tokens = (message.text or "").split()
    if len(tokens) != 3:
        await message.answer(
            "Формат:\n"
            "<b>/delete 28.08.2026 weight</b>\n"
            "<b>/delete 28.08.2026 photo</b>\n"
            "<b>/delete 28.08.2026 kbju</b>"
        )
        return

    target = parse_day(tokens[1])
    field = DELETE_ALIASES.get(tokens[2].lower())
    if not target or not field:
        await message.answer("Проверь дату и тип: weight / photo / kbju.")
        return

    if not clear_field(target, field):
        await message.answer(f"За {format_day(target)} записи нет.")
        return

    await message.answer(
        f"🗑 Удалил {tokens[2]} за {format_day(target)}.\n\n" + status_text(target),
        reply_markup=main_keyboard(),
    )


@router.message(Command("special"))
async def cmd_special(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if message.from_user:
        clear_session(message.from_user.id)

    text = (message.text or "").strip()
    parts = text.split(maxsplit=2)

    if len(parts) == 1:
        rows = list_special_days()
        if not rows:
            await message.answer(
                "Особых дней пока нет.\n\nДобавить: <b>/special 10.09.2026 отпуск</b>"
            )
            return
        lines = ["📅 <b>Особые дни</b>"]
        for row in rows:
            d = date.fromisoformat(row["day"])
            label = html.escape(row["label"] or "Особый день")
            lines.append(f"• {format_day(d)} — {label}")
        lines.append("\nУдалить: <b>/special del 10.09.2026</b>")
        await message.answer("\n".join(lines))
        return

    if parts[1].lower() in {"del", "delete", "удалить"}:
        if len(parts) != 3:
            await message.answer("Формат: <b>/special del 10.09.2026</b>")
            return
        target = parse_day(parts[2])
        if not target:
            await message.answer("Не понял дату.")
            return
        removed = remove_special_day(target)
        await message.answer(
            f"{'✅ Удалил' if removed else 'Такого особого дня не было'}: {format_day(target)}"
        )
        return

    target = parse_day(parts[1])
    if not target:
        await message.answer("Формат: <b>/special 10.09.2026 отпуск</b>")
        return
    label = parts[2].strip() if len(parts) == 3 else "Особый день"
    add_special_day(target, label)
    await message.answer(
        f"✅ {format_day(target)} — особый день: <b>{html.escape(label)}</b>.\n"
        "Напоминание о весе + фото будет в 12:00, если к этому моменту нет ни веса, ни фото."
    )


# ------------------------------- Export ------------------------------------

EXPORT_ALIASES = {
    "weight": "weight",
    "вес": "weight",
    "kbju": "kbju",
    "кбжу": "kbju",
    "both": "both",
    "all": "all",
}


def relevant_export_bounds() -> tuple[date, date] | None:
    with db_connect() as conn:
        row = conn.execute(
            """
            SELECT MIN(day) AS min_day, MAX(day) AS max_day
            FROM daily
            WHERE weight IS NOT NULL
               OR calories IS NOT NULL
               OR protein IS NOT NULL
               OR fat IS NOT NULL
               OR carbs IS NOT NULL
            """
        ).fetchone()
    if not row or not row["min_day"]:
        return None
    return date.fromisoformat(row["min_day"]), max(date.fromisoformat(row["max_day"]), effective_day())


def parse_export_args(text: str) -> tuple[str, date, date] | str:
    tokens = text.split()[1:]
    if not tokens:
        return "usage"

    mode = "both"
    first = tokens[0].lower()

    if first == "all":
        bounds = relevant_export_bounds()
        if not bounds:
            return "empty"
        return "both", bounds[0], bounds[1]

    if first in {"weight", "вес", "kbju", "кбжу"}:
        mode = EXPORT_ALIASES[first]
        tokens = tokens[1:]
        if len(tokens) == 1 and tokens[0].lower() == "all":
            bounds = relevant_export_bounds()
            if not bounds:
                return "empty"
            return mode, bounds[0], bounds[1]

    if len(tokens) != 2:
        return "usage"

    start = parse_day(tokens[0])
    end = parse_day(tokens[1])
    if not start or not end:
        return "usage"
    if end < start:
        start, end = end, start
    if (end - start).days > 3650:
        return "too_long"
    return mode, start, end


def csv_decimal(value: float | int | None) -> str:
    if value is None:
        return ""
    return format_number(value).replace(".", ",")


def export_rows(start: date, end: date) -> dict[str, sqlite3.Row]:
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT * FROM daily WHERE day BETWEEN ? AND ? ORDER BY day",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
    return {row["day"]: row for row in rows}


def build_export_csv(mode: str, start: date, end: date) -> tuple[Path, list[sqlite3.Row], int]:
    rows_by_day = export_rows(start, end)
    relevant_rows = []
    total_days = (end - start).days + 1

    fd, filename = tempfile.mkstemp(prefix="progress_export_", suffix=".csv")
    os.close(fd)
    path = Path(filename)

    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")
        if mode == "weight":
            writer.writerow(["Дата", "Вес, кг"])
        elif mode == "kbju":
            writer.writerow(["Дата", "Ккал", "Белки, г", "Жиры, г", "Углеводы, г"])
        else:
            writer.writerow(["Дата", "Вес, кг", "Ккал", "Белки, г", "Жиры, г", "Углеводы, г"])

        current = start
        while current <= end:
            row = rows_by_day.get(current.isoformat())
            if row:
                relevant_rows.append(row)

            weight = row["weight"] if row else None
            calories = row["calories"] if row else None
            protein = row["protein"] if row else None
            fat = row["fat"] if row else None
            carbs = row["carbs"] if row else None

            if mode == "weight":
                writer.writerow([format_day(current), csv_decimal(weight)])
            elif mode == "kbju":
                writer.writerow(
                    [format_day(current), calories if calories is not None else "", csv_decimal(protein), csv_decimal(fat), csv_decimal(carbs)]
                )
            else:
                writer.writerow(
                    [
                        format_day(current),
                        csv_decimal(weight),
                        calories if calories is not None else "",
                        csv_decimal(protein),
                        csv_decimal(fat),
                        csv_decimal(carbs),
                    ]
                )
            current += timedelta(days=1)

    return path, relevant_rows, total_days


def export_summary(mode: str, start: date, end: date, rows: list[sqlite3.Row], total_days: int) -> str:
    lines = [f"📦 <b>{format_day(start)} — {format_day(end)}</b>"]

    if mode in {"weight", "both"}:
        weighted = [(date.fromisoformat(r["day"]), r["weight"]) for r in rows if r["weight"] is not None]
        weights = [value for _, value in weighted]
        avg = mean(weights) if weights else None
        delta = weighted[-1][1] - weighted[0][1] if len(weighted) >= 2 else None
        lines.extend(
            [
                "",
                f"⚖️ Вес: {len(weights)}/{total_days} дней",
                f"Средний: {format_number(round(avg, 2) if avg is not None else None)} кг",
                f"Изменение: {('—' if delta is None else f'{delta:+.1f} кг')}",
            ]
        )

    if mode in {"kbju", "both"}:
        nutrition = [r for r in rows if all(r[k] is not None for k in ("calories", "protein", "fat", "carbs"))]
        if nutrition:
            avgs = (
                round(mean([r["calories"] for r in nutrition])),
                round(mean([r["protein"] for r in nutrition]), 1),
                round(mean([r["fat"] for r in nutrition]), 1),
                round(mean([r["carbs"] for r in nutrition]), 1),
            )
            avg_text = " / ".join(format_number(v) for v in avgs)
        else:
            avg_text = "—"
        lines.extend(
            [
                "",
                f"🍽 КБЖУ: {len(nutrition)}/{total_days} дней",
                f"Среднее: {avg_text}",
            ]
        )

    return "\n".join(lines)


@router.message(Command("export"))
async def cmd_export(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if message.from_user:
        clear_session(message.from_user.id)

    parsed = parse_export_args(message.text or "")
    if parsed == "usage":
        await message.answer(
            "Варианты:\n"
            "<b>/export 01.08.2026 31.08.2026</b>\n"
            "<b>/export weight 01.08.2026 31.08.2026</b>\n"
            "<b>/export kbju 01.08.2026 31.08.2026</b>\n"
            "<b>/export all</b>"
        )
        return
    if parsed == "empty":
        await message.answer("Пока нет веса или КБЖУ для выгрузки.")
        return
    if parsed == "too_long":
        await message.answer("За один раз можно выгрузить максимум 10 лет.")
        return

    mode, start, end = parsed
    path, rows, total_days = build_export_csv(mode, start, end)
    filename = f"progress_{mode}_{start.isoformat()}_{end.isoformat()}.csv"
    try:
        await message.answer_document(
            FSInputFile(path, filename=filename),
            caption=export_summary(mode, start, end, rows, total_days),
        )
    finally:
        path.unlink(missing_ok=True)


# -------------------------- Data input parsing ------------------------------

WEIGHT_RE = re.compile(
    r"^\s*(?:вес\s*[:=]?\s*)?(\d{2,3}(?:[.,]\d{1,2})?)\s*(?:кг)?\s*$",
    re.I,
)
KBJU_RE = re.compile(
    r"^\s*(?:кбжу\s*[:=]?\s*)?(\d{2,4})[\s,/;]+(\d{1,3}(?:[.,]\d+)?)"
    r"[\s,/;]+(\d{1,3}(?:[.,]\d+)?)[\s,/;]+(\d{1,3}(?:[.,]\d+)?)\s*$",
    re.I,
)


def prompt_for_mode(mode: str, target: date | None = None) -> str:
    suffix = f"\nДата: <b>{format_day(target)}</b>" if target else ""
    if mode == "photo":
        return "📸 Пришли фотографию." + suffix
    if mode == "weight":
        return "⚖️ Пришли вес, например: <b>82.4</b>" + suffix
    return (
        "🍽 Пришли одной строкой: <b>2000 150 70 180</b>\n"
        "Порядок: калории / белки / жиры / углеводы." + suffix
    )


def finish_input_session(user_id: int) -> None:
    clear_session(user_id)


@router.message(F.photo)
async def handle_photo(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if not message.from_user:
        return

    session = get_session(message.from_user.id)
    if session and session.get("mode") not in {None, "photo"}:
        await message.answer(prompt_for_mode(session["mode"], session.get("target_day")), reply_markup=back_keyboard())
        return

    target = session_target_day(message.from_user.id)
    photo = message.photo[-1]
    previous = get_day(target)
    update_day(target, photo_file_id=photo.file_id, photo_unique_id=photo.file_unique_id)
    finish_input_session(message.from_user.id)
    verb = "обновил" if previous and previous["photo_file_id"] else "сохранил"
    await message.answer(
        f"📸 Фото за <b>{format_day(target)}</b> {verb} ✅",
        reply_markup=main_keyboard(),
    )


@router.message(F.text)
async def handle_text(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    if not message.from_user:
        return

    text = (message.text or "").strip()
    session = get_session(message.from_user.id)
    mode = session.get("mode") if session else None
    target = session_target_day(message.from_user.id)

    weight_match = WEIGHT_RE.match(text)
    kbju_match = KBJU_RE.match(text)

    if mode == "photo":
        await message.answer("Сейчас жду фотографию. Либо нажми «Назад».", reply_markup=back_keyboard())
        return

    if weight_match and mode != "kbju":
        weight = float(weight_match.group(1).replace(",", "."))
        if not 30 <= weight <= 300:
            await message.answer("Вес выглядит странно. Допустимый диапазон: 30–300 кг.", reply_markup=back_keyboard() if session else main_keyboard())
            return
        update_day(target, weight=weight)
        finish_input_session(message.from_user.id)
        await message.answer(
            f"⚖️ {format_number(weight)} кг — записал за <b>{format_day(target)}</b> ✅",
            reply_markup=main_keyboard(),
        )
        return

    if kbju_match and mode != "weight":
        calories = int(kbju_match.group(1))
        protein = float(kbju_match.group(2).replace(",", "."))
        fat = float(kbju_match.group(3).replace(",", "."))
        carbs = float(kbju_match.group(4).replace(",", "."))
        if not (300 <= calories <= 10000 and 0 <= protein <= 500 and 0 <= fat <= 500 and 0 <= carbs <= 1000):
            await message.answer("КБЖУ выглядят странно — проверь числа.", reply_markup=back_keyboard() if session else main_keyboard())
            return
        update_day(target, calories=calories, protein=protein, fat=fat, carbs=carbs)
        finish_input_session(message.from_user.id)
        await message.answer(
            f"🍽 КБЖУ за <b>{format_day(target)}</b> записал ✅\n"
            f"{calories} / {format_number(protein)} / {format_number(fat)} / {format_number(carbs)}",
            reply_markup=main_keyboard(),
        )
        return

    if mode:
        await message.answer(prompt_for_mode(mode, session.get("target_day")), reply_markup=back_keyboard())
        return

    if session and session.get("target_day"):
        await message.answer(
            f"Сейчас редактируем <b>{format_day(session['target_day'])}</b>. Выбери поле или нажми «Назад».",
            reply_markup=edit_keyboard(),
        )
        return

    await message.answer(
        "Не понял сообщение.\n\n"
        "Вес: <b>82.4</b>\n"
        "КБЖУ: <b>2000 150 70 180</b>\n"
        "Фото — просто отправь фотографией.\n\n"
        "Все команды: /commands",
        reply_markup=main_keyboard(),
    )


# ------------------------------- Callbacks ---------------------------------

@router.callback_query(F.data == "add_photo")
async def add_photo_callback(callback: CallbackQuery) -> None:
    if await reject_callback_if_not_owner(callback):
        return
    set_session(callback.from_user.id, mode="photo")
    await callback.message.answer(prompt_for_mode("photo"), reply_markup=back_keyboard())
    await callback.answer()


@router.callback_query(F.data == "add_weight")
async def add_weight_callback(callback: CallbackQuery) -> None:
    if await reject_callback_if_not_owner(callback):
        return
    set_session(callback.from_user.id, mode="weight")
    await callback.message.answer(prompt_for_mode("weight"), reply_markup=back_keyboard())
    await callback.answer()


@router.callback_query(F.data == "add_kbju")
async def add_kbju_callback(callback: CallbackQuery) -> None:
    if await reject_callback_if_not_owner(callback):
        return
    set_session(callback.from_user.id, mode="kbju")
    await callback.message.answer(prompt_for_mode("kbju"), reply_markup=back_keyboard())
    await callback.answer()


@router.callback_query(F.data == "info")
async def info_callback(callback: CallbackQuery) -> None:
    if await reject_callback_if_not_owner(callback):
        return
    clear_session(callback.from_user.id)
    await callback.message.answer(status_text(effective_day()), reply_markup=info_keyboard())
    await callback.answer()


@router.callback_query(F.data == "week")
async def week_callback(callback: CallbackQuery) -> None:
    if await reject_callback_if_not_owner(callback):
        return
    clear_session(callback.from_user.id)
    await callback.message.answer(week_text(), reply_markup=info_keyboard())
    await callback.answer()


@router.callback_query(F.data == "back")
async def back_callback(callback: CallbackQuery) -> None:
    if await reject_callback_if_not_owner(callback):
        return
    clear_session(callback.from_user.id)
    await callback.message.answer("Главное меню.", reply_markup=main_keyboard())
    await callback.answer()


async def edit_mode_callback(callback: CallbackQuery, mode: str) -> None:
    if await reject_callback_if_not_owner(callback):
        return
    session = get_session(callback.from_user.id)
    target = session.get("target_day") if session else None
    if not target:
        await callback.answer("Сначала используй /edit ДД.ММ.ГГГГ", show_alert=True)
        return
    set_session(callback.from_user.id, mode=mode, target_day=target)
    await callback.message.answer(prompt_for_mode(mode, target), reply_markup=back_keyboard())
    await callback.answer()


@router.callback_query(F.data == "edit_photo")
async def edit_photo_callback(callback: CallbackQuery) -> None:
    await edit_mode_callback(callback, "photo")


@router.callback_query(F.data == "edit_weight")
async def edit_weight_callback(callback: CallbackQuery) -> None:
    await edit_mode_callback(callback, "weight")


@router.callback_query(F.data == "edit_kbju")
async def edit_kbju_callback(callback: CallbackQuery) -> None:
    await edit_mode_callback(callback, "kbju")


# ------------------------------- Startup -----------------------------------

async def setup_bot_commands(bot: Bot) -> None:
    commands = [
        BotCommand(command="today", description="Данные текущего дня"),
        BotCommand(command="info", description="Данные за выбранную дату"),
        BotCommand(command="week", description="Статистика за 7 дней"),
        BotCommand(command="edit", description="Изменить запись по дате"),
        BotCommand(command="delete", description="Удалить данные по дате"),
        BotCommand(command="special", description="Особые дни"),
        BotCommand(command="export", description="Выгрузить вес и КБЖУ в CSV"),
        BotCommand(command="cancel", description="Отменить ввод/редактирование"),
        BotCommand(command="commands", description="Все команды и примеры"),
    ]
    try:
        await bot.set_my_commands(commands)
    except Exception:
        log.exception("Failed to set Telegram command menu")


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")

    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)

    scheduler = AsyncIOScheduler(timezone=TZ)
    scheduler.add_job(
        weekday_progress_job,
        "cron",
        hour=7,
        minute=30,
        args=[bot],
        id="weekday_progress_0730",
        replace_existing=True,
    )
    scheduler.add_job(
        late_day_progress_job,
        "cron",
        hour=12,
        minute=0,
        args=[bot],
        id="late_progress_1200",
        replace_existing=True,
    )
    scheduler.add_job(
        nutrition_job,
        "cron",
        hour=1,
        minute=0,
        args=[bot],
        id="nutrition_0100",
        replace_existing=True,
    )
    scheduler.start()

    await setup_bot_commands(bot)
    log.info("Bot v2 starting. timezone=%s db=%s", BOT_TIMEZONE, DB_PATH)
    await catch_up(bot)

    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
