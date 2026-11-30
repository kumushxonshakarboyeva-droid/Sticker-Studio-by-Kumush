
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

from telegram import (
    Update,
    InputSticker,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)


# ============================================================
# CONFIG
# ============================================================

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


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)

logger = logging.getLogger("Vid2StickerBot")


# ============================================================
# RENDER HEALTH SERVER
# ============================================================

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Sticker Studio bot is running")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))

    server = ThreadingHTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    )

    thread = Thread(
        target=server.serve_forever,
        daemon=True
    )
    thread.start()

    logger.info("Render health server listening on port %s", port)


# ============================================================
# USER SESSIONS
# ============================================================

user_sessions = {}
session_locks = {}


def get_user_lock(user_id):
    if user_id not in session_locks:
        session_locks[user_id] = asyncio.Lock()

    return session_locks[user_id]


# ============================================================
# DATABASE
# ============================================================

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()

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

    conn.commit()
    conn.close()

    logger.info("Database initialized")


# ============================================================
# HELPERS
# ============================================================

def today():
    return datetime.utcnow().date().isoformat()


def is_admin(user_id):
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def register_user(user):
    if not user:
        return

    now = datetime.utcnow().isoformat()
    conn = get_db()

    conn.execute("""
        INSERT INTO users (
            user_id, username, first_name, last_name,
            created_at, last_seen
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET
            username = excluded.username,
            first_name = excluded.first_name,
            last_name = excluded.last_name,
            last_seen = excluded.last_seen
    """, (
        user.id,
        user.username,
        user.first_name,
        user.last_name,
        now,
        now
    ))

    conn.commit()
    conn.close()


# ============================================================
# LIMIT SYSTEM
# ============================================================

def get_today_usage(user_id):
    if is_admin(user_id):
        return 0

    conn = get_db()

    row = conn.execute("""
        SELECT sticker_count
        FROM daily_usage
        WHERE user_id = ?
        AND usage_date = ?
    """, (user_id, today())).fetchone()

    conn.close()

    return row["sticker_count"] if row else 0


def consume_sticker(user_id):
    if is_admin(user_id):
        return True, None

    conn = get_db()

    try:
        conn.execute("BEGIN IMMEDIATE")

        current_date = today()

        row = conn.execute("""
            SELECT sticker_count
            FROM daily_usage
            WHERE user_id = ?
            AND usage_date = ?
        """, (user_id, current_date)).fetchone()

        used = row["sticker_count"] if row else 0

        if used >= DAILY_STICKER_LIMIT:
            conn.rollback()
            return False, 0

        if row:
            conn.execute("""
                UPDATE daily_usage
                SET sticker_count = sticker_count + 1
                WHERE user_id = ?
                AND usage_date = ?
            """, (user_id, current_date))
        else:
            conn.execute("""
                INSERT INTO daily_usage (
                    user_id, usage_date, sticker_count
                )
                VALUES (?, ?, 1)
            """, (user_id, current_date))

        conn.commit()

        return True, DAILY_STICKER_LIMIT - used - 1

    except Exception:
        conn.rollback()
        logger.exception("Limit error")
        raise

    finally:
        conn.close()


def rollback_sticker(user_id):
    if is_admin(user_id):
        return

    conn = get_db()

    conn.execute("""
        UPDATE daily_usage
        SET sticker_count =
            CASE
                WHEN sticker_count > 0
                THEN sticker_count - 1
                ELSE 0
            END
        WHERE user_id = ?
        AND usage_date = ?
    """, (user_id, today()))

    conn.commit()
    conn.close()


# ============================================================
# FILE CLEANUP
# ============================================================

def remove_file(path):
    if not path:
        return

    try:
        p = Path(path)

        if p.exists():
            p.unlink()

    except Exception:
        logger.exception("Cannot remove file: %s", path)


def cleanup_session(user_id):
    session = user_sessions.pop(user_id, None)

    if not session:
        return

    remove_file(session.get("input"))
    remove_file(session.get("output"))


