import asyncio
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from telegram import Update, InputSticker, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder, CommandHandler, ContextTypes,
    MessageHandler, CallbackQueryHandler, filters,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
except ValueError:
    ADMIN_ID = 0

DAILY_STICKER_LIMIT = int(os.getenv("DAILY_STICKER_LIMIT", "5"))
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "50"))
MAX_FILE_SIZE = MAX_FILE_MB * 1024 * 1024
DB_PATH = os.getenv("DB_PATH", "bot.db")
TEMP_DIR = Path(os.getenv("TEMP_DIR", tempfile.gettempdir()))
TEMP_DIR.mkdir(parents=True, exist_ok=True)
VIDEO_LIMIT_BYTES = 256 * 1024
PHOTO_LIMIT_BYTES = 512 * 1024
PACK_SUFFIX = " | @Vid2Sticker_bot"
MAX_PACK_TITLE_LENGTH = 64
MAX_CUSTOM_TITLE_LENGTH = MAX_PACK_TITLE_LENGTH - len(PACK_SUFFIX)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("StickerStudioBot")


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Sticker Studio bot is running")

    def log_message(self, fmt, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    Thread(target=server.serve_forever, daemon=True).start()
    logger.info("Health server listening on port %s", port)


user_sessions = {}
session_locks = {}
pending_pack_titles = {}


def get_user_lock(user_id):
    if user_id not in session_locks:
        session_locks[user_id] = asyncio.Lock()
    return session_locks[user_id]


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                created_at TEXT NOT NULL,
                last_seen TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_usage (
                user_id INTEGER NOT NULL,
                usage_date TEXT NOT NULL,
                sticker_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(user_id, usage_date)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS packs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                pack_name TEXT NOT NULL UNIQUE,
                pack_title TEXT NOT NULL,
                sticker_format TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
    logger.info("Database initialized")


def today():
    return datetime.utcnow().date().isoformat()


def is_admin(user_id):
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def register_user(user):
    if not user:
        return
    now = datetime.utcnow().isoformat()
    with get_db() as conn:
        conn.execute("""
            INSERT INTO users (
                user_id, username, first_name, last_name, created_at, last_seen
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                last_name=excluded.last_name,
                last_seen=excluded.last_seen
        """, (user.id, user.username, user.first_name, user.last_name, now, now))


def get_user_ids():
    with get_db() as conn:
        rows = conn.execute("SELECT user_id FROM users").fetchall()
    return [row["user_id"] for row in rows]


def get_today_usage(user_id):
    if is_admin(user_id):
        return 0
    with get_db() as conn:
        row = conn.execute("""
            SELECT sticker_count FROM daily_usage
            WHERE user_id=? AND usage_date=?
        """, (user_id, today())).fetchone()
    return row["sticker_count"] if row else 0


def consume_sticker(user_id):
    if is_admin(user_id):
        return True, None
    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT sticker_count FROM daily_usage
            WHERE user_id=? AND usage_date=?
        """, (user_id, today())).fetchone()
        used = row["sticker_count"] if row else 0
        if used >= DAILY_STICKER_LIMIT:
            conn.rollback()
            return False, 0
        if row:
            conn.execute("""
                UPDATE daily_usage SET sticker_count=sticker_count+1
                WHERE user_id=? AND usage_date=?
            """, (user_id, today()))
        else:
            conn.execute("""
                INSERT INTO daily_usage(user_id, usage_date, sticker_count)
                VALUES (?, ?, 1)
            """, (user_id, today()))
        conn.commit()
        return True, DAILY_STICKER_LIMIT - used - 1
    except Exception:
        conn.rollback()
        logger.exception("Limit update failed")
        raise
    finally:
        conn.close()


def rollback_sticker(user_id):
    if is_admin(user_id):
        return
    with get_db() as conn:
        conn.execute("""
            UPDATE daily_usage
            SET sticker_count=CASE WHEN sticker_count>0 THEN sticker_count-1 ELSE 0 END
            WHERE user_id=? AND usage_date=?
        """, (user_id, today()))


def remove_file(path):
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except Exception:
        logger.exception("Cannot remove file: %s", path)


def cleanup_session(user_id):
    session = user_sessions.pop(user_id, None)
    if session:
        remove_file(session.get("input"))
        remove_file(session.get("output"))


def ensure_ffmpeg():
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg topilmadi. Dockerfile orqali o'rnating.")
    result = subprocess.run(
        [ffmpeg, "-version"], capture_output=True, text=True
    )
    if result.returncode:
        raise RuntimeError("FFmpeg ishlamayapti.")
    logger.info("FFmpeg found: %s", ffmpeg)


def run_ffmpeg(command):
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        logger.error("FFmpeg error: %s", result.stderr[-2000:])
        raise RuntimeError("FFmpeg xatosi")


def convert_to_webm(src, dst, green=False, key_color=None):
    """
    Convert video to a Telegram WEBM sticker and remove a solid background.
    Green uses chromakey (YUV); white/black use colorkey (RGB).
    """
    if green:
        key_color = "green"

    filters_list = ["fps=30"]

    if key_color == "green":
        filters_list.append("chromakey=0x00FF00:0.25:0.08")
    elif key_color == "white":
        filters_list.extend(["format=rgba", "colorkey=0xFFFFFF:0.22:0.08"])
    elif key_color == "black":
        filters_list.extend(["format=rgba", "colorkey=0x000000:0.22:0.08"])

    filters_list.extend([
        "scale=512:512:force_original_aspect_ratio=decrease",
        "pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black@0",
        "format=yuva420p",
    ])
    vf = ",".join(filters_list)

    Path(dst).unlink(missing_ok=True)
    last_error = None
    for bitrate in ("450K", "300K", "200K", "120K", "70K"):
        command = [
            "ffmpeg", "-y", "-i", str(src), "-t", "3",
            "-vf", vf,
            "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
            "-b:v", bitrate, "-an", "-auto-alt-ref", "0", str(dst),
        ]
        try:
            run_ffmpeg(command)
        except Exception as exc:
            last_error = exc
            break
        if Path(dst).exists() and Path(dst).stat().st_size <= VIDEO_LIMIT_BYTES:
            return

    if last_error:
        raise last_error
    raise RuntimeError("WEBM hajmi 256 KB dan katta")


def convert_to_webp(src, dst):
    Path(dst).unlink(missing_ok=True)
    for quality in ("90", "75", "55", "35"):
        command = [
            "ffmpeg", "-y", "-i", str(src), "-frames:v", "1",
            "-vf", "scale=512:512:force_original_aspect_ratio=decrease",
            "-c:v", "libwebp", "-quality", quality, str(dst),
        ]
        run_ffmpeg(command)
        if Path(dst).exists() and Path(dst).stat().st_size <= PHOTO_LIMIT_BYTES:
            return
    raise RuntimeError("WEBP hajmi 512 KB dan katta")


def get_pack(user_id, sticker_format):
    with get_db() as conn:
        return conn.execute("""
            SELECT pack_name, pack_title FROM packs
            WHERE user_id=? AND sticker_format=?
            ORDER BY id DESC LIMIT 1
        """, (user_id, sticker_format)).fetchone()


def save_pack(user_id, pack_name, pack_title, sticker_format):
    with get_db() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO packs(
                user_id, pack_name, pack_title, sticker_format, created_at
            ) VALUES (?, ?, ?, ?, ?)
        """, (user_id, pack_name, pack_title, sticker_format,
              datetime.utcnow().isoformat()))


def make_pack_title(custom_title):
    clean_title = " ".join((custom_title or "").strip().split())
    if not clean_title:
        clean_title = "My Stickers"
    clean_title = clean_title[:MAX_CUSTOM_TITLE_LENGTH]
    return clean_title + PACK_SUFFIX


async def add_to_pack(bot, user_id, file_path, sticker_format, custom_title=None):
    sticker = InputSticker(
        sticker=Path(file_path).read_bytes(),
        emoji_list=["😀"],
        format=sticker_format,
    )
    pack = get_pack(user_id, sticker_format)
    if pack:
        await bot.add_sticker_to_set(
            user_id=user_id, name=pack["pack_name"], sticker=sticker
        )
        return pack["pack_name"]

    me = await bot.get_me()
    pack_name = f"s{user_id}_{uuid.uuid4().hex[:6]}_by_{me.username}"
    pack_title = make_pack_title(custom_title)
    await bot.create_new_sticker_set(
        user_id=user_id, name=pack_name, title=pack_title,
        stickers=[sticker],
    )
    save_pack(user_id, pack_name, pack_title, sticker_format)
    return pack_name


async def deliver_sticker_to_pack(message, bot, user_id, file_path, sticker_format, context):
    """Add to an existing pack or ask for a title before creating a new pack."""
    existing = get_pack(user_id, sticker_format)
    if existing:
        pack_name = await add_to_pack(bot, user_id, file_path, sticker_format)
        return f"Stiker paketga qo'shildi:\nhttps://t.me/addstickers/{pack_name}"

    pending_pack_titles[user_id] = {
        "file_path": str(file_path),
        "sticker_format": sticker_format,
    }
    await message.reply_text(
        f"Yangi stiker paketi uchun nom yuboring.\n"
        f"Masalan: Kumush Stickers\n\n"
        f"Nom oxiriga avtomatik «@Vid2Sticker_bot» qo'shiladi.\n"
        f"Nom {MAX_CUSTOM_TITLE_LENGTH} belgigacha bo'lishi mumkin.\n"
        "Bekor qilish uchun /cancel yozing."
    )
    return None


START_TEXT = (
    "Salom!\n\n"
    "Menga video, GIF yoki rasm yuboring — stikerga aylantiraman.\n\n"
    f"Kunlik limit: {DAILY_STICKER_LIMIT} ta stiker.\n"
    "Video uchun fon rangini tanlashingiz mumkin. "
    "Yashil fonni avtomatik tanlash uchun izohga «green» deb yozing."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_user(update.effective_user)
    await update.effective_message.reply_text(START_TEXT)


async def limit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if is_admin(user_id):
        await update.effective_message.reply_text("Siz adminsiz — limit yo'q.")
        return
    await update.effective_message.reply_text(
        f"Bugun: {get_today_usage(user_id)}/{DAILY_STICKER_LIMIT}"
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    pending = pending_pack_titles.pop(user_id, None)
    if pending:
        remove_file(pending.get("file_path"))
        await update.effective_message.reply_text("Pack nomini tanlash bekor qilindi.")
    else:
        await update.effective_message.reply_text("Bekor qilinadigan jarayon yo'q.")


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id):
        return
    total = len(get_user_ids())
    await update.effective_message.reply_text(
        "Admin panel\n\n"
        f"Foydalanuvchilar: {total}\n\n"
        "Barcha userlarga xabar: /broadcast\n"
        "Bitta userga xabar: /sendto USER_ID\n"
        "Bekor qilish: /cancel"
    )


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id):
        return
    context.user_data["admin_message_mode"] = "broadcast"
    await update.effective_message.reply_text(
        "Barcha foydalanuvchilarga yuboriladigan xabarni yozing.\n"
        "Bekor qilish: /cancel"
    )


async def sendto_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id):
        return
    if not context.args:
        await update.effective_message.reply_text(
            "Foydalanish: /sendto USER_ID\nMasalan: /sendto 123456789"
        )
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("USER_ID raqam bo'lishi kerak.")
        return
    context.user_data["admin_message_mode"] = "single"
    context.user_data["admin_target_id"] = target_id
    await update.effective_message.reply_text(
        f"{target_id} foydalanuvchiga yuboriladigan xabarni yozing."
    )


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.text:
        return

    # Admin message workflow
    admin_mode = context.user_data.get("admin_message_mode")
    if admin_mode and is_admin(user.id):
        text = message.text
        if admin_mode == "single":
            target_id = context.user_data.get("admin_target_id")
            try:
                await context.bot.send_message(chat_id=target_id, text=text)
                await message.reply_text(f"Xabar {target_id} ga yuborildi.")
            except TelegramError as exc:
                await message.reply_text(f"Xabar yuborilmadi: {exc}")
        elif admin_mode == "broadcast":
            user_ids = get_user_ids()
            sent = 0
            failed = 0
            for target_id in user_ids:
                try:
                    await context.bot.send_message(chat_id=target_id, text=text)
                    sent += 1
                    await asyncio.sleep(0.04)
                except TelegramError:
                    failed += 1
            await message.reply_text(
                f"Tarqatish yakunlandi.\nYuborildi: {sent}\nYuborilmadi: {failed}"
            )
        context.user_data.pop("admin_message_mode", None)
        context.user_data.pop("admin_target_id", None)
        return

    # Pack title workflow
    pending = pending_pack_titles.get(user.id)
    if not pending:
        return

    title = " ".join(message.text.strip().split())
    if not title:
        await message.reply_text("Pack nomi bo'sh bo'lmasin. Qayta yuboring.")
        return
    if len(title) > MAX_CUSTOM_TITLE_LENGTH:
        await message.reply_text(
            f"Nom juda uzun. Ko'pi bilan {MAX_CUSTOM_TITLE_LENGTH} ta belgi yuboring."
        )
        return

    file_path = pending["file_path"]
    sticker_format = pending["sticker_format"]
    try:
        pack_name = await add_to_pack(
            context.bot, user.id, file_path, sticker_format, custom_title=title
        )
        pending_pack_titles.pop(user.id, None)
        remove_file(file_path)
        await message.reply_text(
            f"Pack yaratildi!\n"
            f"Nomi: {make_pack_title(title)}\n"
            f"https://t.me/addstickers/{pack_name}"
        )
    except TelegramError:
        logger.exception("Could not create named sticker pack")
        await message.reply_text(
            "Pack yaratishda Telegram xatosi yuz berdi. Boshqa nom yuborib ko'ring."
        )
    except Exception:
        logger.exception("Named pack creation failed")
        await message.reply_text("Pack yaratilmadi. Qayta urinib ko'ring.")


