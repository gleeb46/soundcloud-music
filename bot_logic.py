import asyncio
import hashlib
import html
import logging
import os
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import yt_dlp
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import FSInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
DOWNLOAD_DIR = Path(tempfile.mkdtemp(prefix="sc_bot_"))
SEARCH_LIMIT = 8
INLINE_RESULTS_LIMIT = 10
MAX_FILE_SIZE = 50 * 1024 * 1024
LABEL_MAX_LENGTH = 60

TRACK_CACHE: dict[str, dict] = {}

# =========================================================
# ТЕКСТЫ БОТА — МЕНЯЙ ЗДЕСЬ
# =========================================================
MSG_START = (
    "🎵 <b>SoundCloud Downloader</b>\n\n"
    "Как пользоваться:\n"
    "• Отправь название трека — покажу результаты с обложками.\n"
    "• Или набери <code>@{bot_name} название</code> в любом чате "
    "— увидишь карточки с обложками.\n\n"
    "Команды: <code>/search</code> общий поиск, <code>/author</code> автор, <code>/track</code> название.\n\n"
    "Нажми «Скачать» — пришлю MP3 с обложкой."
)
MSG_SEARCHING = "🔍 Ищу: {query}"
MSG_NO_RESULTS = "ТАКОГО не существует"
MSG_FOUND = "Нашёл {count} вариантов. Выбирай:"
MSG_DOWNLOADING = "⏳ Скачиваю: {title} — {uploader}"
MSG_FAILED = "Не удалось скачать трек"
MSG_TOO_BIG = "Файл больше 50 МБ (лимит Telegram)."
MSG_DONE = "ЕЕЕЕ"
MSG_EXPIRED = "Поищи трек заново"
MSG_CAPTION = "🎵 <b>{title}</b>\n {uploader}"
MSG_INLINE_PLACEHOLDER = "Введи название трека"
MSG_INLINE_NOT_FOUND = "Ничего не найдено"
MSG_GROUP_HINT = "В группе пиши: /search название трека\nТолько автор: /author имя\nТолько трек: /track название"
BTN_DOWNLOAD = "⬇️ Скачать MP3"
MSG_DOWNLOAD_TOAST = "⏳ Скачиваю..."

AUDIO_EXTS = ("m4a", "opus", "webm", "mp3", "aac", "wav", "ogg")
IMG_EXTS = ("jpg", "jpeg", "png", "webp")


class SearchStates(StatesGroup):
    waiting_for_selection = State()


# ---------- утилиты ----------

def esc(text: str) -> str:
    return html.escape(str(text or ""))


def safe_caption(track: dict) -> str:
    return MSG_CAPTION.format(
        title=esc(track["title"]),
        uploader=esc(track["uploader"]),
    )


def format_duration(seconds) -> str:
    if not seconds:
        return ""
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    return f"{m}:{s:02d}"


def cache_track(track: dict) -> str:
    if len(TRACK_CACHE) > 10000:
        TRACK_CACHE.clear()
    key = hashlib.md5(track["url"].encode()).hexdigest()[:16]
    TRACK_CACHE[key] = track
    return key


def cleanup_old_files(max_age_seconds: int = 1800) -> None:
    now = time.time()
    try:
        for f in DOWNLOAD_DIR.iterdir():
            try:
                if f.is_file() and (now - f.stat().st_mtime) > max_age_seconds:
                    f.unlink()
            except Exception:
                pass
    except Exception:
        pass


def pick_thumbnail(entry: dict) -> str | None:
    def upgrade(url: str) -> str:
        if "-large." in url:
            return url.replace("-large.", "-t500x500.")
        return url

    thumb = entry.get("thumbnail")
    if thumb:
        return upgrade(thumb)

    thumbs = entry.get("thumbnails") or []
    if thumbs:
        for t in reversed(thumbs):
            url = t.get("url")
            if url:
                return upgrade(url)

    artwork = entry.get("artwork_url")
    if artwork:
        return upgrade(artwork)

    return None