# ============================================================
# FFMPEG
# ============================================================

def ensure_ffmpeg():
    ffmpeg = shutil.which("ffmpeg")

    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg topilmadi. Dockerfile orqali o'rnatilishi kerak."
        )

    result = subprocess.run(
        [ffmpeg, "-version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )

    if result.returncode != 0:
        raise RuntimeError("FFmpeg ishlamayapti.")

    logger.info("FFmpeg found: %s", ffmpeg)


def run_ffmpeg(command):
    logger.info("Running FFmpeg")

    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )

    if result.returncode != 0:
        logger.error("FFmpeg error: %s", result.stderr[-1500:])
        raise RuntimeError("FFmpeg xatosi")


# ============================================================
# VIDEO CONVERTER
# ============================================================

def convert_to_webm(src, dst, green=False, key_color=None):
    colors = {
        "green": "0x00FF00",
        "white": "0xFFFFFF",
        "black": "0x000000",
    }

    if green:
        key_color = "green"

    vf = "fps=30"

    if key_color in colors:
        vf += f",chromakey={colors[key_color]}:0.3:0.1"

    vf += (
        ",scale=512:512:force_original_aspect_ratio=decrease"
        ",pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black@0"
        ",format=yuva420p"
    )

    for bitrate in ("450K", "300K", "200K", "120K", "70K"):
        command = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-t", "3",
            "-vf", vf,
            "-c:v", "libvpx-vp9",
            "-pix_fmt", "yuva420p",
            "-b:v", bitrate,
            "-an",
            "-auto-alt-ref", "0",
            str(dst)
        ]

        run_ffmpeg(command)

        if os.path.exists(dst):
            if os.path.getsize(dst) <= VIDEO_LIMIT_BYTES:
                return

    raise RuntimeError("WEBM hajmi 256 KB dan katta")


# ============================================================
# PHOTO CONVERTER
# ============================================================

def convert_to_webp(src, dst):
    for quality in ("90", "75", "55", "35"):
        command = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-frames:v", "1",
            "-vf",
            "scale=512:512:force_original_aspect_ratio=decrease",
            "-c:v", "libwebp",
            "-quality", quality,
            str(dst)
        ]

        run_ffmpeg(command)

        if os.path.exists(dst):
            if os.path.getsize(dst) <= PHOTO_LIMIT_BYTES:
                return

    raise RuntimeError("WEBP hajmi 512 KB dan katta")


# ============================================================
# STICKER PACKS
# ============================================================

def get_pack(user_id, sticker_format):
    conn = get_db()

    row = conn.execute("""
        SELECT pack_name, pack_title
        FROM packs
        WHERE user_id = ?
        AND sticker_format = ?
        ORDER BY id DESC
        LIMIT 1
    """, (user_id, sticker_format)).fetchone()

    conn.close()

    return row


def save_pack(user_id, pack_name, pack_title, sticker_format):
    conn = get_db()

    conn.execute("""
        INSERT OR IGNORE INTO packs (
            user_id, pack_name, pack_title,
            sticker_format, created_at
        )
        VALUES (?, ?, ?, ?, ?)
    """, (
        user_id,
        pack_name,
        pack_title,
        sticker_format,
        datetime.utcnow().isoformat()
    ))

    conn.commit()
    conn.close()


async def add_to_pack(bot, user_id, file_path, sticker_format):
    input_sticker = InputSticker(
        sticker=Path(file_path).read_bytes(),
        emoji_list=["😀"],
        format=sticker_format
    )

    pack = get_pack(user_id, sticker_format)

    if pack:
        await bot.add_sticker_to_set(
            user_id=user_id,
            name=pack["pack_name"],
            sticker=input_sticker
        )

        return pack["pack_name"]

    me = await bot.get_me()

    pack_name = (
        f"s{user_id}_{uuid.uuid4().hex[:6]}_by_{me.username}"
    )

    pack_title = "Sticker Studio"

    await bot.create_new_sticker_set(
        user_id=user_id,
        name=pack_name,
        title=pack_title,
        stickers=[input_sticker]
    )

    save_pack(user_id, pack_name, pack_title, sticker_format)

    return pack_name


