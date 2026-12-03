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
    InlineKeyboardButton, ReactionTypeEmoji, ReplyKeyboardMarkup,
    KeyboardButton, KeyboardButtonRequestChat, ChatShared, BotCommand
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatType
from aiogram.exceptions import TelegramAPIError
from cryptography.fernet import Fernet, InvalidToken


# ================= CONFIG =================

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
OWNER_MAX_BOTS = 20
PROMO_TEXT = "\n\n👉 @kalid_reactionbot 👈"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

router = Router()
dp = Dispatcher()
dp.include_router(router)

states = {}
db_lock = asyncio.Lock()
running_bots = {}


# ================= ENCRYPTION =================

def get_cipher():
    if not ENCRYPTION_KEY:
        raise RuntimeError("BOT_TOKEN_ENCRYPTION_KEY is missing!")
    try:
        return Fernet(ENCRYPTION_KEY.encode())
    except Exception as exc:
        raise RuntimeError("Invalid BOT_TOKEN_ENCRYPTION_KEY") from exc


def encrypt_token(token):
    return get_cipher().encrypt(token.encode()).decode()


def decrypt_token(encrypted):
    return get_cipher().decrypt(encrypted.encode()).decode()


def is_admin(user_id):
    return user_id in ADMIN_IDS


# ================= DATABASE =================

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
            bot_column = "bot_id" if "bot_id" in old_columns else "0"
            con.execute(f"""
                INSERT OR IGNORE INTO channels_new
                (id, user_id, bot_id, chat_id, emoji, enabled)
                SELECT id, user_id, {bot_column},
                       chat_id, emoji, enabled
                FROM channels
            """)
            con.execute("DROP TABLE channels")
        con.execute("ALTER TABLE channels_new RENAME TO channels")
        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_channels_chat
            ON channels(chat_id, bot_id, enabled)
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS bot_subscribers (
                bot_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY(bot_id, user_id)
            )
        """)


async def db_fetchall(query, params=()):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            return con.execute(query, params).fetchall()


async def save_user(user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("INSERT OR IGNORE INTO users VALUES (?)", (user_id,))


async def save_bot(user_id, token, username):
    encrypted = encrypt_token(token)
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                INSERT INTO bots (user_id, token, username, enabled)
                VALUES (?, ?, ?, 1)
            """, (user_id, encrypted, username))


async def get_user_bots(user_id):
    return await db_fetchall("""
        SELECT id, username, enabled FROM bots
        WHERE user_id=? ORDER BY id DESC
    """, (user_id,))


async def get_bot_record(bot_id, user_id):
    rows = await db_fetchall("""
        SELECT id, user_id, token, username, enabled
        FROM bots WHERE id=? AND user_id=?
    """, (bot_id, user_id))
    return rows[0] if rows else None


async def get_all_bots():
    return await db_fetchall("""
        SELECT id, user_id, token, username, enabled
        FROM bots ORDER BY id
    """)


async def get_all_enabled_bots():
    return await db_fetchall(
        "SELECT id, token FROM bots WHERE enabled=1"
    )


async def set_bot_status(bot_id, user_id, enabled):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                UPDATE bots SET enabled=? WHERE id=? AND user_id=?
            """, (enabled, bot_id, user_id))


async def delete_bot_record(bot_id, user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute(
                "DELETE FROM channels WHERE bot_id=? AND user_id=?",
                (bot_id, user_id)
            )
            con.execute(
                "DELETE FROM bot_subscribers WHERE bot_id=?",
                (bot_id,)
            )
            con.execute(
                "DELETE FROM bots WHERE id=? AND user_id=?",
                (bot_id, user_id)
            )


async def save_channel(user_id, bot_id, chat_id, emojis):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                INSERT INTO channels
                (user_id, bot_id, chat_id, emoji, enabled)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(user_id, bot_id, chat_id)
                DO UPDATE SET emoji=excluded.emoji, enabled=1
            """, (user_id, bot_id, str(chat_id), ",".join(emojis)))


async def get_channels(user_id, bot_id):
    return await db_fetchall("""
        SELECT id, chat_id, emoji, enabled FROM channels
        WHERE user_id=? AND bot_id=?
    """, (user_id, bot_id))


async def add_subscriber(bot_id, user_id):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute("""
                INSERT OR IGNORE INTO bot_subscribers(bot_id, user_id)
                VALUES (?, ?)
            """, (bot_id, user_id))


# ================= MEMBERSHIP =================

def join_keyboard():
    buttons = []
    for name, username in REQUIRED_CHANNELS:
        buttons.append([InlineKeyboardButton(
            text=f"📢 Join {name}",
            url="https://t.me/" + username.lstrip("@")
        )])
    buttons.append([InlineKeyboardButton(
        text="✅ Verify Membership", callback_data="verify"
    )])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def check_membership(bot, user_id):
    for name, username in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(username, user_id)
            if member.status in ("left", "kicked"):
                return False
            if member.status == "restricted" and not getattr(member, "is_member", False):
                return False
        except TelegramAPIError as exc:
            logger.error("Membership check failed %s: %s", username, exc)
            return False
    return True