def find_file_with_prefix(prefix: str, exts: tuple) -> Path | None:
    for ext in exts:
        candidate = DOWNLOAD_DIR / f"{prefix}.{ext}"
        if candidate.exists():
            return candidate
    return None


def fetch_thumbnail_file(url: str, track_id: str) -> Path | None:
    if not url:
        return None
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read()
        if not data or len(data) < 100:
            return None
        low = url.lower()
        ext = "jpg"
        if ".png" in low:
            ext = "png"
        elif ".webp" in low:
            ext = "webp"
        path = DOWNLOAD_DIR / f"{track_id}.{ext}"
        path.write_bytes(data)
        return path
    except Exception as exc:
        logger.warning("thumbnail fetch failed: %s", exc)
        return None


# ---------- поиск и скачивание ----------

def search_soundcloud(query: str, limit: int = SEARCH_LIMIT) -> list[dict]:
    ydl_opts = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "extract_flat": False,
        "ignoreerrors": True,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"scsearch{limit}:{query}", download=False)
    except Exception as exc:
        logger.exception("search failed: %s", exc)
        return []

    entries = info.get("entries") or []
    results = []
    for entry in entries:
        if not entry:
            continue
        url = entry.get("webpage_url") or entry.get("url")
        if not url:
            continue

        results.append({
            "title": entry.get("title") or "Unknown",
            "uploader": entry.get("uploader") or "Unknown",
            "url": url,
            "duration": entry.get("duration"),
            "thumbnail": pick_thumbnail(entry),
        })

    logger.info("search '%s' -> %d results", query, len(results))
    return results


def download_track(url: str, thumb_url: str | None = None) -> dict | None:
    """Возвращает {'audio': Path, 'thumb': Path|None} или None."""
    cleanup_old_files()

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": str(DOWNLOAD_DIR / "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "writethumbnail": True,
        "ignoreerrors": True,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as exc:
        logger.exception("download failed: %s", exc)
        return None

    if not info:
        logger.error("download returned None for %s", url)
        return None

    track_id = info.get("id")
    if not track_id:
        return None

    title = " ".join((info.get("title") or "Unknown").split()).replace('"', "'")[:200]
    uploader = " ".join((info.get("uploader") or "Unknown").split()).replace('"', "'")[:200]

    audio_file = find_file_with_prefix(track_id, AUDIO_EXTS)
    if not audio_file:
        logger.error("audio file not found for id=%s", track_id)
        return None

    thumb_file = find_file_with_prefix(track_id, IMG_EXTS)
    if not thumb_file and thumb_url:
        thumb_file = fetch_thumbnail_file(thumb_url, track_id)

    logger.info(
        "downloaded: audio=%s, thumb=%s",
        audio_file.name,
        thumb_file.name if thumb_file else "NONE",
    )

    mp3_path = DOWNLOAD_DIR / f"{track_id}.mp3"

    def build_cmd(with_thumb: bool, with_meta: bool) -> list[str]:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(audio_file),
        ]
        if with_thumb and thumb_file:
            cmd += [
                "-i", str(thumb_file),
                "-map", "0:a:0", "-map", "1:v:0",
                "-c:v", "mjpeg",
                "-metadata:s:v", "title=Album cover",
                "-metadata:s:v", "comment=Cover (front)",
            ]
        else:
            cmd += ["-map", "0:a:0"]

        cmd += ["-c:a", "libmp3lame", "-b:a", "192k", "-id3v2_version", "3"]

        if with_meta:
            cmd += [
                "-metadata", f"title={title}",
                "-metadata", f"artist={uploader}",
            ]
        cmd += [str(mp3_path)]
        return cmd

    converted = False
    for with_thumb, with_meta in ((True, True), (False, True), (False, False)):
        try:
            result = subprocess.run(
                build_cmd(with_thumb, with_meta),
                capture_output=True,
                timeout=120,
            )
            if result.returncode == 0 and mp3_path.exists():
                logger.info(
                    "ffmpeg OK (thumb=%s meta=%s) -> %d bytes",
                    with_thumb, with_meta, mp3_path.stat().st_size,
                )
                converted = True
                break
            logger.warning(
                "ffmpeg failed (thumb=%s meta=%s): %s",
                with_thumb, with_meta,
                result.stderr.decode(errors="ignore")[:300],
            )
        except Exception as exc:
            logger.exception("ffmpeg error: %s", exc)

    # Исходник (m4a) больше не нужен
    if audio_file and audio_file != mp3_path:
        audio_file.unlink(missing_ok=True)

    if not converted or not mp3_path.exists():
        if thumb_file:
            thumb_file.unlink(missing_ok=True)
        return None

    # НЕ удаляем thumb_file — он нужен для send_audio(thumbnail=...)
    return {"audio": mp3_path, "thumb": thumb_file}


