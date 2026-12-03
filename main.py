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
from cryptography.fernet import Fernet, InvalidToken


# =============== CONFIG ===============

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

ADMIN_IDS = [
    int(x) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
]

DB_PATH = os.getenv("DB_PATH", "reaction_maker.db")
ENCRYPTION_KEY = os.getenv("BOT_TOKEN_ENCRYPTION_KEY", "").strip()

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

# Active user-created bots
running_bots = {}


# =============== ENCRYPTION ===============

def get_cipher():
    if not ENCRYPTION_KEY:
        raise RuntimeError(
            "BOT_TOKEN_ENCRYPTION_KEY is missing!"
        )

    try:
        return Fernet(ENCRYPTION_KEY.encode())
    except Exception as e:
        raise RuntimeError(
            "Invalid BOT_TOKEN_ENCRYPTION_KEY"
        ) from e


def encrypt_token(token):
    return get_cipher().encrypt(
        token.encode()
    ).decode()


def decrypt_token(encrypted):
    return get_cipher().decrypt(
        encrypted.encode()
    ).decode()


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
            CREATE TABLE IF NOT EXISTS bots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token TEXT NOT NULL,
                username TEXT,
                enabled INTEGER DEFAULT 1,
                UNIQUE(user_id, username)
            )
        """)

        # Preserve old channel data while upgrading the table.
        old_columns = [
            row[1] for row in
            con.execute("PRAGMA table_info(channels)").fetchall()
        ]

        con.execute("""
            CREATE TABLE IF NOT EXISTS channels_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                bot_id INTEGER NOT NULL DEFAULT 0,
                chat_id TEXT NOT NULL,
                emoji TEXT NOT NULL,
                enabled INTEGER DEFAULT 1,
                UNIQUE(user_id, bot_id, chat_id)
            )
        """)

        if old_columns:
            bot_column = (
                "bot_id" if "bot_id" in old_columns else "0"
            )

            con.execute(f"""
                INSERT OR IGNORE INTO channels_new
                (id, user_id, bot_id, chat_id, emoji, enabled)
                SELECT id, user_id, {bot_column},
                       chat_id, emoji, enabled
                FROM channels
            """)

            con.execute("DROP TABLE channels")

        con.execute("""
            ALTER TABLE channels_new
            RENAME TO channels
        """)

        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_channels_chat
            ON channels(chat_id, bot_id, enabled)
        """)


async def save_user(user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute(
                "INSERT OR IGNORE INTO users VALUES (?)",
                (user_id,)
            )


async def save_bot(user_id, token, username):
    encrypted = encrypt_token(token)

    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                INSERT INTO bots
                (user_id, token, username, enabled)
                VALUES (?, ?, ?, 1)
            """, (user_id, encrypted, username))


async def get_user_bots(user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            return con.execute("""
                SELECT id, username, enabled
                FROM bots
                WHERE user_id=?
                ORDER BY id DESC
            """, (user_id,)).fetchall()


async def get_bot_record(bot_id, user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            return con.execute("""
                SELECT id, user_id, token, username, enabled
                FROM bots
                WHERE id=? AND user_id=?
            """, (bot_id, user_id)).fetchone()


async def get_all_enabled_bots():
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            return con.execute("""
                SELECT id, token
                FROM bots
                WHERE enabled=1
            """).fetchall()


async def set_bot_status(bot_id, user_id, enabled):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                UPDATE bots SET enabled=?
                WHERE id=? AND user_id=?
            """, (enabled, bot_id, user_id))


async def delete_bot_record(bot_id, user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                DELETE FROM channels
                WHERE bot_id=? AND user_id=?
            """, (bot_id, user_id))

            con.execute("""
                DELETE FROM bots
                WHERE id=? AND user_id=?
            """, (bot_id, user_id))


async def save_channel(user_id, bot_id, chat_id, emojis):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                INSERT INTO channels
                (user_id, bot_id, chat_id, emoji, enabled)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(user_id, bot_id, chat_id)
                DO UPDATE SET
                    emoji=excluded.emoji,
                    enabled=1
            """, (
                user_id,
                bot_id,
                str(chat_id),
                ",".join(emojis)
            ))


