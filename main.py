import asyncio
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import shutil
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from PIL import Image, ImageOps
import imageio_ffmpeg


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


def db_connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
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


def today_local() -> date:
    return datetime.now(TZ).date()


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚖️ Вес", callback_data="weight_help"),
                InlineKeyboardButton(text="🍽 КБЖУ", callback_data="kbju_help"),
            ],
            [
                InlineKeyboardButton(text="📊 Сегодня", callback_data="today"),
                InlineKeyboardButton(text="🎬 Таймлапс", callback_data="timelapse"),
            ],
        ]
    )


def morning_text() -> str:
    return (
        "☀️ Доброе утро.\n\n"
        "1) Пришли вес: <b>82.4</b>\n"
        "2) Пришли сегодняшнее фото прогресса 📸\n\n"
        "Фото — тот же ракурс, расстояние и свет."
    )


def format_number(value: float | int | None) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return f"{value:g}"


def status_text(day: date) -> str:
    row = get_day(day)
    if not row:
        return f"📊 <b>{day.strftime('%d.%m.%Y')}</b>\n\n⚖️ Вес: —\n📸 Фото: —\n🍽 КБЖУ: —"
    nutrition = "—"
    if all(row[k] is not None for k in ("calories", "protein", "fat", "carbs")):
        nutrition = (
            f"{row['calories']} / {format_number(row['protein'])} / "
            f"{format_number(row['fat'])} / {format_number(row['carbs'])}"
        )
    return (
        f"📊 <b>{day.strftime('%d.%m.%Y')}</b>\n\n"
        f"⚖️ Вес: {format_number(row['weight'])} кг\n"
        f"📸 Фото: {'✅' if row['photo_file_id'] else '—'}\n"
        f"🍽 КБЖУ: {nutrition}"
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


async def morning_job(bot: Bot) -> None:
    day = today_local()
    await send_once(bot, day, "morning", morning_text())


async def noon_job(bot: Bot) -> None:
    day = today_local()
    row = get_day(day)
    missing = []
    if not row or row["weight"] is None:
        missing.append("вес")
    if not row or not row["photo_file_id"]:
        missing.append("фото")
    if not missing:
        return
    await send_once(
        bot,
        day,
        "noon_missing",
        "👀 На сегодня ещё нет: <b>" + " и ".join(missing) + "</b>.",
    )


async def nutrition_job(bot: Bot) -> None:
    target = today_local() - timedelta(days=1)
    row = get_day(target)
    complete = row and all(row[k] is not None for k in ("calories", "protein", "fat", "carbs"))
    if complete:
        return
    await send_once(
        bot,
        target,
        "nutrition_missing",
        "⚠️ Ты не внёс КБЖУ за вчера.\nФормат: <b>2000 150 70 180</b>",
    )


async def catch_up(bot: Bot) -> None:
    """Recover useful reminders after a container restart without spamming."""
    if not owner_chat_id():
        return
    now = datetime.now(TZ)
    current = now.time()
    if time(7, 30) <= current < time(12, 0):
        await morning_job(bot)
    elif time(12, 0) <= current < time(23, 59, 59):
        # Morning prompt is still useful after a restart; notification log prevents duplicates.
        await morning_job(bot)
        await noon_job(bot)
    if time(1, 0) <= current < time(7, 30):
        await nutrition_job(bot)


async def reject_if_not_owner(message: Message) -> bool:
    if message.from_user and is_owner(message.from_user.id):
        return False
    await message.answer("Этот бот приватный.")
    return True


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
            "Каждый день:\n"
            "• 07:30 — вес + фото\n"
            "• 12:00 — одно напоминание, если чего-то нет\n"
            "• 01:00 — напоминание, если не внесены КБЖУ за предыдущий день\n\n"
            "КБЖУ: <b>2000 150 70 180</b>",
            reply_markup=main_keyboard(),
        )
        return
    if oid != message.from_user.id:
        await message.answer("Этот бот уже привязан к владельцу.")
        return
    set_setting("owner_chat_id", str(message.chat.id))
    await message.answer("Бот работает ✅\n\n" + status_text(today_local()), reply_markup=main_keyboard())


