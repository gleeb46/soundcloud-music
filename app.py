import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import FastAPI, Header, HTTPException, Request, Depends
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from aiogram import Bot
from aiogram.types import Update

import bot_logic

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("soundcloud-miniapp")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
WEBHOOK_PATH = "/telegram/webhook"
MAX_AUTH_AGE = 24 * 60 * 60

bot = Bot(token=BOT_TOKEN) if BOT_TOKEN else None
app = FastAPI(title="SoundCloud Music Mini App")


def validate_init_data(init_data: str) -> dict:
    """Validate Telegram WebApp initData using the bot token."""
    if not BOT_TOKEN or not init_data:
        raise HTTPException(status_code=401, detail="Откройте приложение через Telegram-бота.")

    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = pairs.pop("hash", None)
        pairs.pop("signature", None)
        if not received_hash:
            raise ValueError("hash missing")

        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(pairs.items())
        )
        secret_key = hmac.new(
            b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256
        ).digest()
        calculated_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            raise ValueError("invalid hash")

        auth_date = int(pairs.get("auth_date", "0"))
        if auth_date <= 0 or time.time() - auth_date > MAX_AUTH_AGE:
            raise ValueError("expired initData")

        user = json.loads(pairs.get("user", "{}"))
        if not user.get("id"):
            raise ValueError("user missing")
        return user
    except HTTPException:
        raise
    except Exception as exc:
        logger.info("Telegram initData validation failed: %s", exc)
        raise HTTPException(status_code=401, detail="Не удалось подтвердить Telegram-сессию.")


async def telegram_user(x_telegram_init_data: str | None = Header(default=None)):
    if not x_telegram_init_data:
        raise HTTPException(status_code=401, detail="Нет данных авторизации Telegram.")
    return validate_init_data(x_telegram_init_data)


@app.get("/api/health")
async def health():
    return {"ok": True, "service": "soundcloud-miniapp"}


@app.post("/api/search")
async def search(request: Request, user=Depends(telegram_user)):
    payload = await request.json()
    query = str(payload.get("query", "")).strip()[:160]
    mode = str(payload.get("mode", "all"))
    if not query:
        raise HTTPException(status_code=400, detail="Введите запрос для поиска.")
    if mode not in {"all", "author", "track"}:
        raise HTTPException(status_code=400, detail="Неизвестный режим поиска.")

    # Search a wider set for field-specific filtering.
    limit = 25 if mode in {"author", "track"} else bot_logic.SEARCH_LIMIT
    results = await asyncio.to_thread(bot_logic.search_soundcloud, query, limit)

    needle = query.casefold()
    if mode == "author":
        results = [t for t in results if needle in (t.get("uploader") or "").casefold()]
    elif mode == "track":
        results = [t for t in results if needle in (t.get("title") or "").casefold()]

    output = []
    for track in results[:12]:
        key = bot_logic.cache_track(track)
        output.append({
            "id": key,
            "title": track.get("title") or "Без названия",
            "artist": track.get("uploader") or "Неизвестный автор",
            "duration": bot_logic.format_duration(track.get("duration")),
            "duration_seconds": track.get("duration"),
            "thumbnail": track.get("thumbnail"),
            "url": track.get("url"),
        })
    return {"results": output, "count": len(output)}


@app.get("/api/download/{track_id}")
async def download(track_id: str, user=Depends(telegram_user)):
    track = bot_logic.TRACK_CACHE.get(track_id)
    if not track:
        raise HTTPException(status_code=404, detail="Результат устарел. Выполните поиск ещё раз.")

    result = await asyncio.to_thread(
        bot_logic.download_track, track["url"], track.get("thumbnail")
    )
    if not result or not result.get("audio") or not result["audio"].exists():
        raise HTTPException(status_code=502, detail="Не удалось скачать этот трек.")

    audio_path = result["audio"]
    thumb_path = result.get("thumb")
    if audio_path.stat().st_size > bot_logic.MAX_FILE_SIZE:
        audio_path.unlink(missing_ok=True)
        if thumb_path:
            thumb_path.unlink(missing_ok=True)
        raise HTTPException(status_code=413, detail="Файл превышает лимит Telegram (50 МБ).")

    safe_name = re_safe_filename(track.get("title") or "soundcloud-track") + ".mp3"

    def cleanup():
        audio_path.unlink(missing_ok=True)
        if thumb_path:
            thumb_path.unlink(missing_ok=True)

    return FileResponse(
        audio_path,
        media_type="audio/mpeg",
        filename=safe_name,
        background=BackgroundTask(cleanup),
    )


def re_safe_filename(value: str) -> str:
    import re
    value = re.sub(r'[\\/:*?"<>|]+', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    return (value[:90] or "soundcloud-track")


@app.post(WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    if bot is None:
        raise HTTPException(status_code=503, detail="BOT_TOKEN is not configured")
    if WEBHOOK_SECRET:
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
            raise HTTPException(status_code=403, detail="Invalid webhook secret")
    try:
        update = Update.model_validate(await request.json(), context={"bot": bot})
        await bot_logic.dp.feed_update(bot, update)
        return JSONResponse({"ok": True})
    except Exception:
        logger.exception("Telegram webhook update failed")
        raise HTTPException(status_code=500, detail="Webhook processing failed")


@app.on_event("startup")
async def startup():
    if bot is None:
        logger.error("BOT_TOKEN is missing. API is available, Telegram bot is not.")
        return
    if not WEBAPP_URL:
        logger.warning("WEBAPP_URL is not set. Mini App launch button will not appear.")
    public_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if public_url:
        webhook_url = public_url + WEBHOOK_PATH
        await bot.set_webhook(
            webhook_url,
            secret_token=WEBHOOK_SECRET or None,
            allowed_updates=bot_logic.dp.resolve_used_update_types(),
        )
        logger.info("Telegram webhook configured: %s", webhook_url)


@app.on_event("shutdown")
async def shutdown():
    if bot is not None:
        # Не удаляем webhook при штатном завершении: Render может перезапускать
        # бесплатный сервис, а Telegram должен продолжать хранить pending updates.
        await bot.session.close()


# Serve the responsive Mini App from the same HTTPS service.
app.mount("/", StaticFiles(directory="web", html=True), name="web")