# ============================================================
# COMMANDS
# ============================================================

START_TEXT = (
    "Salom! 👋\n\n"
    "Menga video, GIF yoki rasm yuboring — stikerga aylantiraman.\n\n"
    f"Kunlik limit: {DAILY_STICKER_LIMIT} ta stiker.\n"
    "Video uchun fon turini tanlashingiz mumkin.\n"
    "Yashil fonni avtomatik tanlash uchun izohga «green» deb yozing."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_user(update.effective_user)
    await update.message.reply_text(START_TEXT)


async def limit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    if is_admin(user_id):
        await update.message.reply_text("Siz adminsiz — limit yo'q.")
        return

    used = get_today_usage(user_id)

    await update.message.reply_text(
        f"Bugun: {used}/{DAILY_STICKER_LIMIT}"
    )


# ============================================================
# MEDIA DETECTION
# ============================================================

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
        if (
            doc.mime_type.startswith("video/")
            or doc.mime_type == "image/gif"
        ):
            return doc, "video"

        if doc.mime_type.startswith("image/"):
            return doc, "photo"

    return None, None


# ============================================================
# BACKGROUND MENU
# ============================================================

def background_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Yashil fon",
                callback_data="bg:green"
            ),
            InlineKeyboardButton(
                "Oq fon",
                callback_data="bg:white"
            ),
            InlineKeyboardButton(
                "Qora fon",
                callback_data="bg:black"
            )
        ],
        [
            InlineKeyboardButton(
                "Bekor qilish",
                callback_data="bg:cancel"
            )
        ]
    ])


# ============================================================
# MEDIA HANDLER
# ============================================================

async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user = update.effective_user

    if not message or not user:
        return

    register_user(user)

    media, kind = pick_media(message)

    if not media:
        await message.reply_text("Video, GIF yoki rasm yuboring.")
        return

    size = getattr(media, "file_size", 0) or 0

    if size > MAX_FILE_SIZE:
        await message.reply_text(
            f"Fayl juda katta (maks. {MAX_FILE_MB} MB)."
        )
        return

    if size > 20 * 1024 * 1024:
        await message.reply_text(
            "Telegram bot orqali 20 MB dan katta faylni "
            "yuklab olishga ruxsat berilmaydi."
        )
        return

    async with get_user_lock(user.id):
        ok, remaining = consume_sticker(user.id)

        if not ok:
            await message.reply_text(
                "Bugungi limit tugadi. Ertaga qayta urinib ko'ring."
            )
            return

        cleanup_session(user.id)

        status = await message.reply_text("⏳ Tayyorlanmoqda...")

        src = TEMP_DIR / f"{uuid.uuid4().hex}_in"
        dst = TEMP_DIR / (
            f"{uuid.uuid4().hex}."
            + ("webm" if kind == "video" else "webp")
        )

        keep_files = False

        try:
            tg_file = await media.get_file()
            await tg_file.download_to_drive(custom_path=src)

            if kind == "video":
                caption = (message.caption or "").lower()

                if "green" in caption or "yashil" in caption:
                    await asyncio.to_thread(
                        convert_to_webm,
                        str(src),
                        str(dst),
                        True
                    )

                    sticker_format = "video"

                else:
                    user_sessions[user.id] = {
                        "input": str(src),
                        "output": str(dst),
                        "remaining": remaining,
                        "format": "video",
                        "date": today()
                    }

                    keep_files = True

                    await status.edit_text(
                        "Videoning fon rangini tanlang:",
                        reply_markup=background_keyboard()
                    )

                    return

            else:
                await asyncio.to_thread(
                    convert_to_webp,
                    str(src),
                    str(dst)
                )

                sticker_format = "static"

            with open(dst, "rb") as f:
                await message.reply_sticker(sticker=f)

            try:
                pack_name = await add_to_pack(
                    context.bot,
                    user.id,
                    str(dst),
                    sticker_format
                )

                text = (
                    "✅ Tayyor!\n"
                    f"Paket: https://t.me/addstickers/{pack_name}"
                )

            except TelegramError:
                logger.exception("Pack error")
                text = "✅ Stiker tayyor, lekin paketga qo'shilmadi."

            if remaining is not None:
                text += f"\nQolgan limit: {remaining}"

            await status.edit_text(text)

        except Exception:
            logger.exception("Convert error")
            rollback_sticker(user.id)

            await status.edit_text(
                "❌ Xatolik yuz berdi. Limit qaytarildi, qayta urinib ko'ring."
            )

        finally:
            if not keep_files:
                remove_file(src)
                remove_file(dst)


