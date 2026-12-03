import os
import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, ReactionTypeEmoji
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError

# ================= CONFIG =================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = [
    int(x) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
]
DB_PATH = "reaction_maker.db"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

router = Router()
dp = Dispatcher()
dp.include_router(router)

EMOJIS = ["👍", "❤️", "🔥", "😍", "👏", "😂"]
states = {}
db_lock = asyncio.Lock()


# ================= DATABASE =================

def init_db():
    with sqlite3.connect(DB_PATH) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id TEXT NOT NULL,
                emoji TEXT NOT NULL,
                enabled INTEGER DEFAULT 1,
                UNIQUE(user_id, chat_id)
            )
        """)


async def save_user(user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute(
                "INSERT OR IGNORE INTO users VALUES (?)", (user_id,)
            )


async def save_channel(user_id, chat_id, emoji):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                INSERT INTO channels(user_id, chat_id, emoji, enabled)
                VALUES (?, ?, ?, 1)
                ON CONFLICT(user_id, chat_id)
                DO UPDATE SET emoji=excluded.emoji, enabled=1
            """, (user_id, str(chat_id), emoji))


async def get_channels(user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            return con.execute("""
                SELECT id, chat_id, emoji, enabled
                FROM channels WHERE user_id=?
            """, (user_id,)).fetchall()


# ================= KEYBOARDS =================

def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="➕ Add Channel", callback_data="add"
        )],
        [InlineKeyboardButton(
            text="📋 My Channels", callback_data="list"
        )],
        [InlineKeyboardButton(
            text="ℹ️ Help", callback_data="help"
        )]
    ])


def emoji_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=e, callback_data=f"emoji:{e}")
            for e in EMOJIS[:3]
        ],
        [
            InlineKeyboardButton(text=e, callback_data=f"emoji:{e}")
            for e in EMOJIS[3:]
        ],
        [InlineKeyboardButton(
            text="❌ Cancel", callback_data="home"
        )]
    ])


# ================= START =================

@router.message(CommandStart())
async def start(message: Message):
    await save_user(message.from_user.id)

    await message.answer(
        "🤖 <b>REACTION BOT MAKER</b>\n\n"
        "Welcome!\n\n"
        "Create your channel reaction setup easily.\n\n"
        "➕ Add your channel\n"
        "❤️ Select your reaction\n"
        "⚙️ Manage your settings\n\n"
        "Choose below:",
        reply_markup=main_menu()
    )


@router.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        "📖 <b>HOW TO USE</b>\n\n"
        "1. Click Add Channel.\n"
        "2. Send your channel username.\n"
        "3. Select your emoji.\n"
        "4. Give the bot the required channel admin permissions.\n\n"
        "The bot attempts to react to new posts."
    )


# ================= HOME =================

@router.callback_query(F.data == "home")
async def home(call: CallbackQuery):
    states.pop(call.from_user.id, None)
    await call.message.edit_text(
        "🏠 <b>Main Menu</b>",
        reply_markup=main_menu()
    )
    await call.answer()


@router.callback_query(F.data == "help")
async def help_callback(call: CallbackQuery):
    await call.message.answer(
        "📌 Add Channel → Enter channel username → Select reaction.\n\n"
        "The bot must be an administrator with the necessary permissions."
    )
    await call.answer()


# ================= ADD CHANNEL =================

@router.callback_query(F.data == "add")
async def add_channel(call: CallbackQuery):
    states[call.from_user.id] = {"step": "channel"}

    await call.message.answer(
        "📢 <b>Send your channel username</b>\n\n"
        "Example: @mychannel\n\n"
        "Only connect channels you own or manage."
    )
    await call.answer()


@router.message(F.text)
async def receive_channel(message: Message):
    user_id = message.from_user.id
    state = states.get(user_id)

    if not state or state.get("step") != "channel":
        return

    channel = message.text.strip()

    if not (
        channel.startswith("@")
        or channel.lstrip("-").isdigit()
    ):
        await message.answer(
            "❌ Invalid channel.\n"
            "Example: @mychannel"
        )
        return

    state["channel"] = channel
    state["step"] = "emoji"

    await message.answer(
        "❤️ <b>Select your reaction:</b>",
        reply_markup=emoji_menu()
    )


# ================= SELECT EMOJI =================