async def allow_message(message):
    if await check_membership(message.bot, message.from_user.id):
        return True
    await message.answer(
        "🔒 <b>CHANNEL MEMBERSHIP REQUIRED</b>\n\n"
        "Please join all five channels and verify.",
        reply_markup=join_keyboard()
    )
    return False


async def allow_callback(call):
    if await check_membership(call.bot, call.from_user.id):
        return True
    await call.answer("Join all required channels first!", show_alert=True)
    await call.message.answer(
        "🔒 Please join all five channels.",
        reply_markup=join_keyboard()
    )
    return False


# ================= MENUS =================

def main_menu(user_id=None):
    rows = [
        [InlineKeyboardButton(text="🤖 Create New Bot", callback_data="create")],
        [
            InlineKeyboardButton(text="🤖 Channel React Bot", callback_data="reactbots:channel"),
            InlineKeyboardButton(text="👥 Group React Bot", callback_data="reactbots:group")
        ],
        [InlineKeyboardButton(text="📋 My Bots", callback_data="mybots")],
        [InlineKeyboardButton(text="🔑 Add Bot Token", callback_data="addtoken")],
        [InlineKeyboardButton(text="⚙️ Manage Bots", callback_data="mybots")],
        [InlineKeyboardButton(text="ℹ️ Help", callback_data="help")]
    ]
    if user_id is not None and is_admin(user_id):
        rows.append([InlineKeyboardButton(
            text="📢 Broadcast to All Bots", callback_data="broadcast"
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def react_bot_picker_keyboard(kind, bots):
    rows = []
    for bot_id, username, enabled in bots:
        rows.append([InlineKeyboardButton(
            text=f"🤖 @{username} {'🟢' if enabled else '🔴'}",
            callback_data=f"reactbot:{kind}:{bot_id}"
        )])
    rows.append([InlineKeyboardButton(text="🏠 Main Menu", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def destination_slots_keyboard(kind, bot_id):
    rows = []
    for row_start in range(1, 21, 4):
        row = []
        for slot in range(row_start, min(row_start + 4, 21)):
            row.append(InlineKeyboardButton(
                text=f"Add ({slot})",
                callback_data=f"slot:{kind}:{bot_id}:{slot}"
            ))
        rows.append(row)
    rows.append([InlineKeyboardButton(
        text="➕ Add React Faster",
        callback_data=f"fastslot:{kind}:{bot_id}"
    )])
    rows.append([InlineKeyboardButton(
        text="⬅️ Back to Bots", callback_data=f"reactbots:{kind}"
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chat_request_keyboard(kind, request_id):
    is_channel = kind == "channel"
    label = "📢 Select Channel" if is_channel else "👥 Select Group"
    request = KeyboardButtonRequestChat(
        request_id=request_id,
        chat_is_channel=is_channel,
        user_is_administrator=True
    )
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label, request_chat=request)]],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder=label
    )


def bot_keyboard(bot_id, enabled):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚙️ Manage", callback_data=f"manage:{bot_id}")],
        [InlineKeyboardButton(
            text="⏹ Stop Bot" if enabled else "▶️ Start Bot",
            callback_data=f"switch:{bot_id}"
        )],
        [InlineKeyboardButton(text="🗑 Delete Bot", callback_data=f"deletebot:{bot_id}")]
    ])


def manage_keyboard(bot_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Add Channel / Group", callback_data=f"addchannel:{bot_id}")],
        [InlineKeyboardButton(text="📋 My Channels / Groups", callback_data=f"channels:{bot_id}")],
        [InlineKeyboardButton(text="🏠 Main Menu", callback_data="home")]
    ])


def emoji_menu(selected):
    buttons = []
    for emoji in EMOJIS:
        mark = "✅" if emoji in selected else "⬜"
        buttons.append([InlineKeyboardButton(
            text=f"{mark} {emoji}", callback_data=f"pick:{emoji}"
        )])
    buttons.append([InlineKeyboardButton(text="✅ Finish Selection", callback_data="finish")])
    buttons.append([InlineKeyboardButton(text="❌ Cancel", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ================= REACTION HELPERS =================

async def react_to_message(bot, bot_id, message):
    chat_id = str(message.chat.id)
    rows = await db_fetchall("""
        SELECT emoji FROM channels
        WHERE bot_id=? AND chat_id=? AND enabled=1
    """, (bot_id, chat_id))
    emojis = []
    for row in rows:
        emojis.extend([x for x in row[0].split(",") if x])
    if not emojis:
        return
    try:
        await bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[ReactionTypeEmoji(type="emoji", emoji=random.choice(emojis))]
        )
    except TelegramAPIError as exc:
        logger.warning("Reaction failed for bot %s: %s", bot_id, exc)


# ================= CHILD BOT RUNTIME =================

async def start_child_bot(bot_id, token):
    if bot_id in running_bots:
        return True

    bot = Bot(
        token=token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    try:
        await bot.get_me()
        await bot.delete_webhook(drop_pending_updates=True)
        await bot.set_my_commands([
            BotCommand(command="start", description="Start the bot"),
            BotCommand(command="help", description="How to use this bot")
        ])
        child_dp = Dispatcher()
        child_router = Router()

        @child_router.message(CommandStart())
        async def child_start(message: Message):
            if message.from_user:
                await add_subscriber(bot_id, message.from_user.id)
            await message.answer(
                "👋 Welcome! You are now subscribed to updates from this bot."
            )

        @child_router.message(Command("help"))
        async def child_help(message: Message):
            await message.answer(
                "📖 <b>HELP</b>\\n\\n"
                "This bot reacts to posts in its connected channels and "
                "messages in its connected groups.\\n"
                "Use /start to subscribe to owner updates."
            )

        @child_router.channel_post()
        async def child_channel_post(message: Message):
            await react_to_message(message.bot, bot_id, message)

        @child_router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
        async def child_group_message(message: Message):
            if message.from_user and message.from_user.is_bot:
                return
            if message.text and message.text.startswith("/"):
                return
            await react_to_message(message.bot, bot_id, message)

        child_dp.include_router(child_router)

        async def polling():
            try:
                await child_dp.start_polling(bot, handle_signals=False)
            finally:
                await bot.session.close()

        task = asyncio.create_task(polling())
        running_bots[bot_id] = {"bot": bot, "task": task}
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
    runtime["task"].cancel()
    try:
        await runtime["task"]
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Error stopping bot %s", bot_id)


async def start_saved_bots():
    for bot_id, encrypted in await get_all_enabled_bots():
        try:
            await start_child_bot(bot_id, decrypt_token(encrypted))
        except Exception:
            logger.exception("Could not restore child bot %s", bot_id)


# ================= START / VERIFY =================

@router.message(CommandStart())
async def start(message: Message):
    await save_user(message.from_user.id)
    if not await check_membership(message.bot, message.from_user.id):
        await message.answer(
            "🔒 <b>JOIN OUR CHANNELS FIRST</b>\n\n"
            "Join all five channels to use Kalid ReactionBot Maker.",
            reply_markup=join_keyboard()
        )
        return
    await message.answer(
        "🤖 <b>KALID REACTION BOT MAKER</b>\n\n"
        "Create and manage Telegram Reaction Bots.\n\nChoose below:",
        reply_markup=main_menu(message.from_user.id)
    )


@router.callback_query(F.data == "verify")
async def verify(call: CallbackQuery):
    if await check_membership(call.bot, call.from_user.id):
        await call.message.answer(
            "🎉 <b>Verification successful!</b>",
            reply_markup=main_menu(call.from_user.id)
        )
        await call.answer("Verified!")
    else:
        await call.answer("Join all five channels first.", show_alert=True)


# ================= CHANNEL / GROUP REACT SLOT SELECTOR =================

@router.callback_query(F.data.startswith("reactbots:"))
async def choose_react_bot_type(call: CallbackQuery):
    if not await allow_callback(call):
        return
    kind = call.data.split(":", 1)[1]
    if kind not in ("channel", "group"):
        await call.answer("Invalid selection.", show_alert=True)
        return
    bots = await get_user_bots(call.from_user.id)
    if not bots:
        await call.message.answer(
            "📭 First add your reaction bot token using 🔑 Add Bot Token."
        )
        await call.answer()
        return
    title = "CHANNEL REACT BOT" if kind == "channel" else "GROUP REACT BOT"
    await call.message.answer(
        f"🤖 <b>{title}</b>\\n\\nChoose the bot you want to configure:",
        reply_markup=react_bot_picker_keyboard(kind, bots)
    )
    await call.answer()


@router.callback_query(F.data.startswith("reactbot:"))
async def open_destination_slots(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        _, kind, bot_id_text = call.data.split(":")
        bot_id = int(bot_id_text)
    except (ValueError, TypeError):
        await call.answer("Invalid bot.", show_alert=True)
        return
    if kind not in ("channel", "group"):
        await call.answer("Invalid destination type.", show_alert=True)
        return
    record = await get_bot_record(bot_id, call.from_user.id)
    if not record:
        await call.answer("This bot does not belong to you.", show_alert=True)
        return
    if bot_id not in running_bots:
        await call.answer("Start this bot first.", show_alert=True)
        return
    await call.message.answer(
        f"🤖 <b>@{record[3]}</b>\\n\\n"
        "Choose one of the 20 Add buttons. Each button opens Telegram's "
        "chat selector so you can choose your own channel or group.\\n"
        "The selected chat must be one where you are an administrator.",
        reply_markup=destination_slots_keyboard(kind, bot_id)
    )
    await call.answer()


async def request_destination_selection(call: CallbackQuery, kind: str, bot_id: int, slot: int):
    record = await get_bot_record(bot_id, call.from_user.id)
    if not record:
        await call.answer("This bot does not belong to you.", show_alert=True)
        return
    if bot_id not in running_bots:
        await call.answer("Start this bot first.", show_alert=True)
        return
    existing_destinations = await get_channels(call.from_user.id, bot_id)
    if len(existing_destinations) >= 20:
        await call.answer("This bot already has 20 channels/groups. Delete one first.", show_alert=True)
        return

    request_id = random.randint(100000, 2_000_000_000)
    states[call.from_user.id] = {
        "step": "await_chat_shared",
        "bot_id": bot_id,
        "kind": kind,
        "slot": slot,
        "request_id": request_id
    }
    target = "channel" if kind == "channel" else "group"
    await call.message.answer(
        f"📌 <b>Add ({slot if slot else 'Faster'})</b>\\n\\n"
        f"Press the button below and select the {target} you own/manage. "
        "Telegram will only show chats where your account is an administrator.",
        reply_markup=chat_request_keyboard(kind, request_id)
    )
    await call.answer("Select your chat below.")


@router.callback_query(F.data.startswith("slot:"))
async def select_destination_slot(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        _, kind, bot_id_text, slot_text = call.data.split(":")
        bot_id, slot = int(bot_id_text), int(slot_text)
    except (ValueError, TypeError):
        await call.answer("Invalid slot.", show_alert=True)
        return
    if kind not in ("channel", "group") or not 1 <= slot <= 20:
        await call.answer("Invalid slot.", show_alert=True)
        return
    await request_destination_selection(call, kind, bot_id, slot)


@router.callback_query(F.data.startswith("fastslot:"))
async def fast_destination_slot(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        _, kind, bot_id_text = call.data.split(":")
        bot_id = int(bot_id_text)
    except (ValueError, TypeError):
        await call.answer("Invalid bot.", show_alert=True)
        return
    if kind not in ("channel", "group"):
        await call.answer("Invalid destination type.", show_alert=True)
        return
    await request_destination_selection(call, kind, bot_id, 0)


@router.message(F.chat_shared)
async def receive_selected_chat(message: Message):
    user_id = message.from_user.id
    state = states.get(user_id)
    shared = message.chat_shared
    if not state or state.get("step") != "await_chat_shared":
        await message.answer("No active channel/group selection. Start again.")
        return
    if shared.request_id != state.get("request_id"):
        await message.answer("This selection request has expired. Please try again.")
        return

    bot_id = state["bot_id"]
    kind = state["kind"]
    record = await get_bot_record(bot_id, user_id)
    if not record or bot_id not in running_bots:
        states.pop(user_id, None)
        await message.answer("❌ Your bot is not running. Start it and try again.")
        return

    child_bot = running_bots[bot_id]["bot"]
    try:
        chat = await child_bot.get_chat(shared.chat_id)
        me = await child_bot.get_me()
        member = await child_bot.get_chat_member(chat.id, me.id)

        if member.status not in ("administrator", "creator"):
            await message.answer(
                "❌ This bot is not an administrator in the selected chat. "
                "Make it an administrator, then select the chat again."
            )
            return

        expected = ChatType.CHANNEL if kind == "channel" else (ChatType.GROUP, ChatType.SUPERGROUP)
        valid_type = chat.type == expected if kind == "channel" else chat.type in expected
        if not valid_type:
            await message.answer(
                "❌ You selected the wrong chat type. Please choose a "
                + ("channel." if kind == "channel" else "group.")
            )
            return

        state["channel"] = str(chat.id)
        state["channel_title"] = chat.title or str(chat.id)
        state["step"] = "emoji"
        state["selected"] = []
        await message.answer(
            f"✅ Selected: <b>{chat.title or chat.id}</b>\\n"
            "Now choose the reactions:",
            reply_markup=emoji_menu([])
        )
    except TelegramAPIError as exc:
        logger.warning("Chat selection verification failed: %s", exc)
        await message.answer(
            "❌ I could not access this chat. Add the child bot as an "
            "administrator with permission to manage reactions, then try again."
        )


# ================= CREATE / ADD TOKEN =================

@router.callback_query(F.data == "create")
async def create_bot(call: CallbackQuery):
    if not await allow_callback(call):
        return
    await call.message.answer(
        "🤖 <b>CREATE NEW BOT</b>\n\n"
        "1. Open @BotFather.\n2. Send /newbot.\n"
        "3. Follow the instructions and copy your token.\n"
        "4. Return here and press Add Bot Token.\n\n"
        "⚠️ Never share your token with anyone."
    )
    await call.answer()


@router.callback_query(F.data == "addtoken")
async def add_token(call: CallbackQuery):
    if not await allow_callback(call):
        return
    rows = await get_user_bots(call.from_user.id)
    if is_admin(call.from_user.id) and len(rows) >= OWNER_MAX_BOTS:
        await call.answer("Owner limit: maximum 20 bots.", show_alert=True)
        return
    states[call.from_user.id] = {"step": "token"}
    await call.message.answer(
        "🔑 <b>ADD BOT TOKEN</b>\n\n"
        "Paste the token from @BotFather.\n"
        "Your token will be stored encrypted."
    )
    await call.answer()


@router.message(F.text & ~F.text.startswith("/"))
async def receive_text(message: Message):
    if not await allow_message(message):
        return
    user_id = message.from_user.id
    state = states.get(user_id)
    if not state:
        return

    if state.get("step") == "token":
        token = message.text.strip()
        if ":" not in token or len(token) < 20:
            await message.answer("❌ This does not look like a valid bot token.")
            return
        test_bot = Bot(token=token)
        try:
            info = await test_bot.get_me()
            username = info.username
            await test_bot.session.close()

            if BOT_TOKEN and token == BOT_TOKEN:
                await message.answer("❌ You cannot add the Maker bot as a child bot.")
                return

            existing = await get_user_bots(user_id)
            if is_admin(user_id) and len(existing) >= OWNER_MAX_BOTS:
                states.pop(user_id, None)
                await message.answer("⛔ You have reached the 20-bot owner limit.")
                return
            if any(row[1].lower() == username.lower() for row in existing):
                await message.answer(f"⚠️ @{username} is already added to your account.")
                states.pop(user_id, None)
                return

            await save_bot(user_id, token, username)
            states.pop(user_id, None)
            user_bots = await get_user_bots(user_id)
            new_bot = next((b for b in user_bots if b[1] == username), None)
            if new_bot:
                started = await start_child_bot(new_bot[0], token)
                if not started:
                    await set_bot_status(new_bot[0], user_id, 0)

            await message.answer(
                "✅ <b>BOT ADDED SUCCESSFULLY!</b>\n\n"
                f"🤖 Bot: @{username}\n"
                "Open My Bots to configure channels or groups.",
                reply_markup=main_menu(user_id)
            )
        except TelegramAPIError:
            await test_bot.session.close()
            await message.answer("❌ Invalid token or Telegram connection error. Try again.")
        except Exception:
            await test_bot.session.close()
            logger.exception("Token processing error")
            await message.answer("❌ Could not add this bot. Please try again.")
        return

    if state.get("step") == "channel":
        destination = message.text.strip()
        if not (destination.startswith("@") or destination.lstrip("-").isdigit()):
            await message.answer("❌ Invalid destination. Send @channelusername or a numeric chat ID.")
            return
        bot_id = state["bot_id"]
        record = await get_bot_record(bot_id, user_id)
        if not record:
            states.pop(user_id, None)
            await message.answer("❌ Bot not found.")
            return
        if bot_id not in running_bots:
            await message.answer("⏹ This bot is stopped. Start it first.")
            return
        child_bot = running_bots[bot_id]["bot"]
        try:
            chat = await child_bot.get_chat(destination)
            me = await child_bot.get_me()
            member = await child_bot.get_chat_member(chat.id, me.id)
            if member.status not in ("administrator", "creator"):
                await message.answer(
                    "❌ This bot must be an administrator in that channel/group."
                )
                return
            if chat.type not in (ChatType.CHANNEL, ChatType.GROUP, ChatType.SUPERGROUP):
                await message.answer("❌ Only channels and groups are supported.")
                return
            state["channel"] = str(chat.id)
            state["channel_title"] = chat.title or destination
            state["step"] = "emoji"
            state["selected"] = []
            await message.answer(
                "❤️ <b>SELECT REACTIONS</b>\n\n"
                f"Destination: {chat.title or destination}\n"
                "Choose your emojis:",
                reply_markup=emoji_menu([])
            )
        except TelegramAPIError as exc:
            logger.warning("Destination check failed: %s", exc)
            await message.answer(
                "❌ Could not access this channel/group. "
                "Check its ID and make the bot an administrator."
            )
        return

    if state.get("step") == "broadcast":
        text = message.text.strip()
        if not text:
            await message.answer("Please send a non-empty message.")
            return
        states[user_id] = {"step": "broadcast_confirm", "kind": "text", "text": text}
        preview = text + PROMO_TEXT
        await message.answer(
            "👀 <b>BROADCAST PREVIEW</b>\n\n" + preview +
            "\n\nSend this message through all registered bots?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Send Broadcast", callback_data="broadcast_send")],
                [InlineKeyboardButton(text="❌ Cancel", callback_data="broadcast_cancel")]
            ])
        )
        return

    if state.get("step") == "broadcast_photo_caption":
        caption = message.text.strip()
        states[user_id] = {
            "step": "broadcast_confirm", "kind": "photo",
            "photo_id": state["photo_id"], "caption": caption
        }
        await message.answer(
            "👀 <b>PHOTO BROADCAST PREVIEW</b>\n\n"
            f"{caption}{PROMO_TEXT}\n\nSend this photo and caption through all registered bots?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Send Broadcast", callback_data="broadcast_send")],
                [InlineKeyboardButton(text="❌ Cancel", callback_data="broadcast_cancel")]
            ])
        )
        return