# ---------- клавиатуры ----------

def build_keyboard(results: list[dict]) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for track in results:
        label = f"{track['title']} - {track['uploader']}"
        if len(label) > LABEL_MAX_LENGTH:
            label = label[: LABEL_MAX_LENGTH - 3] + "..."
        key = cache_track(track)
        builder.button(text=label, callback_data=f"dl:{key}")
    builder.adjust(1)
    return builder.as_markup()


# ---------- отправка ----------

def detect_chat_id(callback: types.CallbackQuery) -> int | None:
    if callback.message:
        chat_id = callback.message.chat.id
        logger.info(
            "detect_chat_id: chat_id=%s chat_type=%s",
            chat_id, callback.message.chat.type,
        )
        return chat_id
    logger.warning(
        "detect_chat_id: callback.message is None (inline_message_id=%s)",
        callback.inline_message_id,
    )
    return None


async def update_status(callback: types.CallbackQuery, text: str) -> None:
    if not callback.message or callback.message.photo:
        return
    try:
        await callback.message.edit_text(text)
    except Exception:
        pass


async def notify_error(callback: types.CallbackQuery, text: str, chat_id: int) -> None:
    if callback.message and not callback.message.photo:
        try:
            await callback.message.edit_text(text)
            return
        except Exception:
            pass
    try:
        await callback.bot.send_message(chat_id=chat_id, text=text)
    except Exception:
        pass


async def send_track(callback: types.CallbackQuery, track: dict) -> None:
    chat_id = detect_chat_id(callback)
    if chat_id is None:
        chat_id = callback.from_user.id
        logger.info("send_track: fallback to user DM %s", chat_id)

    await update_status(
        callback,
        MSG_DOWNLOADING.format(
            title=esc(track["title"]),
            uploader=esc(track["uploader"]),
        ),
    )

    result = await asyncio.to_thread(
        download_track, track["url"], track.get("thumbnail")
    )
    if not result or not result["audio"].exists():
        await notify_error(callback, MSG_FAILED, chat_id)
        return

    audio_path = result["audio"]
    thumb_path = result.get("thumb")

    try:
        if audio_path.stat().st_size > MAX_FILE_SIZE:
            await notify_error(callback, MSG_TOO_BIG, chat_id)
            return

        # Обложка вшита в MP3 (attached_pic). Дополнительно передаём
        # thumbnail=FSInputFile, чтобы Telegram гарантированно показал
        # обложку в плеере. Telegram требует JPEG, поэтому проверяем
        # расширение — если не jpg, полагаемся на встроенную.
        kwargs = {}
        if thumb_path and thumb_path.exists():
            if thumb_path.suffix.lower() in (".jpg", ".jpeg"):
                kwargs["thumbnail"] = FSInputFile(thumb_path)

        try:
            await callback.bot.send_audio(
                chat_id=chat_id,
                audio=FSInputFile(audio_path),
                title=track["title"][:64],
                performer=track["uploader"][:64],
                caption=safe_caption(track),
                parse_mode="HTML",
                **kwargs,
            )
        except Exception as exc:
            logger.warning("send_audio with thumbnail failed: %s, retrying", exc)
            await callback.bot.send_audio(
                chat_id=chat_id,
                audio=FSInputFile(audio_path),
                title=track["title"][:64],
                performer=track["uploader"][:64],
                caption=safe_caption(track),
                parse_mode="HTML",
            )

        await update_status(callback, MSG_DONE)
    except Exception as exc:
        logger.exception("send audio failed: %s", exc)
        await notify_error(callback, MSG_FAILED, chat_id)
    finally:
        audio_path.unlink(missing_ok=True)
        if thumb_path:
            thumb_path.unlink(missing_ok=True)