def pick_media(message):
    if message.animation:
        return message.animation, "video"
    if message.video:
        return message.video, "video"
    if message.video_note:
        return message.video_note, "video"
    if message.photo:
        return message.photo[-1], "photo"
    doc = message.document
    if doc and doc.mime_type:
        if doc.mime_type.startswith("video/") or doc.mime_type == "image/gif":
            return doc, "video"
        if doc.mime_type.startswith("image/"):
            return doc, "photo"
    return None, None


def background_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Yashil fon", callback_data="bg:green"),
            InlineKeyboardButton("Oq fon", callback_data="bg:white"),
            InlineKeyboardButton("Qora fon", callback_data="bg:black"),
        ],
        [InlineKeyboardButton("Bekor qilish", callback_data="bg:cancel")],
    ])


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    register_user(user)

    if user.id in pending_pack_titles:
        await message.reply_text(
            "Avval oldingi stiker paketi uchun nom yuboring yoki /cancel yozing."
        )
        return

    media, kind = pick_media(message)
    if not media:
        await message.reply_text("Video, GIF yoki rasm yuboring.")
        return
    size = getattr(media, "file_size", 0) or 0
    if size > MAX_FILE_SIZE:
        await message.reply_text(f"Fayl juda katta (maks. {MAX_FILE_MB} MB).")
        return
    if size > 20 * 1024 * 1024:
        await message.reply_text("Telegram bot orqali 20 MB dan katta faylni yuklab bo'lmaydi.")
        return

    async with get_user_lock(user.id):
        ok, remaining = consume_sticker(user.id)
        if not ok:
            await message.reply_text("Bugungi limit tugadi. Ertaga qayta urinib ko'ring.")
            return
        cleanup_session(user.id)
        status = await message.reply_text("⏳ Tayyorlanmoqda...")
        src = TEMP_DIR / f"{uuid.uuid4().hex}_in"
        dst = TEMP_DIR / f"{uuid.uuid4().hex}.{ 'webm' if kind == 'video' else 'webp' }"
        keep_files = False
        try:
            tg_file = await media.get_file()
            await tg_file.download_to_drive(custom_path=str(src))
            if kind == "video":
                caption = (message.caption or "").lower()
                if "green" in caption or "yashil" in caption:
                    await asyncio.to_thread(convert_to_webm, str(src), str(dst), True)
                    sticker_format = "video"
                else:
                    user_sessions[user.id] = {
                        "input": str(src), "output": str(dst),
                        "remaining": remaining, "format": "video",
                    }
                    keep_files = True
                    await status.edit_text(
                        "Videoning fon rangini tanlang:",
                        reply_markup=background_keyboard(),
                    )
                    return
            else:
                await asyncio.to_thread(convert_to_webp, str(src), str(dst))
                sticker_format = "static"

            with open(dst, "rb") as f:
                await message.reply_sticker(sticker=f)
            try:
                result_text = await deliver_sticker_to_pack(
                    message, context.bot, user.id, str(dst), sticker_format, context
                )
                if result_text is None:
                    keep_files = True
                    # Keep the first sticker file until the user submits the pack title.
                    pending_pack_titles[user.id]["file_path"] = str(dst)
                else:
                    if remaining is not None:
                        result_text += f"\nQolgan limit: {remaining}"
                    await status.edit_text(result_text)
            except TelegramError:
                logger.exception("Sticker pack error")
                await status.edit_text("Stiker tayyor, lekin paketga qo'shilmadi.")
            if remaining is not None and result_text is not None:
                pass
        except Exception:
            logger.exception("Media conversion failed")
            rollback_sticker(user.id)
            await status.edit_text("Xatolik yuz berdi. Limit qaytarildi, qayta urinib ko'ring.")
        finally:
            if not keep_files:
                remove_file(src)
                remove_file(dst)
            elif user.id in pending_pack_titles:
                # Keep the converted sticker, but remove the downloaded source.
                remove_file(src)