async def get_channels(user_id, bot_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            return con.execute("""
                SELECT id, chat_id, emoji, enabled
                FROM channels
                WHERE user_id=? AND bot_id=?
            """, (user_id, bot_id)).fetchall()


# =============== MEMBERSHIP ===============

def join_keyboard():
    buttons = []

    for name, username in REQUIRED_CHANNELS:
        buttons.append([
            InlineKeyboardButton(
                text=f"📢 Join {name}",
                url="https://t.me/" + username.lstrip("@")
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="✅ Verify Membership",
            callback_data="verify"
        )
    ])

    return InlineKeyboardMarkup(
        inline_keyboard=buttons
    )


async def check_membership(bot, user_id):
    for name, username in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(
                username,
                user_id
            )

            if member.status in ("left", "kicked"):
                return False

            if (
                member.status == "restricted"
                and not getattr(member, "is_member", False)
            ):
                return False

        except TelegramAPIError as e:
            logger.error(
                "Membership check failed %s: %s",
                username, e
            )
            return False

    return True


async def allow_message(message):
    if await check_membership(
        message.bot,
        message.from_user.id
    ):
        return True

    await message.answer(
        "🔒 <b>CHANNEL MEMBERSHIP REQUIRED</b>\n\n"
        "Please join all five channels and verify.",
        reply_markup=join_keyboard()
    )
    return False


async def allow_callback(call):
    if await check_membership(
        call.bot,
        call.from_user.id
    ):
        return True

    await call.answer(
        "Join all required channels first!",
        show_alert=True
    )

    await call.message.answer(
        "🔒 Please join all five channels.",
        reply_markup=join_keyboard()
    )
    return False


# =============== MENUS ===============

def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🤖 Create New Bot",
                callback_data="create"
            )
        ],
        [
            InlineKeyboardButton(
                text="📋 My Bots",
                callback_data="mybots"
            )
        ],
        [
            InlineKeyboardButton(
                text="🔑 Add Bot Token",
                callback_data="addtoken"
            )
        ],
        [
            InlineKeyboardButton(
                text="⚙️ Manage Bots",
                callback_data="mybots"
            )
        ],
        [
            InlineKeyboardButton(
                text="ℹ️ Help",
                callback_data="help"
            )
        ]
    ])


def bot_keyboard(bot_id, enabled):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="⚙️ Manage",
                callback_data=f"manage:{bot_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="⏹ Stop Bot" if enabled else "▶️ Start Bot",
                callback_data=f"switch:{bot_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="🗑 Delete Bot",
                callback_data=f"deletebot:{bot_id}"
            )
        ]
    ])


def manage_keyboard(bot_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="➕ Add Channel",
                callback_data=f"addchannel:{bot_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="📋 My Channels",
                callback_data=f"channels:{bot_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="🏠 Main Menu",
                callback_data="home"
            )
        ]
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

    return InlineKeyboardMarkup(
        inline_keyboard=buttons
    )


# =============== BOT RUNTIME ===============

async def start_child_bot(bot_id, token):
    if bot_id in running_bots:
        return True

    bot = Bot(
        token=token,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        )
    )

    try:
        await bot.get_me()
        await bot.delete_webhook(drop_pending_updates=True)

        child_dp = Dispatcher()
        child_router = Router()

        @child_router.channel_post()
        async def child_channel_post(message: Message):
            chat_id = str(message.chat.id)

            async with db_lock:
                with sqlite3.connect(DB_PATH) as con:
                    rows = con.execute("""
                        SELECT emoji FROM channels
                        WHERE bot_id=? AND chat_id=?
                        AND enabled=1
                    """, (bot_id, chat_id)).fetchall()

            if not rows:
                return

            all_emojis = []

            for row in rows:
                all_emojis.extend(row[0].split(","))

            if not all_emojis:
                return

            emoji = random.choice(all_emojis)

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
                    "Child bot %s reacted %s",
                    bot_id, emoji
                )

            except TelegramAPIError as e:
                logger.warning(
                    "Child reaction failed: %s", e
                )

        child_dp.include_router(child_router)

        async def polling():
            try:
                await child_dp.start_polling(
                    bot,
                    handle_signals=False
                )
            finally:
                await bot.session.close()

        task = asyncio.create_task(polling())

        running_bots[bot_id] = {
            "bot": bot,
            "task": task
        }

        logger.info("Child bot %s started", bot_id)
        return True

    except Exception:
        await bot.session.close()
        logger.exception("Could not start child bot %s", bot_id)
        return False