# ============================================================
# BACKGROUND CALLBACK
# ============================================================

async def background_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    user = update.effective_user

    await query.answer()

    if not user:
        return

    session = user_sessions.get(user.id)

    if not session:
        await query.edit_message_text(
            "Sessiya tugagan. Videoni qayta yuboring."
        )
        return

    mode = query.data.split(":", 1)[1]

    if mode == "cancel":
        async with get_user_lock(user.id):
            cleanup_session(user.id)
            rollback_sticker(user.id)

        await query.edit_message_text(
            "Jarayon bekor qilindi. Limit qaytarildi."
        )
        return

    if mode not in ("green", "white", "black"):
        await query.edit_message_text("Noto'g'ri tanlov.")
        return

    async with get_user_lock(user.id):
        session = user_sessions.get(user.id)

        if not session:
            await query.edit_message_text(
                "Sessiya tugagan. Videoni qayta yuboring."
            )
            return

        try:
            await query.edit_message_text(
                "⏳ Video qayta ishlanmoqda. Biroz kuting..."
            )

            src = session["input"]
            dst = session["output"]

            await asyncio.to_thread(
                convert_to_webm,
                src,
                dst,
                False,
                mode
            )

            if not os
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

from telegram import (
    Update,
    InputSticker,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)


# ============================================================
# CONFIG
# ============================================================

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


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)

logger = logging.getLogger("Vid2StickerBot")


# ============================================================
# RENDER HEALTH SERVER
# ============================================================

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Sticker Studio bot is running")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))

    server = ThreadingHTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    )

    thread = Thread(
        target=server.serve_forever,
        daemon=True
    )
    thread.start()

    logger.info("Render health server listening on port %s", port)


# ============================================================
# USER SESSIONS
# ============================================================

user_sessions = {}
session_locks = {}


def get_user_lock(user_id):
    if user_id not in session_locks:
        session_locks[user_id] = asyncio.Lock()

    return session_locks[user_id]


# ============================================================
# DATABASE
# ============================================================

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()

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

    conn.commit()
    conn.close()

    logger.info("Database initialized")


# ============================================================
# HELPERS
# ============================================================

def today():
    return datetime.utcnow().date().isoformat()


def is_admin(user_id):
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def register_user(user):
    if not user:
        return

    now = datetime.utcnow().isoformat()
    conn = get_db()

    conn.execute("""
        INSERT INTO users (
            user_id, username, first_name, last_name,
            created_at, last_seen
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET
            username = excluded.username,
            first_name = excluded.first_name,
            last_name = excluded.last_name,
            last_seen = excluded.last_seen
    """, (
        user.id,
        user.username,
        user.first_name,
        user.last_name,
        now,
        now
    ))

    conn.commit()
    conn.close()


# ============================================================
# LIMIT SYSTEM
# ============================================================

def get_today_usage(user_id):
    if is_admin(user_id):
        return 0

    conn = get_db()

    row = conn.execute("""
        SELECT sticker_count
        FROM daily_usage
        WHERE user_id = ?
        AND usage_date = ?
    """, (user_id, today())).fetchone()

    conn.close()

    return row["sticker_count"] if row else 0