# ================= EMOJI SELECTION =================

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
        await call.answer("Maximum 6 emojis.", show_alert=True)
        return
    await call.message.edit_reply_markup(reply_markup=emoji_menu(selected))
    await call.answer(f"{len(selected)}/6 selected")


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
        await call.answer("Select at least one emoji.", show_alert=True)
        return
    await save_channel(call.from_user.id, state["bot_id"], state["channel"], selected)
    title, bot_id = state["channel_title"], state["bot_id"]
    states.pop(call.from_user.id, None)
    await call.message.answer(
        "✅ <b>DESTINATION CONNECTED!</b>\n\n"
        f"📢 {title}\n❤️ Reactions: {' '.join(selected)}\n"
        "🟢 Status: Active",
        reply_markup=manage_keyboard(bot_id)
    )
    await call.answer("Connected!")


# ================= MY BOTS / MANAGEMENT =================

@router.callback_query(F.data == "mybots")
async def my_bots(call: CallbackQuery):
    if not await allow_callback(call):
        return
    rows = await get_user_bots(call.from_user.id)
    if not rows:
        await call.message.answer(
            "📭 You have not added any bots yet.",
            reply_markup=main_menu(call.from_user.id)
        )
        await call.answer()
        return
    await call.message.answer("📋 <b>MY BOTS</b>\nChoose a bot:")
    for bot_id, username, enabled in rows:
        running = bot_id in running_bots and bool(enabled)
        await call.message.answer(
            f"🤖 <b>@{username}</b>\nStatus: {'🟢 Running' if running else '🔴 Stopped'}",
            reply_markup=bot_keyboard(bot_id, running)
        )
    await call.answer()


