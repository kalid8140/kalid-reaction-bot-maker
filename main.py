import os
import asyncio
import logging
import sqlite3
import random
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

# =============== CONFIG ===============

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = [
    int(x) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
]

DB_PATH = os.getenv("DB_PATH", "reaction_maker.db")

REQUIRED_CHANNELS = [
    ("Kalid Football", "@KalidFootball"),
    ("Kalid Sports News", "@KalidSportsNews"),
    ("Oduu Sport", "@oduu_sport01"),
    ("ETC Arsenal", "@ETC_ARSENAL"),
    ("Arsenal America", "@arsenal_america"),
]

EMOJIS = ["👍", "❤️", "🔥", "😍", "👏", "😂"]
MAX_SELECTION = 6

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

router = Router()
dp = Dispatcher()
dp.include_router(router)

states = {}
db_lock = asyncio.Lock()


# =============== DATABASE ===============

def init_db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)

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
                "INSERT OR IGNORE INTO users VALUES (?)",
                (user_id,)
            )


async def save_channel(user_id, chat_id, emojis):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                INSERT INTO channels
                (user_id, chat_id, emoji, enabled)
                VALUES (?, ?, ?, 1)
                ON CONFLICT(user_id, chat_id)
                DO UPDATE SET emoji=excluded.emoji,
                              enabled=1
            """, (user_id, str(chat_id), ",".join(emojis)))


async def get_channels(user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            return con.execute("""
                SELECT id, chat_id, emoji, enabled
                FROM channels WHERE user_id=?
            """, (user_id,)).fetchall()


# =============== MEMBERSHIP SYSTEM ===============

def join_keyboard():
    buttons = []

    for name, username in REQUIRED_CHANNELS:
        link = "https://t.me/" + username.lstrip("@")

        buttons.append([
            InlineKeyboardButton(
                text=f"📢 Join {name}",
                url=link
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="✅ Verify Membership",
            callback_data="verify"
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def check_membership(bot, user_id):
    for name, username in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(
                chat_id=username,
                user_id=user_id
            )

            if member.status in ("left", "kicked"):
                return False

            if member.status == "restricted":
                if not getattr(member, "is_member", False):
                    return False

        except TelegramAPIError as e:
            logger.error(
                "Membership check failed for %s: %s",
                username, e
            )
            return False

    return True


async def show_join_message(message):
    await message.answer(
        "🔒 <b>CHANNEL MEMBERSHIP REQUIRED</b>\n\n"
        "To use Reaction Bot Maker, you must join "
        "all 5 of our Telegram channels.\n\n"
        "1️⃣ Join all channels below.\n"
        "2️⃣ Return here.\n"
        "3️⃣ Press Verify Membership.\n\n"
        "👇 <b>Join our channels:</b>",
        reply_markup=join_keyboard()
    )


async def allow_message(message):
    if await check_membership(
        message.bot,
        message.from_user.id
    ):
        return True

    await show_join_message(message)
    return False


async def allow_callback(call):
    if await check_membership(
        call.bot,
        call.from_user.id
    ):
        return True

    await call.message.answer(
        "🔒 Please join all 5 channels first.",
        reply_markup=join_keyboard()
    )
    await call.answer(
        "Join all required channels first!",
        show_alert=True
    )
    return False


# =============== MAIN MENU ===============

def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="➕ Add Channel",
            callback_data="add"
        )],
        [InlineKeyboardButton(
            text="📋 My Channels",
            callback_data="list"
        )],
        [InlineKeyboardButton(
            text="ℹ️ Help",
            callback_data="help"
        )]
    ])


def emoji_menu(selected):
    buttons = []

    for emoji in EMOJIS:
        mark = "✅" if emoji in selected else "⬜"

        buttons.append([
            InlineKeyboardButton(
                text=f"{mark} {emoji}",
                callback_data=f"pick:{emoji}"
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="✅ Finish Selection",
            callback_data="finish"
        )
    ])

    buttons.append([
        InlineKeyboardButton(
            text="❌ Cancel",
            callback_data="home"
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


# =============== START ===============

@router.message(CommandStart())
async def start(message: Message):
    await save_user(message.from_user.id)

    if not await check_membership(
        message.bot,
        message.from_user.id
    ):
        await show_join_message(message)
        return

    await message.answer(
        "🤖 <b>REACTION BOT MAKER</b>\n\n"
        "Welcome!\n\n"
        "Create your channel reaction setup easily.\n\n"
        "➕ Add your channel\n"
        "❤️ Select your reactions\n"
        "⚙️ Manage your settings\n\n"
        "Choose below:",
        reply_markup=main_menu()
    )


# =============== VERIFY ===============

@router.callback_query(F.data == "verify")
async def verify_membership(call: CallbackQuery):
    if await check_membership(
        call.bot,
        call.from_user.id
    ):
        await call.message.answer(
            "🎉 <b>VERIFICATION SUCCESSFUL!</b>\n\n"
            "You have joined all 5 channels.\n"
            "Welcome to Reaction Bot Maker!",
            reply_markup=main_menu()
        )
        await call.answer("Membership verified!")
    else:
        await call.answer(
            "❌ You have not joined all 5 channels yet.",
            show_alert=True
        )


# =============== HELP ===============

@router.message(Command("help"))
async def help_command(message: Message):
    if not await allow_message(message):
        return

    await message.answer(
        "📖 <b>HOW TO USE</b>\n\n"
        "1. Click Add Channel.\n"
        "2. Send your channel username.\n"
        "3. Select up to 6 emojis.\n"
        "4. Click Finish Selection.\n"
        "5. Make the bot an administrator in your channel.\n\n"
        "Telegram allows one reaction per message "
        "from a bot."
    )


# =============== HOME ===============

@router.callback_query(F.data == "home")
async def home(call: CallbackQuery):
    if not await allow_callback(call):
        return

    states.pop(call.from_user.id, None)

    await call.message.edit_text(
        "🏠 <b>Main Menu</b>",
        reply_markup=main_menu()
    )
    await call.answer()


# =============== ADD CHANNEL ===============

@router.callback_query(F.data == "add")
async def add_channel(call: CallbackQuery):
    if not await allow_callback(call):
        return

    states[call.from_user.id] = {
        "step": "channel"
    }

    await call.message.answer(
        "📢 <b>Send your channel username</b>\n\n"
        "Example: @mychannel"
    )
    await call.answer()


@router.message(F.text & ~F.text.startswith("/"))
async def receive_channel(message: Message):
    if not await allow_message(message):
        return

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
            "❌ Invalid channel.\nExample: @mychannel"
        )
        return

    state["channel"] = channel
    state["step"] = "emoji"
    state["selected"] = []

    await message.answer(
        "❤️ <b>SELECT YOUR REACTIONS</b>\n\n"
        "Choose up to 6 emojis.\n"
        "Click Finish Selection when ready:",
        reply_markup=emoji_menu([])
    )


# =============== SELECT EMOJIS ===============

@router.callback_query(F.data.startswith("pick:"))
async def pick_emoji(call: CallbackQuery):
    if not await allow_callback(call):
        return

    state = states.get(call.from_user.id)

    if not state or state.get("step") != "emoji":
        await call.answer("Please start again.")
        return

    emoji = call.data.split(":", 1)[1]

    if emoji not in EMOJIS:
        await call.answer("Invalid emoji.")
        return

    selected = state["selected"]

    if emoji in selected:
        selected.remove(emoji)

    elif len(selected) < MAX_SELECTION:
        selected.append(emoji)

    else:
        await call.answer(
            "Maximum 6 reactions allowed.",
            show_alert=True
        )
        return

    await call.message.edit_reply_markup(
        reply_markup=emoji_menu(selected)
    )
    await call.answer(
        f"Selected: {len(selected)}/6"
    )


# =============== FINISH SELECTION ===============

@router.callback_query(F.data == "finish")
async def finish_selection(call: CallbackQuery):
    if not await allow_callback(call):
        return

    state = states.get(call.from_user.id)

    if not state or state.get("step") != "emoji":
        await call.answer("Please start again.")
        return

    selected = state["selected"]

    if not selected:
        await call.answer(
            "Select at least one emoji!",
            show_alert=True
        )
        return

    try:
        chat = await call.bot.get_chat(
            state["channel"]
        )

        me = await call.bot.get_me()

        member = await call.bot.get_chat_member(
            chat.id,
            me.id
        )

        if member.status not in ("administrator", "creator"):
            await call.message.answer(
                "❌ Bot is not an administrator.\n\n"
                "Add the bot as channel administrator first."
            )
            await call.answer()
            return

        await save_channel(
            call.from_user.id,
            chat.id,
            selected
        )

        states.pop(call.from_user.id, None)

        await call.message.answer(
            "✅ <b>CHANNEL CONNECTED!</b>\n\n"
            f"📢 Channel: {chat.title}\n"
            f"❤️ Reactions: {' '.join(selected)}\n\n"
            "🎲 One selected emoji will be chosen "
            "for each new post.\n\n"
            "🟢 Status: Active",
            reply_markup=main_menu()
        )

    except TelegramAPIError as e:
        logger.warning("Setup failed: %s", e)

        await call.message.answer(
            "❌ Could not connect channel.\n"
            "Check the channel username and permissions."
        )

    await call.answer()


# =============== MY CHANNELS ===============

@router.callback_query(F.data == "list")
async def list_channels(call: CallbackQuery):
    if not await allow_callback(call):
        return

    rows = await get_channels(call.from_user.id)

    if not rows:
        await call.message.answer(
            "📭 No connected channels yet.",
            reply_markup=main_menu()
        )
        await call.answer()
        return

    for row_id, chat_id, emoji_text, enabled in rows:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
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
            ]
        )

        await call.message.answer(
            f"📢 <code>{chat_id}</code>\n"
            f"❤️ Reactions: {emoji_text.replace(',', ' ')}\n"
            f"Status: {'🟢 Active' if enabled else '🔴 Stopped'}",
            reply_markup=keyboard
        )

    await call.answer()


# =============== TOGGLE ===============

@router.callback_query(F.data.startswith("toggle:"))
async def toggle_channel(call: CallbackQuery):
    if not await allow_callback(call):
        return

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
                """, (
                    new_status,
                    row_id,
                    call.from_user.id
                ))

    await call.answer("Status updated.")
    await list_channels(call)


# =============== DELETE ===============

@router.callback_query(F.data.startswith("delete:"))
async def delete_channel(call: CallbackQuery):
    if not await allow_callback(call):
        return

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


# =============== AUTO REACTION ===============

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

    emojis = rows[0][0].split(",")
    emoji = random.choice(emojis)

    try:
        await message.bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[
                ReactionTypeEmoji(
                    type="emoji",
                    emoji=emoji
                )
            ]
        )

        logger.info(
            "Reaction %s processed for %s",
            emoji,
            chat_id
        )

    except TelegramAPIError as e:
        logger.warning("Reaction failed: %s", e)


# =============== ADMIN ===============

@router.message(Command("admin"))
async def admin_panel(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Admin only.")
        return

    if not await allow_message(message):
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


# =============== BOT RUNNER ===============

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
        await bot.delete_webhook(
            drop_pending_updates=True
        )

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
        "service": "Reaction Bot Maker V3",
        "mandatory_join": True
    }