@router.callback_query(F.data.startswith("emoji:"))
async def select_emoji(call: CallbackQuery):
    user_id = call.from_user.id
    state = states.get(user_id)

    if not state or state.get("step") != "emoji":
        await call.answer("Please start again.", show_alert=True)
        return

    emoji = call.data.split(":", 1)[1]
    channel = state["channel"]

    try:
        chat = await call.bot.get_chat(channel)
        me = await call.bot.get_me()

        member = await call.bot.get_chat_member(
            chat.id, me.id
        )

        if member.status not in ("administrator", "creator"):
            await call.message.answer(
                "❌ Bot is not an administrator.\n\n"
                "Add the bot as a channel administrator first."
            )
            await call.answer()
            return

        await save_channel(user_id, chat.id, emoji)
        states.pop(user_id, None)

        await call.message.answer(
            "✅ <b>CHANNEL CONNECTED!</b>\n\n"
            f"📢 Channel: {chat.title}\n"
            f"❤️ Reaction: {emoji}\n\n"
            "The bot is ready to process new posts.",
            reply_markup=main_menu()
        )

    except TelegramAPIError as e:
        logger.warning("Channel setup failed: %s", e)
        await call.message.answer(
            "❌ Could not connect channel.\n"
            "Check the username and bot permissions."
        )

    await call.answer()


# ================= MY CHANNELS =================

@router.callback_query(F.data == "list")
async def list_channels(call: CallbackQuery):
    rows = await get_channels(call.from_user.id)

    if not rows:
        await call.message.answer(
            "📭 You haven't connected any channels yet.",
            reply_markup=main_menu()
        )
        await call.answer()
        return

    for row_id, chat_id, emoji, enabled in rows:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⏹ Stop" if enabled else "▶️ Start",
                    callback_data=f"toggle:{row_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Delete",
                    callback_data=f"delete:{row_id}"
                )
            ]
        ])

        await call.message.answer(
            f"📢 <code>{chat_id}</code>\n"
            f"Reaction: {emoji}\n"
            f"Status: {'🟢 Active' if enabled else '🔴 Stopped'}",
            reply_markup=keyboard
        )

    await call.answer()


# ================= TOGGLE =================

@router.callback_query(F.data.startswith("toggle:"))
async def toggle_channel(call: CallbackQuery):
    row_id = int(call.data.split(":")[1])

    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            row = con.execute("""
                SELECT enabled FROM channels
                WHERE id=? AND user_id=?
            """, (row_id, call.from_user.id)).fetchone()

            if row:
                new_status = 0 if row[0] else 1
                con.execute("""
                    UPDATE channels SET enabled=?
                    WHERE id=? AND user_id=?
                """, (new_status, row_id, call.from_user.id))

    await call.answer("Status updated.")
    await list_channels(call)


# ================= DELETE =================

@router.callback_query(F.data.startswith("delete:"))
async def delete_channel(call: CallbackQuery):
    row_id = int(call.data.split(":")[1])

    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                DELETE FROM channels
                WHERE id=? AND user_id=?
            """, (row_id, call.from_user.id))

    await call.message.edit_text(
        "🗑 Channel deleted.",
        reply_markup=main_menu()
    )
    await call.answer("Deleted.")


# ================= AUTO REACTION =================

@router.channel_post()
async def channel_post(message: Message):
    chat_id = str(message.chat.id)

    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            rows = con.execute("""
                SELECT emoji FROM channels
                WHERE chat_id=? AND enabled=1
            """, (chat_id,)).fetchall()

    if not rows:
        return

    emoji = rows[0][0]

    try:
        await message.bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[
                ReactionTypeEmoji(type="emoji", emoji=emoji)
            ]
        )
        logger.info("Reaction processed for %s", chat_id)

    except TelegramAPIError as e:
        logger.warning("Reaction failed: %s", e)


# ================= ADMIN PANEL =================

@router.message(Command("admin"))
async def admin_panel(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Admin only.")
        return

    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            users = con.execute(
                "SELECT COUNT(*) FROM users"
            ).fetchone()[0]

            channels = con.execute(
                "SELECT COUNT(*) FROM channels"
            ).fetchone()[0]

    await message.answer(
        "👨‍💻 <b>ADMIN PANEL</b>\n\n"
        f"👥 Total Users: {users}\n"
        f"📢 Connected Channels: {channels}"
    )


# ================= BOT RUNNER =================

async def run_bot():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing!")

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        )
    )

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(run_bot())

    yield

    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def health():
    return {
        "status": "online",
        "service": "Reaction Bot Maker"
    }