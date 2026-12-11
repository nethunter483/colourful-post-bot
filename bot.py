import asyncio
import hashlib
import html
import inspect
import logging
import os
import warnings
from urllib.parse import urlparse

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

warnings.filterwarnings("ignore", category=PTBUserWarning)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Conversation states
(
    WAITING_VIDEOS,
    WAITING_BUTTON_TEXT,
    WAITING_BUTTON_LINK,
    WAITING_BUTTON_COLOR,
    WAITING_MORE_OR_FINISH,
) = range(5)

MAX_BUTTONS = 3

COLOR_LABELS = {
    "danger": "Red 🔴",
    "primary": "Blue 🔵",
    "success": "Green 🟢",
}

_BTN_HAS_STYLE = "style" in inspect.signature(InlineKeyboardButton.__init__).parameters


def make_colored_button(
    text: str,
    url: str | None = None,
    callback_data: str | None = None,
    style: str | None = None,
) -> InlineKeyboardButton:
    """Create an InlineKeyboardButton with Telegram Bot API color style."""
    kwargs: dict = {"text": text}
    if url is not None:
        kwargs["url"] = url
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if style is not None:
        if _BTN_HAS_STYLE:
            kwargs["style"] = style
        else:
            kwargs["api_kwargs"] = {"style": style}
    return InlineKeyboardButton(**kwargs)


def normalize_url(raw_url: str) -> str | None:
    url = raw_url.strip()
    if not url or " " in url:
        return None
    if url.startswith("tg://"):
        return url if len(url) > 5 else None
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme in ("http", "https") and "." in parsed.netloc:
        return url
    return None


def get_allowed_admins() -> set[int]:
    raw = os.environ.get("ADMIN_ID", "").strip()
    if not raw:
        return set()
    admins = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            admins.add(int(part))
    return admins


def is_authorized(user_id: int | None) -> bool:
    admins = get_allowed_admins()
    if not admins:
        return True
    return user_id in admins


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    await update.message.reply_text(
        "👋 Welcome!\n\n"
        "Commands:\n"
        "• /post - Videos aur colourful buttons ke sath post banaye\n"
        "• /cancel - Current process cancel kare\n"
        "• /myid - Apna Telegram User ID dekhe"
    )
    return ConversationHandler.END


async def myid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    await update.message.reply_text(
        f"🆔 Aapka User ID hai: <code>{update.effective_user.id}</code>",
        parse_mode="HTML",
    )


async def start_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END

    user = update.effective_user
    if not is_authorized(user.id if user else None):
        await update.message.reply_text("⛔ Aapko is bot ko use karne ki permission nahi hai.")
        return ConversationHandler.END

    context.user_data.clear()
    context.user_data["videos"] = []
    context.user_data["buttons"] = []

    await update.message.reply_text(
        "📹 <b>Send all videos</b>\n\n"
        "Saare videos ek-ek karke ya ek sath bhej do.\n"
        "Jab sab videos bhej do, tab /done likho.\n"
        "(Cancel karne ke liye /cancel)",
        parse_mode="HTML",
    )
    return WAITING_VIDEOS


async def receive_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    if not msg:
        return WAITING_VIDEOS

    videos = context.user_data.setdefault("videos", [])

    if msg.video:
        media_type = "video"
        file_id = msg.video.file_id
    elif msg.document:
        media_type = "document"
        file_id = msg.document.file_id
    else:
        return WAITING_VIDEOS

    videos.append(
        {
            "type": media_type,
            "file_id": file_id,
            "caption": msg.caption,
            "caption_entities": list(msg.caption_entities) if msg.caption_entities else None,
        }
    )

    if msg.media_group_id:
        if context.user_data.get("last_media_group_id") != msg.media_group_id:
            context.user_data["last_media_group_id"] = msg.media_group_id
            await msg.reply_text(
                "📥 Album videos receive ho rahe hain...\n"
                "Sab videos send hone ke baad /done likho."
            )
    else:
        await msg.reply_text(
            f"✅ Video #{len(videos)} add ho gaya!\n"
            "Aur videos bhejo ya complete hone par /done likho."
        )
    return WAITING_VIDEOS


async def prompt_send_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return WAITING_VIDEOS
    await update.message.reply_text(
        "📹 Please sirf videos bhejo, ya complete hone par /done likho."
    )
    return WAITING_VIDEOS


async def done_videos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return WAITING_VIDEOS

    videos = context.user_data.get("videos", [])
    if not videos:
        await update.message.reply_text(
            "❌ Abhi tak koi video nahi bheja hai!\n"
            "Pehle kam se kam 1 video bhejo (ya /cancel karo)."
        )
        return WAITING_VIDEOS

    await update.message.reply_text(
        f"✅ Total <b>{len(videos)}</b> video(s) save ho gayi hain!\n\n"
        f"Ab button add karte hain (Max {MAX_BUTTONS} buttons).\n"
        "👉 <b>Button 1</b> ka text bhejo (Send button text):",
        parse_mode="HTML",
    )
    return WAITING_BUTTON_TEXT