async def stop_child_bot(bot_id):
    runtime = running_bots.pop(bot_id, None)

    if not runtime:
        return

    task = runtime["task"]
    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Error stopping bot %s", bot_id)


async def start_saved_bots():
    rows = await get_all_enabled_bots()

    for bot_id, encrypted in rows:
        try:
            token = decrypt_token(encrypted)
            await start_child_bot(bot_id, token)
        except (InvalidToken, Exception):
            logger.exception(
                "Could not restore child bot %s",
                bot_id
            )


# =============== START ===============

@router.message(CommandStart())
async def start(message: Message):
    await save_user(message.from_user.id)

    if not await check_membership(
        message.bot,
        message.from_user.id
    ):
        await message.answer(
            "🔒 <b>JOIN OUR CHANNELS FIRST</b>\n\n"
            "Join all five channels to use Kalid Multi-Bot Maker.",
            reply_markup=join_keyboard()
        )
        return

    await message.answer(
        "🤖 <b>KALID MULTI-BOT MAKER</b>\n\n"
        "Create and manage multiple Telegram Reaction Bots.\n\n"
        "🤖 Create New Bot\n"
        "📋 My Bots\n"
        "⚙️ Manage Bots\n"
        "🔑 Add Bot Token\n\n"
        "Choose below:",
        reply_markup=main_menu()
    )


# =============== VERIFY ===============

@router.callback_query(F.data == "verify")
async def verify(call: CallbackQuery):
    if await check_membership(
        call.bot,
        call.from_user.id
    ):
        await call.message.answer(
            "🎉 <b>Verification successful!</b>",
            reply_markup=main_menu()
        )
        await call.answer("Verified!")
    else:
        await call.answer(
            "Join all five channels first.",
            show_alert=True
        )


# =============== CREATE BOT ===============

@router.callback_query(F.data == "create")
async def create_bot(call: CallbackQuery):
    if not await allow_callback(call):
        return

    await call.message.answer(
        "🤖 <b>CREATE NEW BOT</b>\n\n"
        "1. Open @BotFather on Telegram.\n"
        "2. Send /newbot.\n"
        "3. Follow the instructions.\n"
        "4. Copy the token BotFather gives you.\n"
        "5. Return here and press Add Bot Token.\n\n"
        "⚠️ Never share your token with anyone else."
    )

    await call.answer()


# =============== ADD TOKEN ===============

@router.callback_query(F.data == "addtoken")
async def add_token(call: CallbackQuery):
    if not await allow_callback(call):
        return

    states[call.from_user.id] = {
        "step": "token"
    }

    await call.message.answer(
        "🔑 <b>ADD BOT TOKEN</b>\n\n"
        "Paste the token you received from @BotFather.\n\n"
        "⚠️ Your token will be stored encrypted."
    )

    await call.answer()


# =============== RECEIVE TEXT ===============