async def background_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    if not user:
        return
    session = user_sessions.get(user.id)
    if not session:
        await query.edit_message_text("Sessiya tugagan. Videoni qayta yuboring.")
        return
    mode = query.data.split(":", 1)[1]
    if mode == "cancel":
        async with get_user_lock(user.id):
            cleanup_session(user.id)
            rollback_sticker(user.id)
        await query.edit_message_text("Jarayon bekor qilindi. Limit qaytarildi.")
        return
    if mode not in ("green", "white", "black"):
        await query.edit_message_text("Noto'g'ri tanlov.")
        return

    async with get_user_lock(user.id):
        session = user_sessions.get(user.id)
        if not session:
            await query.edit_message_text("Sessiya tugagan. Videoni qayta yuboring.")
            return
        try:
            await query.edit_message_text("⏳ Video stiker tayyorlanmoqda...")
            await asyncio.to_thread(
                convert_to_webm, session["input"], session["output"], False, mode
            )
            dst = session["output"]
            if not os.path.exists(dst):
                raise RuntimeError("Stiker fayli yaratilmadi")
            if os.path.getsize(dst) > VIDEO_LIMIT_BYTES:
                raise RuntimeError("Stiker hajmi 256 KB dan katta")
            with open(dst, "rb") as f:
                await query.message.reply_sticker(sticker=f)
            try:
                result_text = await deliver_sticker_to_pack(
                    query.message, context.bot, user.id, dst, "video", context
                )
                if result_text is None:
                    # Transfer ownership of the output file to the pending title flow.
                    pending_pack_titles[user.id]["file_path"] = dst
                    user_sessions.pop(user.id, None)
                    await query.edit_message_text("Pack nomini yuborishingizni kutyapman.")
                    return
                remaining = session.get("remaining")
                if remaining is not None:
                    result_text += f"\nQolgan limit: {remaining}"
                await query.edit_message_text(result_text)
            except TelegramError:
                logger.exception("Sticker pack error")
                await query.edit_message_text("Stiker tayyor, lekin paketga qo'shilmadi.")
        except Exception:
            logger.exception("Background conversion failed")
            rollback_sticker(user.id)
            await query.edit_message_text(
                "Xatolik yuz berdi. Limit qaytarildi. Videoni qayta yuboring."
            )
        finally:
            # If title selection is pending, its file must remain available.
            if user.id not in pending_pack_titles:
                cleanup_session(user.id)


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled error", exc_info=context.error)


def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN o'rnatilmagan")
    start_health_server()
    ensure_ffmpeg()
    init_db()
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("limit", limit_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("sendto", sendto_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    media_filter = (
        filters.VIDEO | filters.ANIMATION | filters.VIDEO_NOTE |
        filters.PHOTO | filters.Document.VIDEO | filters.Document.IMAGE
    )
    app.add_handler(MessageHandler(media_filter, handle_media))
    app.add_handler(CallbackQueryHandler(background_callback, pattern=r"^bg:"))
    app.add_error_handler(on_error)
    logger.info("Sticker Studio bot ishga tushdi")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