async def receive_button_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return WAITING_BUTTON_TEXT

    text = (update.message.text or "").strip()
    if not text:
        await update.message.reply_text("❌ Please button ke liye valid text bhejo:")
        return WAITING_BUTTON_TEXT

    context.user_data["current_btn_text"] = text
    await update.message.reply_text(
        f"👍 Button text: <b>{html.escape(text)}</b>\n\n"
        "👉 Ab is button ka link (URL) bhejo (jaise <code>https://t.me/yourchannel</code>):",
        parse_mode="HTML",
    )
    return WAITING_BUTTON_LINK


async def receive_button_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return WAITING_BUTTON_LINK

    raw_url = update.message.text or ""
    valid_url = normalize_url(raw_url)
    if not valid_url:
        await update.message.reply_text(
            "❌ Ye valid link nahi lag raha.\n"
            "Please sahi URL bhejo (jaise <code>https://t.me/mychannel</code> ya <code>https://example.com</code>):",
            parse_mode="HTML",
        )
        return WAITING_BUTTON_LINK

    context.user_data["current_btn_url"] = valid_url

    keyboard = [
        [
            make_colored_button("🔴 Red", callback_data="color:danger", style="danger"),
            make_colored_button("🔵 Blue", callback_data="color:primary", style="primary"),
            make_colored_button("🟢 Green", callback_data="color:success", style="success"),
        ]
    ]
    await update.message.reply_text(
        "🎨 Is button ka <b>colour select</b> karo:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
    )
    return WAITING_BUTTON_COLOR