@router.message(Command("today"))
async def cmd_today(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    await message.answer(status_text(today_local()), reply_markup=main_keyboard())


@router.message(Command("week"))
async def cmd_week(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    end = today_local()
    start = end - timedelta(days=6)
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT * FROM daily WHERE day BETWEEN ? AND ? ORDER BY day",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
    weights = [r["weight"] for r in rows if r["weight"] is not None]
    photos = sum(1 for r in rows if r["photo_file_id"])
    kbju = sum(1 for r in rows if all(r[k] is not None for k in ("calories", "protein", "fat", "carbs")))
    avg_weight = sum(weights) / len(weights) if weights else None
    delta = (weights[-1] - weights[0]) if len(weights) >= 2 else None
    text = (
        "📈 <b>Последние 7 дней</b>\n\n"
        f"⚖️ Средний вес: {format_number(avg_weight)} кг\n"
        f"↕️ Изменение: {('—' if delta is None else f'{delta:+.1f} кг')}\n"
        f"📸 Фото: {photos}/7\n"
        f"🍽 КБЖУ: {kbju}/7"
    )
    await message.answer(text, reply_markup=main_keyboard())


WEIGHT_RE = re.compile(
    r"^\s*(?:вес\s*[:=]?\s*)?(\d{2,3}(?:[.,]\d{1,2})?)\s*(?:кг)?\s*$",
    re.I,
)
KBJU_RE = re.compile(
    r"^\s*(?:кбжу\s*[:=]?\s*)?(\d{2,4})[\s,/;]+(\d{1,3}(?:[.,]\d+)?)"
    r"[\s,/;]+(\d{1,3}(?:[.,]\d+)?)[\s,/;]+(\d{1,3}(?:[.,]\d+)?)\s*$",
    re.I,
)


@router.message(F.photo)
async def handle_photo(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    photo = message.photo[-1]
    day = today_local()
    previous = get_day(day)
    update_day(day, photo_file_id=photo.file_id, photo_unique_id=photo.file_unique_id)
    verb = "обновил" if previous and previous["photo_file_id"] else "сохранил"
    await message.answer(f"📸 Фото за {day.strftime('%d.%m')} {verb} ✅")


@router.message(F.text)
async def handle_text(message: Message) -> None:
    if await reject_if_not_owner(message):
        return
    text = (message.text or "").strip()

    weight_match = WEIGHT_RE.match(text)
    if weight_match:
        weight = float(weight_match.group(1).replace(",", "."))
        if not 30 <= weight <= 300:
            await message.answer("Вес выглядит странно. Допустимый диапазон: 30–300 кг.")
            return
        day = today_local()
        update_day(day, weight=weight)
        await message.answer(f"⚖️ {format_number(weight)} кг — записал за {day.strftime('%d.%m')} ✅")
        return

    kbju_match = KBJU_RE.match(text)
    if kbju_match:
        calories = int(kbju_match.group(1))
        protein = float(kbju_match.group(2).replace(",", "."))
        fat = float(kbju_match.group(3).replace(",", "."))
        carbs = float(kbju_match.group(4).replace(",", "."))
        if not (300 <= calories <= 10000 and 0 <= protein <= 500 and 0 <= fat <= 500 and 0 <= carbs <= 1000):
            await message.answer("КБЖУ выглядят странно — проверь числа.")
            return

        now = datetime.now(TZ)
        # Between midnight and 06:59, nutrition is assumed to belong to the previous day.
        target_day = now.date() - timedelta(days=1) if now.hour < 7 else now.date()
        update_day(
            target_day,
            calories=calories,
            protein=protein,
            fat=fat,
            carbs=carbs,
        )
        await message.answer(
            f"🍽 КБЖУ за {target_day.strftime('%d.%m')} записал ✅\n"
            f"{calories} / {format_number(protein)} / {format_number(fat)} / {format_number(carbs)}"
        )
        return

    await message.answer(
        "Не понял сообщение.\n\n"
        "Вес: <b>82.4</b>\n"
        "КБЖУ: <b>2000 150 70 180</b>\n"
        "Фото — просто отправь фотографией.",
        reply_markup=main_keyboard(),
    )


@router.callback_query(F.data == "weight_help")
async def weight_help(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_owner(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.message.answer("Просто отправь число, например: <b>82.4</b>")
    await callback.answer()


@router.callback_query(F.data == "kbju_help")
async def kbju_help(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_owner(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.message.answer(
        "Отправь одной строкой:\n<b>2000 150 70 180</b>\n\nПорядок: калории / белки / жиры / углеводы."
    )
    await callback.answer()


@router.callback_query(F.data == "today")
async def today_callback(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_owner(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.message.answer(status_text(today_local()), reply_markup=main_keyboard())
    await callback.answer()


def normalized_frame(source: Path, target: Path, size: tuple[int, int]) -> None:
    with Image.open(source) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        # Consistent canvas is more important than preserving edges for a face/body timelapse.
        im = ImageOps.fit(im, size, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        im.save(target, "JPEG", quality=90, optimize=True)


async def build_timelapse(bot: Bot) -> Path | None:
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT day, photo_file_id FROM daily WHERE photo_file_id IS NOT NULL ORDER BY day"
        ).fetchall()
    if len(rows) < 2:
        return None

    workdir = Path(tempfile.mkdtemp(prefix="progress_timelapse_"))
    output = workdir / "progress_timelapse.mp4"

    try:
        target_size: tuple[int, int] | None = None
        for i, row in enumerate(rows):
            file = await bot.get_file(row["photo_file_id"])
            raw = workdir / "raw.jpg"
            await bot.download_file(file.file_path, destination=raw)

            if target_size is None:
                with Image.open(raw) as first:
                    first = ImageOps.exif_transpose(first)
                    width, height = first.size
                max_long = 720
                scale = min(1.0, max_long / max(width, height))
                width = max(2, int(width * scale))
                height = max(2, int(height * scale))
                width -= width % 2
                height -= height % 2
                target_size = (width, height)

            normalized_frame(raw, workdir / f"frame_{i:05d}.jpg", target_size)
            raw.unlink(missing_ok=True)

        fps = max(2.0, min(15.0, len(rows) / 15.0))
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [
            ffmpeg,
            "-y",
            "-framerate",
            f"{fps:.2f}",
            "-i",
            str(workdir / "frame_%05d.jpg"),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-threads",
            "1",
            "-crf",
            "27",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(output),
        ]
        result = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode != 0:
            log.error("ffmpeg failed: %s", result.stderr[-4000:])
            raise RuntimeError("ffmpeg failed")
        return output
    except Exception:
        log.exception("Timelapse generation failed")
        shutil.rmtree(workdir, ignore_errors=True)
        raise


async def send_timelapse(bot: Bot, chat_id: int) -> None:
    with db_connect() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM daily WHERE photo_file_id IS NOT NULL").fetchone()["c"]
    if count < 2:
        await bot.send_message(chat_id, "Для таймлапса нужно хотя бы 2 фотографии.")
        return

    msg = await bot.send_message(chat_id, f"🎬 Собираю таймлапс из {count} фото…")
    output: Path | None = None
    try:
        output = await build_timelapse(bot)
        if not output:
            await msg.edit_text("Для таймлапса нужно хотя бы 2 фотографии.")
            return
        await bot.send_video(
            chat_id,
            FSInputFile(output, filename="progress_timelapse.mp4"),
            caption=f"🎬 Прогресс: {count} фото",
            supports_streaming=True,
        )
        await msg.delete()
    except Exception:
        await msg.edit_text("Не получилось собрать видео. Ошибка записана в лог Bothost.")
    finally:
        if output:
            shutil.rmtree(output.parent, ignore_errors=True)


@router.message(Command("timelapse"))
async def cmd_timelapse(message: Message, bot: Bot) -> None:
    if await reject_if_not_owner(message):
        return
    await send_timelapse(bot, message.chat.id)


@router.callback_query(F.data == "timelapse")
async def timelapse_callback(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not is_owner(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    await send_timelapse(bot, callback.message.chat.id)


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")

    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)

    scheduler = AsyncIOScheduler(timezone=TZ)
    scheduler.add_job(morning_job, "cron", hour=7, minute=30, args=[bot], id="morning", replace_existing=True)
    scheduler.add_job(noon_job, "cron", hour=12, minute=0, args=[bot], id="noon", replace_existing=True)
    scheduler.add_job(nutrition_job, "cron", hour=1, minute=0, args=[bot], id="nutrition", replace_existing=True)
    scheduler.start()

    log.info("Bot starting. timezone=%s db=%s", BOT_TIMEZONE, DB_PATH)
    await catch_up(bot)
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