# ---------- роутеры ----------

dp = Dispatcher(storage=MemoryStorage())


@dp.message(CommandStart())
async def handle_start(message: types.Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    text = MSG_START.format(bot_name=(await bot.me()).username)
    keyboard = None
    if WEBAPP_URL:
        keyboard = types.InlineKeyboardMarkup(inline_keyboard=[[
            types.InlineKeyboardButton(
                text="🎧 Открыть музыкальное приложение",
                web_app=types.WebAppInfo(url=WEBAPP_URL),
            )
        ]])
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)


@dp.message(Command("search"))
async def handle_search_cmd(message: types.Message, state: FSMContext) -> None:
    """Общий поиск: SoundCloud ищет по названию и автору одновременно."""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Использование: <code>/search название или автор + название</code>", parse_mode="HTML")
        return
    await _do_search(message, state, parts[1].strip(), mode="all")


@dp.message(Command("author"))
async def handle_author_cmd(message: types.Message, state: FSMContext) -> None:
    """Поиск по автору: оставляем результаты, где совпадает имя исполнителя."""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Использование: <code>/author имя автора</code>", parse_mode="HTML")
        return
    await _do_search(message, state, parts[1].strip(), mode="author")


@dp.message(Command("track"))
async def handle_track_cmd(message: types.Message, state: FSMContext) -> None:
    """Поиск только по названию трека."""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Использование: <code>/track название трека</code>", parse_mode="HTML")
        return
    await _do_search(message, state, parts[1].strip(), mode="track")


@dp.message(F.text)
async def handle_search(message: types.Message, state: FSMContext, bot: Bot) -> None:
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return

    if message.chat.type != "private":
        me = await bot.me()
        mention = f"@{me.username}".lower()
        text_lower = text.lower()
        is_reply_to_me = (
            message.reply_to_message
            and message.reply_to_message.from_user
            and message.reply_to_message.from_user.id == me.id
        )
        if mention not in text_lower and not is_reply_to_me:
            return
        text = text_lower.replace(mention, "").strip()
        if not text:
            return

    await _do_search(message, state, text, mode="all")