async def remind_pick_color(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.message:
        await update.message.reply_text("👆 Upar diye gaye Red, Blue, ya Green button par tap karo.")
    return WAITING_BUTTON_COLOR


async def receive_button_color(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    style = query.data.split(":", 1)[1]
    btn_text = context.user_data.pop("current_btn_text", "Button")
    btn_url = context.user_data.pop("current_btn_url", "https://t.me")

    buttons = context.user_data.setdefault("buttons", [])
    buttons.append({"text": btn_text, "url": btn_url, "style": style})

    color_name = COLOR_LABELS.get(style, style)
    await query.edit_message_text(
        f"✅ Button {len(buttons)} saved!\n"
        f"• Text: {btn_text}\n"
        f"• Link: {btn_url}\n"
        f"• Colour: {color_name}"
    )

    if len(buttons) >= MAX_BUTTONS:
        await query.message.reply_text(
            f"✅ Maximum {MAX_BUTTONS} buttons add ho gaye!\n"
            "🚀 Ab saare videos buttons ke sath send kar raha hoon..."
        )
        await send_final_post(update, context)
        return ConversationHandler.END

    keyboard = [
        [
            make_colored_button(
                f"➕ Add another button ({len(buttons)}/{MAX_BUTTONS})",
                callback_data="action:add_more",
                style="primary",
            )
        ],
        [
            make_colored_button(
                "✅ Send videos now",
                callback_data="action:finish",
                style="success",
            )
        ],
    ]
    await query.message.reply_text(
        f"Abhi <b>{len(buttons)}/{MAX_BUTTONS}</b> button add hue hain.\n"
        "Kya aap aur button add karna chahte ho?",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
    )
    return WAITING_MORE_OR_FINISH


async def remind_more_or_finish(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.message:
        await update.message.reply_text("👆 Upar diye gaye options mein se ek button dabao.")
    return WAITING_MORE_OR_FINISH


async def handle_more_or_finish(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    action = query.data.split(":", 1)[1]
    buttons = context.user_data.get("buttons", [])

    if action == "add_more" and len(buttons) < MAX_BUTTONS:
        next_num = len(buttons) + 1
        await query.edit_message_text(
            f"👉 <b>Button {next_num}</b> ka text bhejo (Send button text):",
            parse_mode="HTML",
        )
        return WAITING_BUTTON_TEXT

    await query.edit_message_text("🚀 Videos buttons ke sath send kiye ja rahe hain...")
    await send_final_post(update, context)
    return ConversationHandler.END


async def send_final_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    videos = context.user_data.pop("videos", [])
    buttons = context.user_data.pop("buttons", [])
    context.user_data.clear()

    if not videos:
        return

    target_chat = os.environ.get("TARGET_CHANNEL_ID", "").strip()
    chat_id: int | str = target_chat if target_chat else update.effective_chat.id
    if isinstance(chat_id, str) and chat_id.lstrip("-").isdigit():
        chat_id = int(chat_id)

    keyboard = [
        [make_colored_button(text=b["text"], url=b["url"], style=b["style"])]
        for b in buttons
    ]
    reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None

    for idx, item in enumerate(videos):
        is_last = idx == len(videos) - 1
        markup = reply_markup if is_last else None

        send_kwargs: dict = {
            "chat_id": chat_id,
            "reply_markup": markup,
        }
        if item.get("caption"):
            send_kwargs["caption"] = item["caption"]
        if item.get("caption_entities"):
            send_kwargs["caption_entities"] = item["caption_entities"]

        while True:
            try:
                if item["type"] == "video":
                    await context.bot.send_video(video=item["file_id"], **send_kwargs)
                else:
                    await context.bot.send_document(document=item["file_id"], **send_kwargs)
                break
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except BadRequest as e:
                logger.error("Failed to send media: %s", e)
                await update.effective_chat.send_message(
                    f"❌ Video send karne mein error aaya: {e.message}"
                )
                return

        if len(videos) > 3 and not is_last:
            await asyncio.sleep(0.3)

    if target_chat:
        await update.effective_chat.send_message("✅ Post target channel mein send ho gaya!")


async def cancel_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    if update.message:
        await update.message.reply_text(
            "❌ Post creation cancel kar diya gaya. Dobara shuru karne ke liye /post likho."
        )
    return ConversationHandler.END


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="Bot is alive!")


async def run_bot() -> None:
    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("BOT_TOKEN environment variable is missing!")

    app = Application.builder().token(bot_token).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("post", start_post)],
        states={
            WAITING_VIDEOS: [
                CommandHandler("done", done_videos),
                MessageHandler(filters.VIDEO | filters.Document.VIDEO, receive_video),
                MessageHandler(~filters.COMMAND, prompt_send_video),
            ],
            WAITING_BUTTON_TEXT: [
                MessageHandler(~filters.COMMAND, receive_button_text),
            ],
            WAITING_BUTTON_LINK: [
                MessageHandler(~filters.COMMAND, receive_button_link),
            ],
            WAITING_BUTTON_COLOR: [
                CallbackQueryHandler(receive_button_color, pattern=r"^color:(danger|primary|success)$"),
                MessageHandler(~filters.COMMAND, remind_pick_color),
            ],
            WAITING_MORE_OR_FINISH: [
                CallbackQueryHandler(handle_more_or_finish, pattern=r"^action:(add_more|finish)$"),
                MessageHandler(~filters.COMMAND, remind_more_or_finish),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_post),
            CommandHandler("post", start_post),
            CommandHandler("start", start_cmd),
        ],
        allow_reentry=True,
    )

    app.add_handler(conv_handler)
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("myid", myid_cmd))

    render_url = (
        os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or ""
    ).strip().rstrip("/")
    port_env = os.environ.get("PORT", "").strip()

    async with app:
        await app.start()

        if render_url:
            port = int(port_env or 10000)
            secret = hashlib.sha256(bot_token.encode()).hexdigest()[:32]
            webhook_path = "/webhook"

            async def handle_webhook(request: web.Request) -> web.Response:
                if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
                    return web.Response(status=403, text="Forbidden")
                data = await request.json()
                update = Update.de_json(data, app.bot)
                if update is not None:
                    await app.update_queue.put(update)
                return web.Response(text="OK")

            web_app = web.Application()
            web_app.router.add_get("/", health_handler)
            web_app.router.add_post(webhook_path, handle_webhook)

            runner = web.AppRunner(web_app)
            await runner.setup()
            site = web.TCPSite(runner, "0.0.0.0", port)
            await site.start()

            try:
                await app.bot.set_webhook(
                    url=f"{render_url}{webhook_path}",
                    secret_token=secret,
                    drop_pending_updates=False,
                )
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                await app.bot.set_webhook(
                    url=f"{render_url}{webhook_path}",
                    secret_token=secret,
                    drop_pending_updates=False,
                )
            logger.info("Webhook started on port %s -> %s%s", port, render_url, webhook_path)

            try:
                await asyncio.Event().wait()
            finally:
                await runner.cleanup()
        else:
            runner = None
            if port_env:
                web_app = web.Application()
                web_app.router.add_get("/", health_handler)
                runner = web.AppRunner(web_app)
                await runner.setup()
                await web.TCPSite(runner, "0.0.0.0", int(port_env)).start()

            await app.bot.delete_webhook(drop_pending_updates=False)
            await app.updater.start_polling()
            logger.info("Polling started...")

            try:
                await asyncio.Event().wait()
            finally:
                await app.updater.stop()
                if runner:
                    await runner.cleanup()

        await app.stop()


if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        pass
