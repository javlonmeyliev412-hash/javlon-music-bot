
import asyncio
import logging
import os
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, FSInputFile
from fastapi import FastAPI, Header, HTTPException, Request
from yt_dlp import YoutubeDL

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("music-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
PUBLIC_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "change-this-secret")

MAX_FILE_BYTES = 45 * 1024 * 1024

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
        raise RuntimeError(
            "Файл больше 45 МБ. Попробуй видео меньшего размера."
        )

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

    path = get_downloaded_file(folder)
    return path, title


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
    await message.answer(
        "Привет! 🎵🎬\n\n"
        "Я скачиваю видео и музыку в MP3 "
        "по ссылкам Instagram, TikTok и YouTube.\n\n"
        "Просто отправь ссылку — я сделаю всё автоматически!"
    )


@dp.message(F.text)
async def handle_link(message: Message):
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

                audio_path, audio_title = await asyncio.to_thread(
                    download_audio, url, folder
                )

                await message.answer_audio(
                    audio=FSInputFile(audio_path),
                    title=audio_title[:64],
                    caption="🎵 Музыка из видео"
                )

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
    return {
        "status": "ok",
        "service": "music downloader bot"
    }
