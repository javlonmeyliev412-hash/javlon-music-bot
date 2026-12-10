
import asyncio
import logging
import os
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, FSInputFile, BotCommand,
    CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
)
from fastapi import FastAPI, Header, HTTPException, Request
from yt_dlp import YoutubeDL

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("music-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
PUBLIC_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "change-this-secret")
ADMIN_ID = int(os.environ["ADMIN_ID"])

DB_PATH = "bot_stats.db"
MAX_FILE_BYTES = 45 * 1024 * 1024
TASHKENT = ZoneInfo("Asia/Tashkent")

ALLOWED_HOSTS = {
    "instagram.com", "www.instagram.com",
    "tiktok.com", "www.tiktok.com",
    "vm.tiktok.com", "vt.tiktok.com",
    "youtube.com", "www.youtube.com",
    "m.youtube.com", "youtu.be",
}

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
app = FastAPI()
download_lock = asyncio.Semaphore(1)


def now():
    return datetime.now(TASHKENT).isoformat(timespec="seconds")


def db():
    return sqlite3.connect(DB_PATH)


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                first_seen TEXT,
                last_seen TEXT
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                video_downloads INTEGER DEFAULT 0,
                audio_downloads INTEGER DEFAULT 0
            )
        """)
        con.execute("INSERT OR IGNORE INTO stats (id) VALUES (1)")


def save_user(user):
    if not user:
        return

    timestamp = now()

    with db() as con:
        con.execute("""
            INSERT INTO users
            (user_id, username, first_name, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_seen = excluded.last_seen
        """, (
            user.id, user.username, user.first_name,
            timestamp, timestamp
        ))


def add_download(kind):
    column = "video_downloads" if kind == "video" else "audio_downloads"
    with db() as con:
        con.execute(
            f"UPDATE stats SET {column} = {column} + 1 WHERE id = 1"
        )


def get_stats():
    today = datetime.now(TASHKENT).date().isoformat()

    with db() as con:
        total = con.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        new_today = con.execute(
            "SELECT COUNT(*) FROM users WHERE first_seen LIKE ?",
            (today + "%",)
        ).fetchone()[0]

        downloads = con.execute("""
            SELECT video_downloads, audio_downloads
            FROM stats WHERE id = 1
        """).fetchone()

        users = con.execute("""
            SELECT user_id, username, first_name
            FROM users ORDER BY last_seen DESC LIMIT 15
        """).fetchall()

    return total, new_today, downloads, users


def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📊 Общая статистика",
            callback_data="admin_summary"
        )],
        [InlineKeyboardButton(
            text="👥 Пользователи",
            callback_data="admin_users"
        )],
        [InlineKeyboardButton(
            text="🎬 Видео и 🎵 MP3",
            callback_data="admin_downloads"
        )]
    ])


def is_supported_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
        host = (parsed.hostname or "").lower()
        return (
            parsed.scheme in {"http", "https"}
            and host in ALLOWED_HOSTS
        )
    except Exception:
        return False


def get_downloaded_file(folder: str) -> Path:
    files = [
        p for p in Path(folder).iterdir()
        if p.is_file()
        and not p.name.endswith((".part", ".ytdl"))
    ]

    if not files:
        raise RuntimeError("Файл не найден.")

    path = max(files, key=lambda p: p.stat().st_mtime)

    if path.stat().st_size > MAX_FILE_BYTES:
        raise RuntimeError("Файл больше 45 МБ.")

    return path


def download_video(url: str, folder: str):
    options = {
        "format": "best[ext=mp4]/best",
        "outtmpl": str(Path(folder) / "video.%(ext)s"),
        "noplaylist": True,
        "max_filesize": MAX_FILE_BYTES,
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
    }

    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "video"

    return get_downloaded_file(folder), title


def download_audio(url: str, folder: str):
    options = {
        "format": "bestaudio/best",
        "outtmpl": str(Path(folder) / "audio.%(ext)s"),
        "noplaylist": True,
        "max_filesize": MAX_FILE_BYTES,
        "quiet": True,
        "no_warnings": True,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "0",
        }],
    }

    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "audio"

    path = get_downloaded_file(folder)

    if path.suffix.lower() != ".mp3":
        raise RuntimeError("Не удалось создать MP3.")

    return path, title


@dp.message(CommandStart())
async def start(message: Message):
    save_user(message.from_user)

    await message.answer(
        "Привет! 🎵🎬\n\n"
        "Я скачиваю видео и музыку в MP3 "
        "по ссылкам Instagram, TikTok и YouTube.\n\n"
        "Просто отправь ссылку — я сделаю всё автоматически!"
    )


@dp.message(Command("admin"))
async def admin_panel(message: Message):
    save_user(message.from_user)

    if not message.from_user or message.from_user.id != ADMIN_ID:
        await message.answer("⛔ Доступ запрещён.")
        return

    await message.answer(
        "🔐 АДМИН-ПАНЕЛЬ\n\nВыбери нужный раздел:",
        reply_markup=admin_keyboard()
    )


@dp.callback_query(F.data.startswith("admin_"))
async def admin_buttons(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    total, today, downloads, users = get_stats()
    video_count, audio_count = downloads

    if callback.data == "admin_summary":
        text = (
            "📊 ОБЩАЯ СТАТИСТИКА\n\n"
            f"👥 Всего пользователей: {total}\n"
            f"🆕 Новых сегодня: {today}\n"
            f"📥 Всего скачиваний: {video_count + audio_count}"
        )

    elif callback.data == "admin_downloads":
        text = (
            "📥 СКАЧИВАНИЯ\n\n"
            f"🎬 Видео: {video_count}\n"
            f"🎵 MP3: {audio_count}\n"
            f"📦 Всего файлов: {video_count + audio_count}"
        )

    elif callback.data == "admin_users":
        text = f"👥 ПОЛЬЗОВАТЕЛИ: {total}\n\nПоследние 15:\n"

        if users:
            for user_id, username, first_name in users:
                name = first_name or "Без имени"
                if username:
                    name += f" (@{username})"
                text += f"\n• {name}\n  ID: {user_id}\n"
        else:
            text += "\nПока пользователей нет."

    else:
        text = "Неизвестный раздел."

    await callback.answer()
    await callback.message.edit_text(
        text,
        reply_markup=admin_keyboard()
    )


@dp.message(F.text)
async def handle_link(message: Message):
    save_user(message.from_user)

    url = (message.text or "").strip()

    if not is_supported_url(url):
        await message.answer(
            "Отправь прямую ссылку Instagram, TikTok или YouTube."
        )
        return

    status = await message.answer(
        "⏳ Скачиваю видео и извлекаю музыку. Подожди..."
    )

    async with download_lock:
        try:
            with tempfile.TemporaryDirectory() as folder:
                video_path, title = await asyncio.to_thread(
                    download_video, url, folder
                )

                if video_path.suffix.lower() == ".mp4":
                    await message.answer_video(
                        video=FSInputFile(video_path),
                        caption=f"🎬 {title[:900]}"
                    )
                else:
                    await message.answer_document(
                        document=FSInputFile(video_path),
                        caption=f"🎬 {title[:900]}"
                    )

                add_download("video")

                audio_path, audio_title = await asyncio.to_thread(
                    download_audio, url, folder
                )

                await message.answer_audio(
                    audio=FSInputFile(audio_path),
                    title=audio_title[:64],
                    caption="🎵 Музыка из видео"
                )

                add_download("audio")

            await status.edit_text(
                "✅ Готово! Видео и музыка отправлены."
            )

        except Exception as exc:
            log.exception("Download failed")
            error = str(exc)[:300]

            await status.edit_text(
                "Не удалось скачать файлы.\n\n"
                "Возможно, публикация закрытая или платформа "
                "ограничила скачивание.\n\n"
                f"Причина: {error}"
            )


@app.on_event("startup")
async def on_startup():
    init_db()

    await bot.set_my_commands([
        BotCommand(command="start", description="Запустить бота")
    ])

    await bot.set_webhook(
        url=f"{PUBLIC_URL}/telegram/{WEBHOOK_SECRET}",
        secret_token=WEBHOOK_SECRET,
        drop_pending_updates=True,
    )
    log.info("Webhook configured")


@app.on_event("shutdown")
async def on_shutdown():
    await bot.delete_webhook()
    await bot.session.close()


@app.post("/telegram/{path_secret}")
async def telegram_webhook(
    request: Request,
    path_secret: str,
    x_telegram_bot_api_secret_token: str = Header(default="")
):
    if (
        path_secret != WEBHOOK_SECRET
        or x_telegram_bot_api_secret_token != WEBHOOK_SECRET
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    update = await request.json()

    from aiogram.types import Update
    await dp.feed_update(bot, Update.model_validate(update))

    return {"ok": True}


@app.get("/")
async def health():
    return {"status": "ok", "service": "music downloader bot"}