async def _do_search(message: types.Message, state: FSMContext, query: str, mode: str = "all") -> None:
    status = await message.answer(
        MSG_SEARCHING.format(query=esc(query)),
        parse_mode="HTML",
    )

    # Для фильтров запрашиваем больше кандидатов, затем применяем точное поле.
    fetch_limit = 25 if mode in ("author", "track") else SEARCH_LIMIT
    results = await asyncio.to_thread(search_soundcloud, query, fetch_limit)

    needle = query.casefold().strip()
    if mode == "author":
        results = [t for t in results if needle in (t.get("uploader") or "").casefold()]
    elif mode == "track":
        results = [t for t in results if needle in (t.get("title") or "").casefold()]

    results = results[:SEARCH_LIMIT]
    if not results:
        try:
            await status.edit_text(MSG_NO_RESULTS)
        except Exception:
            await message.answer(MSG_NO_RESULTS)
        return

    await state.update_data(results=results)
    await state.set_state(SearchStates.waiting_for_selection)

    try:
        await status.delete()
    except Exception:
        pass

    # Каждая карточка — отдельное сообщение с собственной обложкой и кнопкой.
    # Так обложка визуально стоит слева от информации в списке чата,
    # а кнопка скачивания относится только к своему треку.
    await message.answer(f"🎧 <b>Найдено: {len(results)}</b>", parse_mode="HTML")

    for index, track in enumerate(results, start=1):
        key = cache_track(track)
        duration = format_duration(track.get("duration"))
        caption = (
            f"<b>{index}. {esc(track['title'])}</b>\n"
            f"👤 {esc(track['uploader'])}"
        )
        if duration:
            caption += f"\n⏱ {duration}"

        keyboard = types.InlineKeyboardMarkup(inline_keyboard=[[
            types.InlineKeyboardButton(
                text=BTN_DOWNLOAD,
                callback_data=f"dl:{key}",
            )
        ]])

        thumbnail = track.get("thumbnail")
        try:
            if thumbnail:
                await message.answer_photo(
                    photo=thumbnail,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
            else:
                await message.answer(
                    caption,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
        except Exception as exc:
            logger.warning("track card send failed: %s", exc)
            await message.answer(
                caption,
                parse_mode="HTML",
                reply_markup=keyboard,
            )


@dp.callback_query(F.data.startswith("dl:"))
async def handle_download(callback: types.CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    track = TRACK_CACHE.get(key)
    if not track:
        await callback.answer(MSG_EXPIRED, show_alert=True)
        await state.clear()
        return

    await callback.answer(MSG_DOWNLOAD_TOAST)
    await send_track(callback, track)
    await state.clear()


@dp.inline_query()
async def handle_inline(query: types.InlineQuery) -> None:
    text = (query.query or "").strip()
    if not text:
        await query.answer(
            [],
            switch_pm_text=MSG_INLINE_PLACEHOLDER,
            switch_pm_parameter="start",
            cache_time=5,
        )
        return

    results = await asyncio.to_thread(
        search_soundcloud, text, INLINE_RESULTS_LIMIT
    )
    if not results:
        await query.answer(
            [],
            switch_pm_text=MSG_INLINE_NOT_FOUND,
            switch_pm_parameter="start",
            cache_time=5,
        )
        return

    inline_results: list[types.InlineQueryResult] = []
    for track in results:
        key = cache_track(track)
        desc = track["uploader"]
        dur = format_duration(track.get("duration"))
        if dur:
            desc += f" · {dur}"

        caption = safe_caption(track)
        if dur:
            caption += f"\n⏱ {dur}"

        reply_markup = types.InlineKeyboardMarkup(
            inline_keyboard=[[
                types.InlineKeyboardButton(
                    text=BTN_DOWNLOAD,
                    callback_data=f"dl:{key}",
                )
            ]]
        )

        # Article с thumbnail_url — маленькая обложка слева от названия
        # в выпадающем списке. При выборе шлётся текст (не фото).
        inline_results.append(
            types.InlineQueryResultArticle(
                id=key,
                title=track["title"],
                description=desc,
                thumbnail_url=track.get("thumbnail"),
                input_message_content=types.InputTextMessageContent(
                    message_text=caption,
                    parse_mode="HTML",
                ),
                reply_markup=reply_markup,
            )
        )

    try:
        await query.answer(inline_results, cache_time=10)
    except Exception as exc:
        logger.warning("inline answer failed: %s, retrying without parse_mode", exc)
        for item in inline_results:
            try:
                if hasattr(item, "parse_mode"):
                    item.parse_mode = None
                imc = getattr(item, "input_message_content", None)
                if imc and hasattr(imc, "parse_mode"):
                    imc.parse_mode = None
            except Exception:
                pass
        try:
            await query.answer(inline_results, cache_time=10)
        except Exception as exc2:
            logger.exception("inline answer failed twice: %s", exc2)
            await query.answer([], cache_time=5)


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is not set")
    cleanup_old_files()
    bot = Bot(token=BOT_TOKEN)
    try:
        await dp.start_polling(
            bot,
            allowed_updates=["message", "callback_query", "inline_query"],
        )
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())