def consume_sticker(user_id):
    if is_admin(user_id):
        return True, None

    conn = get_db()

    try:
        conn.execute("BEGIN IMMEDIATE")

        current_date = today()

        row = conn.execute("""
            SELECT sticker_count
            FROM daily_usage
            WHERE user_id = ?
            AND usage_date = ?
        """, (user_id, current_date)).fetchone()

        used = row["sticker_count"] if row else 0

        if used >= DAILY_STICKER_LIMIT:
            conn.rollback()
            return False, 0

        if row:
            conn.execute("""
                UPDATE daily_usage
                SET sticker_count = sticker_count + 1
                WHERE user_id = ?
                AND usage_date = ?
            """, (user_id, current_date))
        else:
            conn.execute("""
                INSERT INTO daily_usage (
                    user_id, usage_date, sticker_count
                )
                VALUES (?, ?, 1)
            """, (user_id, current_date))

        conn.commit()

        return True, DAILY_STICKER_LIMIT - used - 1

    except Exception:
        conn.rollback()
        logger.exception("Limit error")
        raise

    finally:
        conn.close()


def rollback_sticker(user_id):
    if is_admin(user_id):
        return

    conn = get_db()

    conn.execute("""
        UPDATE daily_usage
        SET sticker_count =
            CASE
                WHEN sticker_count > 0
                THEN sticker_count - 1
                ELSE 0
            END
        WHERE user_id = ?
        AND usage_date = ?
    """, (user_id, today()))

    conn.commit()
    conn.close()


# ============================================================
# FILE CLEANUP
# ============================================================

def remove_file(path):
    if not path:
        return

    try:
        p = Path(path)

        if p.exists():
            p.unlink()

    except Exception:
        logger.exception("Cannot remove file: %s", path)


def cleanup_session(user_id):
    session = user_sessions.pop(user_id, None)

    if not session:
        return

    remove_file(session.get("input"))
    remove_file(session.get("output"))


# ============================================================
# FFMPEG
# ============================================================

def ensure_ffmpeg():
    ffmpeg = shutil.which("ffmpeg")

    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg topilmadi. Dockerfile orqali o'rnatilishi kerak."
        )

    result = subprocess.run(
        [ffmpeg, "-version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )

    if result.returncode != 0:
        raise RuntimeError("FFmpeg ishlamayapti.")

    logger.info("FFmpeg found: %s", ffmpeg)


def run_ffmpeg(command):
    logger.info("Running FFmpeg")

    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )

    if result.returncode != 0:
        logger.error("FFmpeg error: %s", result.stderr[-1500:])
        raise RuntimeError("FFmpeg xatosi")


# ============================================================
# VIDEO CONVERTER
# ============================================================

def convert_to_webm(src, dst, green=False, key_color=None):
    colors = {
        "green": "0x00FF00",
        "white": "0xFFFFFF",
        "black": "0x000000",
    }

    if green:
        key_color = "green"

    vf = "fps=30"

    if key_color in colors:
        vf += f",chromakey={colors[key_color]}:0.3:0.1"

    vf += (
        ",scale=512:512:force_original_aspect_ratio=decrease"
        ",pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black@0"
        ",format=yuva420p"
    )

    for bitrate in ("450K", "300K", "200K", "120K", "70K"):
        command = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-t", "3",
            "-vf", vf,
            "-c:v", "libvpx-vp9",
            "-pix_fmt", "yuva420p",
            "-b:v", bitrate,
            "-an",
            "-auto-alt-ref", "0",
            str(dst)
        ]

        run_ffmpeg(command)

        if os.path.exists(dst):
            if os.path.getsize(dst) <= VIDEO_LIMIT_BYTES:
                return

    raise RuntimeError("WEBM hajmi 256 KB dan katta")


# ============================================================
# PHOTO CONVERTER
# ============================================================