@router.message(F.text & ~F.text.startswith("/"))
async def receive_text(message: Message):
    if not await allow_message(message):
        return

    user_id = message.from_user.id
    state = states.get(user_id)

    if not state:
        return

    # Add bot token
    if state.get("step") == "token":
        token = message.text.strip()

        if ":" not in token or len(token) < 20:
            await message.answer(
                "❌ This does not look like a valid bot token."
            )
            return

        test_bot = Bot(token=token)

        try:
            info = await test_bot.get_me()
            username = info.username

            await test_bot.session.close()

            await save_bot(
                user_id,
                token,
                username
            )

            states.pop(user_id, None)

            # Find newly saved bot
            user_bots = await get_user_bots(user_id)
            new_bot = next(
                (b for b in user_bots if b[1] == username),
                None
            )

            if new_bot:
                started = await start_child_bot(
                    new_bot[0],
                    token
                )

                if not started:
                    await set_bot_status(
                        new_bot[0],
                        user_id,
                        0
                    )

            await message.answer(
                "✅ <b>BOT ADDED SUCCESSFULLY!</b>\n\n"
                f"🤖 Bot: @{username}\n"
                "🎉 Your bot has been registered.\n\n"
                "Open My Bots to manage it.",
                reply_markup=main_menu()
            )

        except TelegramAPIError:
            await test_bot.session.close()

            await message.answer(
                "❌ Invalid token or Telegram connection error.\n"
                "Please check your BotFather token and try again."
            )

        except Exception:
            await test_bot.session.close()
            logger.exception("Token processing error")

            await message.answer(
                "❌ Could not add this bot. Please try again."
            )

        return

    # Add channel
    if state.get("step") == "channel":
        channel = message.text.strip()

        if not (
            channel.startswith("@")
            or channel.lstrip("-").isdigit()
        ):
            await message.answer(
                "❌ Invalid channel.\nExample: @mychannel"
            )
            return

        bot_id = state["bot_id"]
        record = await get_bot_record(bot_id, user_id)

        if not record:
            states.pop(user_id, None)
            await message.answer("❌ Bot not found.")
            return

        if bot_id not in running_bots:
            await message.answer(
                "⏹ This bot is stopped. Start it first."
            )
            return

        child_bot = running_bots[bot_id]["bot"]

        try:
            chat = await child_bot.get_chat(channel)

            me = await child_bot.get_me()

            member = await child_bot.get_chat_member(
                chat.id,
                me.id
            )

            if member.status not in (
                "administrator",
                "creator"
            ):
                await message.answer(
                    "❌ This bot is not an administrator "
                    "in that channel.\n\n"
                    "Make it a channel administrator first."
                )
                return

            state["channel"] = str(chat.id)
            state["channel_title"] = chat.title
            state["step"] = "emoji"
            state["selected"] = []

            await message.answer(
                "❤️ <b>SELECT REACTIONS</b>\n\n"
                f"Channel: {chat.title}\n\n"
                "Choose your emojis:",
                reply_markup=emoji_menu([])
            )

        except TelegramAPIError as e:
            logger.warning("Channel check failed: %s", e)

            await message.answer(
                "❌ Could not access this channel.\n"
                "Check the username and bot permissions."
            )

        return


# =============== EMOJI SELECTION ===============

@router.callback_query(F.data.startswith("pick:"))
async def pick_emoji(call: CallbackQuery):
    if not await allow_callback(call):
        return

    state = states.get(call.from_user.id)

    if not state or state.get("step") != "emoji":
        await call.answer("Start again.")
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
            "Maximum 6 emojis.",
            show_alert=True
        )
        return

    await call.message.edit_reply_markup(
        reply_markup=emoji_menu(selected)
    )

    await call.answer(
        f"{len(selected)}/6 selected"
    )


# =============== FINISH CHANNEL SETUP ===============

@router.callback_query(F.data == "finish")
async def finish_selection(call: CallbackQuery):
    if not await allow_callback(call):
        return

    state = states.get(call.from_user.id)

    if not state or state.get("step") != "emoji":
        await call.answer("Start again.")
        return

    selected = state["selected"]

    if not selected:
        await call.answer(
            "Select at least one emoji.",
            show_alert=True
        )
        return

    await save_channel(
        call.from_user.id,
        state["bot_id"],
        state["channel"],
        selected
    )

    title = state["channel_title"]
    bot_id = state["bot_id"]

    states.pop(call.from_user.id, None)

    await call.message.answer(
        "✅ <b>CHANNEL CONNECTED!</b>\n\n"
        f"📢 Channel: {title}\n"
        f"❤️ Reactions: {' '.join(selected)}\n\n"
        "🎲 One selected emoji will be chosen "
        "randomly for each new post.\n\n"
        "🟢 Status: Active",
        reply_markup=manage_keyboard(bot_id)
    )

    await call.answer("Channel connected!")