@router.callback_query(F.data.startswith("manage:"))
async def manage_bot(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        bot_id = int(call.data.split(":")[1])
    except ValueError:
        await call.answer("Invalid bot.", show_alert=True)
        return
    record = await get_bot_record(bot_id, call.from_user.id)
    if not record:
        await call.answer("Bot not found.", show_alert=True)
        return
    await call.message.answer(
        f"⚙️ <b>MANAGE @{record[3]}</b>\nChoose an action:",
        reply_markup=manage_keyboard(bot_id)
    )
    await call.answer()


@router.callback_query(F.data.startswith("addchannel:"))
async def add_channel(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        bot_id = int(call.data.split(":")[1])
    except ValueError:
        await call.answer("Invalid bot.", show_alert=True)
        return
    if not await get_bot_record(bot_id, call.from_user.id):
        await call.answer("Bot not found.", show_alert=True)
        return
    if bot_id not in running_bots:
        await call.answer("Start the bot first.", show_alert=True)
        return
    states[call.from_user.id] = {"step": "channel", "bot_id": bot_id}
    await call.message.answer(
        "📢 <b>ADD CHANNEL OR GROUP</b>\n\n"
        "Send @channelusername, @groupusername, or numeric chat ID.\n"
        "Make sure your bot is an administrator there."
    )
    await call.answer()


@router.callback_query(F.data.startswith("channels:"))
async def show_channels(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        bot_id = int(call.data.split(":")[1])
    except ValueError:
        await call.answer("Invalid bot.", show_alert=True)
        return
    if not await get_bot_record(bot_id, call.from_user.id):
        await call.answer("Bot not found.", show_alert=True)
        return
    rows = await get_channels(call.from_user.id, bot_id)
    if not rows:
        await call.message.answer("📭 No channels/groups connected.")
        await call.answer()
        return
    for row_id, chat_id, emoji_text, enabled in rows:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="⏹ Stop Destination" if enabled else "▶️ Start Destination",
                callback_data=f"toggle:{row_id}"
            )],
            [InlineKeyboardButton(text="🗑 Delete Destination", callback_data=f"delete:{row_id}")]
        ])
        await call.message.answer(
            f"📢 <code>{chat_id}</code>\n❤️ {emoji_text.replace(',', ' ')}\n"
            f"Status: {'🟢 Active' if enabled else '🔴 Stopped'}",
            reply_markup=keyboard
        )
    await call.answer()