def convert_to_webp(src, dst):
    for quality in ("90", "75", "55", "35"):
        command = [
            "ffmpeg", "-y",
            "-i", str(src),
            "-frames:v", "1",
            "-vf",
            "scale=512:512:force_original_aspect_ratio=decrease",
            "-c:v", "libwebp",
            "-quality", quality,
            str(dst)
        ]

        run_ffmpeg(command)

        if os.path.exists(dst):
            if os.path.getsize(dst) <= PHOTO_LIMIT_BYTES:
                return

    raise RuntimeError("WEBP hajmi 512 KB dan katta")


# ============================================================
# STICKER PACKS
# ============================================================

def get_pack(user_id, sticker_format):
    conn = get_db()

    row = conn.execute("""
        SELECT pack_name, pack_title
        FROM packs
        WHERE user_id = ?
        AND sticker_format = ?
        ORDER BY id DESC
        LIMIT 1
    """, (user_id, sticker_format)).fetchone()

    conn.close()

    return row


def save_pack(user_id, pack_name, pack_title, sticker_format):
    conn = get_db()

    conn.execute("""
        INSERT OR IGNORE INTO packs (
            user_id, pack_name, pack_title,
            sticker_format, created_at
        )
        VALUES (?, ?, ?, ?, ?)
    """, (
        user_id,
        pack_name,
        pack_title,
        sticker_format,
        datetime.utcnow().isoformat()
    ))

    conn.commit()
    conn.close()


async def add_to_pack(bot, user_id, file_path, sticker_format):
    input_sticker = InputSticker(
        sticker=Path(file_path).read_bytes(),
        emoji_list=["😀"],
        format=sticker_format
    )

    pack = get_pack(user_id, sticker_format)

    if pack:
        await bot.add_sticker_to_set(
            user_id=user_id,
            name=pack["pack_name"],
            sticker=input_sticker
        )

        return pack["pack_name"]

    me = await bot.get_me()

    pack_name = (
        f"s{user_id}_{uuid.uuid4().hex[:6]}_by_{me.username}"
    )

    pack_title = "Sticker Studio"

    await bot.create_new_sticker_set(
        user_id=user_id,
        name=pack_name,
        title=pack_title,
        stickers=[input_sticker]
    )

    save_pack(user_id, pack_name, pack_title, sticker_format)

    return pack_name


# ============================================================
# COMMANDS
# ============================================================

START_TEXT = (
    "Salom! 👋\n\n"
    "Menga video, GIF yoki rasm yuboring — stikerga aylantiraman.\n\n"
    f"Kunlik limit: {DAILY_STICKER_LIMIT} ta stiker.\n"
    "Video uchun fon turini tanlashingiz mumkin.\n"
    "Yashil fonni avtomatik tanlash uchun izohga «green» deb yozing."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_user(update.effective_user)
    await update.message.reply_text(START_TEXT)


async def limit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    if is_admin(user_id):
        await update.message.reply_text("Siz adminsiz — limit yo'q.")
        return

    used = get_today_usage(user_id)

    await update.message.reply_text(
        f"Bugun: {used}/{DAILY_STICKER_LIMIT}"
    )


# ============================================================
# MEDIA DETECTION
# ============================================================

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
        if (
            doc.mime_type.startswith("video/")
            or doc.mime_type == "image/gif"
        ):
            return doc, "video"

        if doc.mime_type.startswith("image/"):
            return doc, "photo"

    return None, None


# ============================================================
# BACKGROUND MENU
# ============================================================

def background_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Yashil fon",
                callback_data="bg:green"
            ),
            InlineKeyboardButton(
                "Oq fon",
                callback_data="bg:white"
            ),
            InlineKeyboardButton(
                "Qora fon",
                callback_data="bg:black"
            )
        ],
        [
            InlineKeyboardButton(
                "Bekor qilish",
                callback_data="bg:cancel"
            )
        ]
    ])


# ============================================================
# MEDIA HANDLER
# ============================================================