# =============== MY BOTS ===============

@router.callback_query(F.data == "mybots")
async def my_bots(call: CallbackQuery):
    if not await allow_callback(call):
        return

    rows = await get_user_bots(call.from_user.id)

    if not rows:
        await call.message.answer(
            "📭 You have not added any bots yet.\n\n"
            "Press Create New Bot to begin.",
            reply_markup=main_menu()
        )
        await call.answer()
        return

    await call.message.answer(
        "📋 <b>MY BOTS</b>\n\n"
        "Choose a bot to manage:"
    )

    for bot_id, username, enabled in rows:
        running = bot_id in running_bots

        status = (
            "🟢 Running"
            if running and enabled
            else "🔴 Stopped"
        )

        await call.message.answer(
            f"🤖 <b>@{username}</b>\n"
            f"Status: {status}",
            reply_markup=bot_keyboard(
                bot_id,
                running and enabled
            )
        )

    await call.answer()


# =============== MANAGE BOT ===============

@router.callback_query(F.data.startswith("manage:"))
async def manage_bot(call: CallbackQuery):
    if not await allow_callback(call):
        return

    bot_id = int(call.data.split(":")[1])

    record = await get_bot_record(
        bot_id,
        call.from_user.id
    )

    if not record:
        await call.answer(
            "Bot not found.",
            show_alert=True
        )
        return

    await call.message.answer(
        f"⚙️ <b>MANAGE @{record[3]}</b>\n\n"
        "Choose an action:",
        reply_markup=manage_keyboard(bot_id)
    )

    await call.answer()


# =============== ADD CHANNEL ===============

@router.callback_query(F.data.startswith("addchannel:"))
async def add_channel(call: CallbackQuery):
    if not await allow_callback(call):
        return

    bot_id = int(call.data.split(":")[1])

    record = await get_bot_record(
        bot_id,
        call.from_user.id
    )

    if not record:
        await call.answer("Bot not found.", show_alert=True)
        return

    if bot_id not in running_bots:
        await call.answer(
            "Start the bot first.",
            show_alert=True
        )
        return

    states[call.from_user.id] = {
        "step": "channel",
        "bot_id": bot_id
    }

    await call.message.answer(
        "📢 <b>ADD CHANNEL</b>\n\n"
        "Send the channel username.\n"
        "Example: @mychannel\n\n"
        "Make sure this bot is an administrator "
        "in the channel."
    )

    await call.answer()


# =============== MY CHANNELS ===============

@router.callback_query(F.data.startswith("channels:"))
async def show_channels(call: CallbackQuery):
    if not await allow_callback(call):
        return

    bot_id = int(call.data.split(":")[1])

    rows = await get_channels(
        call.from_user.id,
        bot_id
    )

    if not rows:
        await call.message.answer(
            "📭 No channels connected to this bot."
        )
        await call.answer()
        return

    for row_id, chat_id, emoji_text, enabled in rows:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⏹ Stop Channel"
                        if enabled else "▶️ Start Channel",
                        callback_data=f"toggle:{row_id}"
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🗑 Delete Channel",
                        callback_data=f"delete:{row_id}"
                    )
                ]
            ]
        )

        await call.message.answer(
            f"📢 <code>{chat_id}</code>\n"
            f"❤️ {emoji_text.replace(',', ' ')}\n"
            f"Status: {'🟢 Active' if enabled else '🔴 Stopped'}",
            reply_markup=keyboard
        )

    await call.answer()


# =============== START / STOP BOT ===============

@router.callback_query(F.data.startswith("switch:"))
async def switch_bot(call: CallbackQuery):
    if not await allow_callback(call):
        return

    bot_id = int(call.data.split(":")[1])

    record = await get_bot_record(
        bot_id,
        call.from_user.id
    )

    if not record:
        await call.answer("Bot not found.")
        return

    if bot_id in running_bots:
        await stop_child_bot(bot_id)

        await set_bot_status(
            bot_id,
            call.from_user.id,
            0
        )

        await call.answer("Bot stopped.")

    else:
        try:
            token = decrypt_token(record[2])
        except Exception:
            await call.answer(
                "Could not decrypt token.",
                show_alert=True
            )
            return

        started = await start_child_bot(
            bot_id,
            token
        )

        if started:
            await set_bot_status(
                bot_id,
                call.from_user.id,
                1
            )
            await call.answer("Bot started.")
        else:
            await call.answer(
                "Could not start bot. Check its token.",
                show_alert=True
            )

    await my_bots(call)