@router.callback_query(F.data.startswith("switch:"))
async def switch_bot(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        bot_id = int(call.data.split(":")[1])
    except ValueError:
        await call.answer("Invalid bot.")
        return
    record = await get_bot_record(bot_id, call.from_user.id)
    if not record:
        await call.answer("Bot not found.")
        return
    if bot_id in running_bots:
        await stop_child_bot(bot_id)
        await set_bot_status(bot_id, call.from_user.id, 0)
        await call.answer("Bot stopped.")
    else:
        try:
            token = decrypt_token(record[2])
        except Exception:
            await call.answer("Could not decrypt token.", show_alert=True)
            return
        if await start_child_bot(bot_id, token):
            await set_bot_status(bot_id, call.from_user.id, 1)
            await call.answer("Bot started.")
        else:
            await call.answer("Could not start bot.", show_alert=True)
    await my_bots(call)


@router.callback_query(F.data.startswith("deletebot:"))
async def delete_bot(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        bot_id = int(call.data.split(":")[1])
    except ValueError:
        await call.answer("Invalid bot.")
        return
    record = await get_bot_record(bot_id, call.from_user.id)
    if not record:
        await call.answer("Bot not found.")
        return
    await stop_child_bot(bot_id)
    await delete_bot_record(bot_id, call.from_user.id)
    await call.message.answer(
        f"🗑 <b>BOT DELETED</b>\n@{record[3]} has been deleted.",
        reply_markup=main_menu(call.from_user.id)
    )
    await call.answer("Deleted.")


@router.callback_query(F.data.startswith("toggle:"))
async def toggle_channel(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        row_id = int(call.data.split(":")[1])
    except ValueError:
        await call.answer("Invalid destination.")
        return
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            row = con.execute(
                "SELECT enabled FROM channels WHERE id=? AND user_id=?",
                (row_id, call.from_user.id)
            ).fetchone()
            if row:
                con.execute(
                    "UPDATE channels SET enabled=? WHERE id=? AND user_id=?",
                    (0 if row[0] else 1, row_id, call.from_user.id)
                )
    await call.answer("Destination status updated.")
    await call.message.answer("✅ Destination status updated.")


@router.callback_query(F.data.startswith("delete:"))
async def delete_channel(call: CallbackQuery):
    if not await allow_callback(call):
        return
    try:
        row_id = int(call.data.split(":")[1])
    except ValueError:
        await call.answer("Invalid destination.")
        return
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute(
                "DELETE FROM channels WHERE id=? AND user_id=?",
                (row_id, call.from_user.id)
            )
    await call.message.edit_text("🗑 Destination deleted.")
    await call.answer("Deleted.")


# ================= MAIN BOT CHANNEL REACTIONS =================

@router.channel_post()
async def main_channel_post(message: Message):
    await react_to_message(message.bot, 0, message)


# ================= BROADCAST (OWNER ONLY) =================

def broadcast_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Send Text", callback_data="broadcast_text")],
        [InlineKeyboardButton(text="🖼 Send Photo", callback_data="broadcast_photo")],
        [InlineKeyboardButton(text="🏠 Main Menu", callback_data="home")]
    ])


@router.callback_query(F.data == "broadcast")
async def broadcast_start(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Admin only.", show_alert=True)
        return
    if not await allow_callback(call):
        return
    states.pop(call.from_user.id, None)
    await call.message.answer(
        "📢 <b>BROADCAST TO ALL BOTS</b>\n\n"
        "Choose whether to send text or a photo with caption.\n"
        "The Maker username will be added to the end.",
        reply_markup=broadcast_keyboard()
    )
    await call.answer()


@router.callback_query(F.data == "broadcast_text")
async def broadcast_text_start(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Admin only.", show_alert=True)
        return
    states[call.from_user.id] = {"step": "broadcast"}
    await call.message.answer("✍️ Send the broadcast text now.")
    await call.answer()


@router.callback_query(F.data == "broadcast_photo")
async def broadcast_photo_start(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Admin only.", show_alert=True)
        return
    states[call.from_user.id] = {"step": "broadcast_photo"}
    await call.message.answer("🖼 Send the photo now. You can add a caption.")
    await call.answer()


@router.message(F.photo)
async def receive_broadcast_photo(message: Message):
    user_id = message.from_user.id
    if not is_admin(user_id):
        return
    state = states.get(user_id)
    if not state or state.get("step") != "broadcast_photo":
        return
    photo_id = message.photo[-1].file_id
    caption = (message.caption or "").strip()
    states[user_id] = {
        "step": "broadcast_confirm",
        "kind": "photo",
        "photo_id": photo_id,
        "caption": caption
    }
    await message.answer_photo(
        photo=photo_id,
        caption=(caption + PROMO_TEXT).strip(),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Send Broadcast", callback_data="broadcast_send")],
            [InlineKeyboardButton(text="❌ Cancel", callback_data="broadcast_cancel")]
        ])
    )


@router.callback_query(F.data == "broadcast_cancel")
async def broadcast_cancel(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Admin only.", show_alert=True)
        return
    states.pop(call.from_user.id, None)
    await call.message.answer("❌ Broadcast cancelled.", reply_markup=main_menu(call.from_user.id))
    await call.answer("Cancelled.")


@router.callback_query(F.data == "broadcast_send")
async def broadcast_send(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Admin only.", show_alert=True)
        return
    state = states.get(call.from_user.id)
    if not state or state.get("step") != "broadcast_confirm":
        await call.answer("No broadcast is waiting.", show_alert=True)
        return

    # Freeze state to prevent accidental double-click sends.
    payload = dict(state)
    states.pop(call.from_user.id, None)
    await call.answer("Broadcast started. Please wait.")
    status_message = await call.message.answer("⏳ Broadcast is running...")

    bots = await get_all_bots()
    success = 0
    failed = 0
    total = 0

    for bot_id, owner_id, encrypted, username, enabled in bots:
        try:
            token = decrypt_token(encrypted)
            sender = Bot(
                token=token,
                default=DefaultBotProperties(parse_mode=ParseMode.HTML)
            )
        except Exception:
            logger.exception("Cannot decrypt broadcast bot %s", bot_id)
            failed += 1
            continue

        try:
            # Subscribers must have started that specific child bot.
            subscribers = await db_fetchall(
                "SELECT user_id FROM bot_subscribers WHERE bot_id=?",
                (bot_id,)
            )
            destinations = {str(row[0]) for row in subscribers}

            # Broadcast to all configured active channels/groups.
            configured = await db_fetchall("""
                SELECT chat_id FROM channels
                WHERE bot_id=? AND enabled=1
            """, (bot_id,))
            destinations.update(str(row[0]) for row in configured)

            for destination in destinations:
                total += 1
                try:
                    if payload["kind"] == "photo":
                        caption = (payload.get("caption", "") + PROMO_TEXT).strip()
                        await sender.send_photo(
                            chat_id=int(destination),
                            photo=payload["photo_id"],
                            caption=caption[:1024] if caption else PROMO_TEXT.strip()
                        )
                    else:
                        text = payload["text"] + PROMO_TEXT
                        await sender.send_message(
                            chat_id=int(destination),
                            text=text
                        )
                    success += 1
                except (TelegramAPIError, ValueError) as exc:
                    failed += 1
                    logger.warning(
                        "Broadcast failed bot=%s target=%s: %s",
                        bot_id, destination, exc
                    )
                await asyncio.sleep(0.05)
        finally:
            await sender.session.close()

    await status_message.edit_text(
        "📊 <b>BROADCAST FINISHED</b>\n\n"
        f"✅ Successful: {success}\n"
        f"❌ Failed: {failed}\n"
        f"📨 Total targets: {total}\n\n"
        "👉 @kalid_reactionbot 👈"
    )


# ================= HELP / HOME / ADMIN =================

@router.message(Command("help"))
async def help_command(message: Message):
    if not await allow_message(message):
        return
    await message.answer(
        "📖 <b>KALID REACTION BOT MAKER HELP</b>\n\n"
        "1. Create a bot using @BotFather.\n"
        "2. Add its token here.\n"
        "3. Open My Bots and select Manage.\n"
        "4. Add a channel or group where the bot is admin.\n"
        "5. Select reactions.\n\n"
        "For private broadcast messages, users must first press /start "
        "in each child bot."
    )


@router.callback_query(F.data == "help")
async def help_button(call: CallbackQuery):
    if not await allow_callback(call):
        return
    await call.message.answer(
        "📖 <b>HELP</b>\n\n"
        "Create a bot with @BotFather, add its token, then add your "
        "channel or group and choose reaction emojis.\n"
        "The child bot must be an administrator in each destination."
    )
    await call.answer()


@router.callback_query(F.data == "home")
async def home(call: CallbackQuery):
    if not await allow_callback(call):
        return
    states.pop(call.from_user.id, None)
    await call.message.answer(
        "🏠 <b>KALID REACTION BOT MAKER</b>",
        reply_markup=main_menu(call.from_user.id)
    )
    await call.answer()


@router.message(Command("admin"))
async def admin_panel(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Admin only.")
        return
    if not await allow_message(message):
        return
    users = (await db_fetchall("SELECT COUNT(*) FROM users"))[0][0]
    bots = (await db_fetchall("SELECT COUNT(*) FROM bots"))[0][0]
    destinations = (await db_fetchall("SELECT COUNT(*) FROM channels"))[0][0]
    subscribers = (await db_fetchall("SELECT COUNT(*) FROM bot_subscribers"))[0][0]
    await message.answer(
        "👨‍💻 <b>ADMIN PANEL</b>\n\n"
        f"👥 Users: {users}\n🤖 Created Bots: {bots}\n"
        f"📢 Channels / Groups: {destinations}\n"
        f"🔔 Child-bot subscribers: {subscribers}",
        reply_markup=main_menu(message.from_user.id)
    )


# ================= RUNNER / FASTAPI =================

async def run_bot():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing!")
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Start Kalid ReactionBot Maker"),
            BotCommand(command="help", description="How to use the maker"),
            BotCommand(command="admin", description="Owner statistics")
        ])
        await bot.delete_webhook(drop_pending_updates=True)
        await start_saved_bots()
        await dp.start_polling(bot)
    finally:
        for bot_id in list(running_bots.keys()):
            await stop_child_bot(bot_id)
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
        "service": "Kalid ReactionBot Maker",
        "multi_bot": True,
        "reaction_bot": True,
        "broadcast": True,
        "group_reactions": True
    }