async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user = update.effective_user

    if not message or not user:
        return

    register_user(user)

    media, kind = pick_media(message)

    if not media:
        await message.reply_text("Video, GIF yoki rasm yuboring.")
        return

    size = getattr(media, "file_size", 0) or 0

    if size > MAX_FILE_SIZE:
        await message.reply_text(
            f"Fayl juda katta (maks. {MAX_FILE_MB} MB)."
        )
        return

    if size > 20 * 1024 * 1024:
        await message.reply_text(
            "Telegram bot orqali 20 MB dan katta faylni "
            "yuklab olishga ruxsat berilmaydi."
        )
        return

    async with get_user_lock(user.id):
        ok, remaining = consume_sticker(user.id)

        if not ok:
            await message.reply_text(
                "Bugungi limit tugadi. Ertaga qayta urinib ko'ring."
            )
            return

        cleanup_session(user.id)

        status = await message.reply_text("⏳ Tayyorlanmoqda...")

        src = TEMP_DIR / f"{uuid.uuid4().hex}_in"
        dst = TEMP_DIR / (
            f"{uuid.uuid4().hex}."
            + ("webm" if kind == "video" else "webp")
        )

        keep_files = False

        try:
            tg_file = await media.get_file()
            await tg_file.download_to_drive(custom_path=src)

            if kind == "video":
                caption = (message.caption or "").lower()

                if "green" in caption or "yashil" in caption:
                    await asyncio.to_thread(
                        convert_to_webm,
                        str(src),
                        str(dst),
                        True
                    )

                    sticker_format = "video"

                else:
                    user_sessions[user.id] = {
                        "input": str(src),
                        "output": str(dst),
                        "remaining": remaining,
                        "format": "video",
                        "date": today()
                    }

                    keep_files = True

                    await status.edit_text(
                        "Videoning fon rangini tanlang:",
                        reply_markup=background_keyboard()
                    )

                    return

            else:
                await asyncio.to_thread(
                    convert_to_webp,
                    str(src),
                    str(dst)
                )

                sticker_format = "static"

            with open(dst, "rb") as f:
                await message.reply_sticker(sticker=f)

            try:
                pack_name = await add_to_pack(
                    context.bot,
                    user.id,
                    str(dst),
                    sticker_format
                )

                text = (
                    "✅ Tayyor!\n"
                    f"Paket: https://t.me/addstickers/{pack_name}"
                )

            except TelegramError:
                logger.exception("Pack error")
                text = "✅ Stiker tayyor, lekin paketga qo'shilmadi."

            if remaining is not None:
                text += f"\nQolgan limit: {remaining}"

            await status.edit_text(text)

        except Exception:
            logger.exception("Convert error")
            rollback_sticker(user.id)

            await status.edit_text(
                "❌ Xatolik yuz berdi. Limit qaytarildi, qayta urinib ko'ring."
            )

        finally:
            if not keep_files:
                remove_file(src)
                remove_file(dst)


# ============================================================
# BACKGROUND CALLBACK
# ============================================================

async def background_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    user = update.effective_user

    await query.answer()

    if not user:
        return

    session = user_sessions.get(user.id)

    if not session:
        await query.edit_message_text(
            "Sessiya tugagan. Videoni qayta yuboring."
        )
        return

    mode = query.data.split(":", 1)[1]

    if mode == "cancel":
        async with get_user_lock(user.id):
            cleanup_session(user.id)
            rollback_sticker(user.id)

        await query.edit_message_text(
            "Jarayon bekor qilindi. Limit qaytarildi."
        )
        return

    if mode not in ("green", "white", "black"):
        await query.edit_message_text("Noto'g'ri tanlov.")
        return

    async with get_user_lock(user.id):
        session = user_sessions.get(user.id)

        if not session:
            await query.edit_message_text(
                "Sessiya tugagan. Videoni qayta yuboring."
            )
            return

        try:
            await query.edit_message_text(
                "⏳ Video qayta ishlanmoqda. Biroz kuting..."
            )

            src = session["input"]
            dst = session["output"]

            await asyncio.to_thread(
                convert_to_webm,
                src,
                dst,
                False,
                mode
            )

            if not os
