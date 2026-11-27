
import logging
import os

from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
)

from main import (
    TOKEN,
    init_db,
    ensure_ffmpeg,
    start,
    limit_cmd,
    handle_media,
    on_error,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN o'rnatilmagan")

    public_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not public_url:
        raise RuntimeError("Render URL topilmadi")

    port = int(os.getenv("PORT", "10000"))

    webhook_path = os.getenv("WEBHOOK_PATH", "sticker-webhook")
    webhook_secret = os.getenv("WEBHOOK_SECRET")

    ensure_ffmpeg()
    init_db()

    app = ApplicationBuilder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("limit", limit_cmd))

    media_filter = (
        filters.VIDEO
        | filters.ANIMATION
        | filters.VIDEO_NOTE
        | filters.PHOTO
        | filters.Document.VIDEO
        | filters.Document.IMAGE
    )

    app.add_handler(
        MessageHandler(media_filter, handle_media)
    )

    app.add_error_handler(on_error)

    logger.info("Sticker Studio webhook ishga tushmoqda")

    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path=webhook_path,
        webhook_url=f"{public_url}/{webhook_path}",
        secret_token=webhook_secret,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