# =============== DELETE BOT ===============

@router.callback_query(F.data.startswith("deletebot:"))
async def delete_bot(call: CallbackQuery):
    if not await allow_callback(call):
        return

    bot_id = int(call.data.split(":")[1])

    record = await get_bot_record(
        bot_id,
        call.from_user.id
    )

    if not record:
        await call.answer("Bot not found.")
        return

    await stop_child_bot(bot_id)

    await delete_bot_record(
        bot_id,
        call.from_user.id
    )

    await call.message.answer(
        "🗑 <b>BOT DELETED</b>\n\n"
        f"@{record[3]} has been deleted from your account.",
        reply_markup=main_menu()
    )

    await call.answer("Deleted.")


# =============== CHANNEL START / STOP ===============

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
            """, (
                row_id,
                call.from_user.id
            )).fetchone()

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

    await call.answer("Channel status updated.")

    await call.message.answer(
        "✅ Channel status updated.\n"
        "Return to My Bots to manage more settings."
    )


# =============== DELETE CHANNEL ===============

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
            """, (
                row_id,
                call.from_user.id
            ))

    await call.message.edit_text(
        "🗑 Channel deleted."
    )

    await call.answer("Deleted.")


# =============== MAIN BOT REACTIONS ===============

@router.channel_post()
async def main_channel_post(message: Message):
    chat_id = str(message.chat.id)

    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            rows = con.execute("""
                SELECT emoji FROM channels
                WHERE bot_id=0 AND chat_id=?
                AND enabled=1
            """, (chat_id,)).fetchall()

    if not rows:
        return

    emojis = []

    for row in rows:
        emojis.extend(row[0].split(","))

    if not emojis:
        return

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

    except TelegramAPIError as e:
        logger.warning("Main bot reaction failed: %s", e)


# =============== HELP ===============

@router.message(Command("help"))
async def help_command(message: Message):
    if not await allow_message(message):
        return

    await message.answer(
        "📖 <b>KALID MULTI-BOT MAKER HELP</b>\n\n"
        "1. Create a bot using @BotFather.\n"
        "2. Add its token here.\n"
        "3. Open My Bots.\n"
        "4. Select Manage.\n"
        "5. Add your channel.\n"
        "6. Select reactions.\n\n"
        "⚠️ Add your created bot as a channel administrator.\n"
        "Telegram bots can send one reaction per message."
    )


# =============== HOME ===============

@router.callback_query(F.data == "home")
async def home(call: CallbackQuery):
    if not await allow_callback(call):
        return

    states.pop(call.from_user.id, None)

    await call.message.answer(
        "🏠 <b>KALID MULTI-BOT MAKER</b>",
        reply_markup=main_menu()
    )

    await call.answer()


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

            bots = con.execute(
                "SELECT COUNT(*) FROM bots"
            ).fetchone()[0]

            channels = con.execute(
                "SELECT COUNT(*) FROM channels"
            ).fetchone()[0]

    await message.answer(
        "👨‍💻 <b>ADMIN PANEL</b>\n\n"
        f"👥 Users: {users}\n"
        f"🤖 Created Bots: {bots}\n"
        f"📢 Connected Channels: {channels}"
    )


# =============== MAIN BOT RUNNER ===============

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

        await start_saved_bots()

        await dp.start_polling(bot)

    finally:
        for bot_id in list(running_bots.keys()):
            await stop_child_bot(bot_id)

        await bot.session.close()


# =============== FASTAPI ===============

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
        "service": "Kalid Multi-Bot Maker",
        "multi_bot": True,
        "reaction_bot": True
    }