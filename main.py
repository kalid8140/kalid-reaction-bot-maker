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
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReactionTypeEmoji, BotCommand, ChatMemberUpdated
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatType
from aiogram.exceptions import TelegramAPIError
from cryptography.fernet import Fernet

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
PROMO_TEXT = "\n\n👉 @kalid_reactionbot 👈"
MAX_SLOTS = 20

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("kalid-reaction-maker")

router = Router()
dp = Dispatcher()
dp.include_router(router)

# User conversation states and running child bot processes
states = {}
running_bots = {}  # key: "slot-1", value: {"bot": Bot, "task": Task}
db_lock = asyncio.Lock()


# ================= ENCRYPTION =================

def cipher():
    if not ENCRYPTION_KEY:
        raise RuntimeError("BOT_TOKEN_ENCRYPTION_KEY is missing")
    return Fernet(ENCRYPTION_KEY.encode())


def encrypt_token(token):
    return cipher().encrypt(token.encode()).decode()


def decrypt_token(token):
    return cipher().decrypt(token.encode()).decode()


def is_owner(user_id):
    return user_id in ADMIN_IDS


# ================= DATABASE =================

def init_db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)

    with sqlite3.connect(DB_PATH) as con:
        con.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY)")
        con.execute("""
            CREATE TABLE IF NOT EXISTS bot_slots (
                slot INTEGER PRIMARY KEY,
                token TEXT NOT NULL,
                username TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS slot_chats (
                slot INTEGER NOT NULL,
                chat_id TEXT NOT NULL,
                chat_type TEXT NOT NULL,
                title TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(slot, chat_id)
            )
        """)
        # Keep the original tables so existing project data is not discarded.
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
        con.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                bot_id INTEGER NOT NULL DEFAULT 0,
                chat_id TEXT NOT NULL,
                emoji TEXT NOT NULL DEFAULT '👍',
                enabled INTEGER DEFAULT 1,
                UNIQUE(user_id, bot_id, chat_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS bot_subscribers (
                bot_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY(bot_id, user_id)
            )
        """)


async def db_all(sql, params=()):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            return con.execute(sql, params).fetchall()


async def db_one(sql, params=()):
    rows = await db_all(sql, params)
    return rows[0] if rows else None


async def db_exec(sql, params=()):
    async with db_lock:
        with sqlite3.connect(DB_PATH) as con:
            con.execute(sql, params)


async def save_user(user_id):
    await db_exec("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))


async def save_slot(slot, token, username):
    await db_exec("""
        INSERT INTO bot_slots(slot, token, username, enabled)
        VALUES (?, ?, ?, 1)
        ON CONFLICT(slot) DO UPDATE SET
            token=excluded.token, username=excluded.username, enabled=1
    """, (slot, encrypt_token(token), username))


async def get_slots():
    return await db_all(
        "SELECT slot, token, username, enabled FROM bot_slots ORDER BY slot"
    )


async def get_slot(slot):
    return await db_one(
        "SELECT slot, token, username, enabled FROM bot_slots WHERE slot=?",
        (slot,)
    )


async def save_slot_chat(slot, chat):
    await db_exec("""
        INSERT INTO slot_chats(slot, chat_id, chat_type, title, enabled)
        VALUES (?, ?, ?, ?, 1)
        ON CONFLICT(slot, chat_id) DO UPDATE SET
            chat_type=excluded.chat_type, title=excluded.title, enabled=1
    """, (slot, str(chat.id), chat.type, chat.title or str(chat.id)))


async def get_slot_chats(slot):
    return await db_all("""
        SELECT chat_id, chat_type, title, enabled
        FROM slot_chats WHERE slot=? ORDER BY title
    """, (slot,))


# ================= MEMBERSHIP =================

def join_keyboard():
    rows = []
    for name, username in REQUIRED_CHANNELS:
        rows.append([InlineKeyboardButton(
            text=f"📢 Join {name}",
            url=f"https://t.me/{username.lstrip('@')}"
        )])
    rows.append([InlineKeyboardButton(
        text="✅ Verify Membership", callback_data="verify"
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def check_membership(bot, user_id):
    for name, username in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(username, user_id)
            if member.status in ("left", "kicked"):
                return False
            if member.status == "restricted" and not getattr(member, "is_member", False):
                return False
        except TelegramAPIError as exc:
            logger.warning("Membership check failed in %s: %s", username, exc)
            return False
    return True


async def require_membership_message(message):
    if await check_membership(message.bot, message.from_user.id):
        return True
    await message.answer(
        "🔒 <b>JOIN ALL FIVE CHANNELS FIRST</b>\n\n"
        "Join the five channels below, then press Verify Membership.",
        reply_markup=join_keyboard()
    )
    return False


async def require_membership_callback(call):
    if await check_membership(call.bot, call.from_user.id):
        return True
    await call.answer("Please join all five channels first.", show_alert=True)
    await call.message.answer(
        "🔒 Join all five channels, then verify.",
        reply_markup=join_keyboard()
    )
    return False


# ================= KEYBOARDS =================

def owner_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧩 Configure Bot Slots (1–20)", callback_data="owner_slots")],
        [InlineKeyboardButton(text="📋 View Configured Bots", callback_data="owner_list")],
        [InlineKeyboardButton(text="📢 Broadcast to All Bots", callback_data="broadcast")],
        [InlineKeyboardButton(text="ℹ️ Help", callback_data="help")]
    ])


def slots_admin_keyboard():
    rows = []
    for start in range(1, 21, 2):
        row = []
        for slot in range(start, min(start + 2, 21)):
            row.append(InlineKeyboardButton(
                text=f"Add / Replace {slot}",
                callback_data=f"setslot:{slot}"
            ))
        rows.append(row)
    rows.append([InlineKeyboardButton(text="⬅️ Main Menu", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def public_bot_links_keyboard(slots):
    """Each configured slot has a Channel deep-link and a Group deep-link."""
    rows = []
    for slot, encrypted, username, enabled in slots:
        if not enabled:
            continue
        rows.append([
            InlineKeyboardButton(
                text=f"📢 Add {slot}",
                url=f"https://t.me/{username}?startchannel=true"
            ),
            InlineKeyboardButton(
                text=f"👥 Add {slot}",
                url=f"https://t.me/{username}?startgroup=true"
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def child_welcome_keyboard(slots):
    rows = []
    for slot, encrypted, username, enabled in slots:
        if enabled:
            rows.append([
                InlineKeyboardButton(
                    text=f"📢 Add {slot}",
                    url=f"https://t.me/{username}?startchannel=true"
                ),
                InlineKeyboardButton(
                    text=f"👥 Add {slot}",
                    url=f"https://t.me/{username}?startgroup=true"
                )
            ])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def emoji_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=e, callback_data=f"emoji:{e}") for e in EMOJIS[:3]],
        [InlineKeyboardButton(text=e, callback_data=f"emoji:{e}") for e in EMOJIS[3:]]
    ])


# ================= REACTION ENGINE =================

async def react_for_slot(bot, slot, message):
    chat_id = str(message.chat.id)
    row = await db_one("""
        SELECT enabled FROM slot_chats
        WHERE slot=? AND chat_id=?
    """, (slot, chat_id))
    if not row or not row[0]:
        return
    # Per-chat reaction can be adjusted later; random choice keeps reactions active.
    try:
        await bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[ReactionTypeEmoji(
                type="emoji", emoji=random.choice(EMOJIS)
            )]
        )
    except TelegramAPIError as exc:
        logger.warning("Reaction failed for slot %s, chat %s: %s", slot, chat_id, exc)


# ================= CHILD BOT PROCESS =================

async def start_slot_bot(slot, token):
    key = f"slot-{slot}"
    if key in running_bots:
        return True

    child_bot = Bot(
        token=token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    try:
        me = await child_bot.get_me()
        await child_bot.delete_webhook(drop_pending_updates=True)
        await child_bot.set_my_commands([
            BotCommand(command="start", description="Start this reaction bot"),
            BotCommand(command="help", description="How to use this bot")
        ])

        child_dp = Dispatcher()
        child_router = Router()

        @child_router.message(CommandStart())
        async def child_start(message: Message):
            if not await check_membership(child_bot, message.from_user.id):
                await message.answer(
                    "🔒 <b>JOIN OUR FIVE CHANNELS FIRST</b>\n\n"
                    "You must join all five Kalid channels to use this bot.",
                    reply_markup=join_keyboard()
                )
                return

            await db_exec(
                "INSERT OR IGNORE INTO bot_subscribers(bot_id, user_id) VALUES (?, ?)",
                (slot, message.from_user.id)
            )
            slots = await get_slots()
            keyboard = child_welcome_keyboard(slots)
            text = (
                "✅ <b>Membership verified!</b>\n\n"
                "Add all bots to your channel and make admin. "
                "Then they will automatically react to all the posts of your Channel."
                "\n\n📢 <b>Choose a bot below:</b>"
            )
            if keyboard:
                await message.answer(text, reply_markup=keyboard)
            else:
                await message.answer(
                    text + "\n\n⚠️ No reaction bots have been configured yet."
                )

        @child_router.callback_query(F.data == "verify")
        async def child_verify(call: CallbackQuery):
            if await check_membership(child_bot, call.from_user.id):
                slots = await get_slots()
                await call.message.answer(
                    "✅ <b>Membership verified!</b>\n\n"
                    "Add all bots to your channel and make admin. "
                    "Then they will automatically react to all the posts of your Channel.",
                    reply_markup=child_welcome_keyboard(slots)
                )
                await call.answer("Verified!")
            else:
                await call.answer("Join all five channels first.", show_alert=True)

        @child_router.message(Command("help"))
        async def child_help(message: Message):
            await message.answer(
                "📖 <b>HOW TO USE</b>\n\n"
                "1. Join all five required channels.\n"
                "2. Press /start and verify membership.\n"
                "3. Choose Add 1–20 for a channel or group.\n"
                "4. Add the selected reaction bot and promote it to administrator.\n\n"
                "The bot reacts automatically to new posts/messages in chats "
                "where it has been added as administrator."
            )

        @child_router.my_chat_member()
        async def child_added_to_chat(event: ChatMemberUpdated):
            new_status = event.new_chat_member.status
            if new_status in ("administrator", "creator"):
                if event.chat.type in (ChatType.CHANNEL, ChatType.GROUP, ChatType.SUPERGROUP):
                    await save_slot_chat(slot, event.chat)
                    logger.info("Slot %s added as admin to %s", slot, event.chat.id)

        @child_router.channel_post()
        async def child_channel_post(message: Message):
            await react_for_slot(child_bot, slot, message)

        @child_router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
        async def child_group_message(message: Message):
            if message.from_user and message.from_user.is_bot:
                return
            if message.text and message.text.startswith("/"):
                return
            await react_for_slot(child_bot, slot, message)

        child_dp.include_router(child_router)

        async def polling():
            try:
                await child_dp.start_polling(child_bot, handle_signals=False)
            finally:
                await child_bot.session.close()

        task = asyncio.create_task(polling())
        running_bots[key] = {"bot": child_bot, "task": task, "username": me.username}
        logger.info("Reaction slot %s (@%s) started", slot, me.username)
        return True
    except Exception:
        await child_bot.session.close()
        logger.exception("Could not start reaction slot %s", slot)
        return False


async def stop_slot_bot(slot):
    key = f"slot-{slot}"
    runtime = running_bots.pop(key, None)
    if runtime:
        runtime["task"].cancel()
        try:
            await runtime["task"]
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Error stopping slot %s", slot)


async def start_saved_slots():
    for slot, encrypted, username, enabled in await get_slots():
        if not enabled:
            continue
        try:
            await start_slot_bot(slot, decrypt_token(encrypted))
        except Exception:
            logger.exception("Could not restore slot %s", slot)


# ================= MAIN MAKER COMMANDS =================

@router.message(CommandStart())
async def maker_start(message: Message):
    await save_user(message.from_user.id)
    if not await require_membership_message(message):
        return
    if is_owner(message.from_user.id):
        await message.answer(
            "🤖 <b>KALID REACTION BOT MAKER</b>\n\n"
            "Owner Control Panel\n"
            "Configure your 20 reaction-bot slots below.",
            reply_markup=owner_menu()
        )
    else:
        slots = await get_slots()
        keyboard = child_welcome_keyboard(slots)
        await message.answer(
            "🤖 <b>KALID REACTION BOT MAKER</b>\n\n"
            "Join the required channels, then choose a reaction bot.",
            reply_markup=keyboard
        )


@router.callback_query(F.data == "verify")
async def maker_verify(call: CallbackQuery):
    if not await require_membership_callback(call):
        return
    await call.message.answer(
        "🎉 <b>Membership verified!</b>",
        reply_markup=owner_menu() if is_owner(call.from_user.id) else None
    )
    await call.answer("Verified!")


@router.callback_query(F.data == "owner_slots")
async def owner_slots(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True)
        return
    if not await require_membership_callback(call):
        return
    await call.message.answer(
        "🧩 <b>BOT SLOTS 1–20</b>\n\n"
        "Choose a slot. Then send that bot's token from @BotFather. "
        "The token is stored encrypted.",
        reply_markup=slots_admin_keyboard()
    )
    await call.answer()


@router.callback_query(F.data.startswith("setslot:"))
async def owner_set_slot(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True)
        return
    if not await require_membership_callback(call):
        return
    try:
        slot = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer("Invalid slot.", show_alert=True)
        return
    if not 1 <= slot <= MAX_SLOTS:
        await call.answer("Invalid slot.", show_alert=True)
        return
    states[call.from_user.id] = {"step": "slot_token", "slot": slot}
    await call.message.answer(
        f"🔑 <b>CONFIGURE ADD ({slot})</b>\n\n"
        "Send the bot token created with @BotFather.\n"
        "This will add or replace the bot in this slot."
    )
    await call.answer()


@router.callback_query(F.data == "owner_list")
async def owner_list(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True)
        return
    slots = await get_slots()
    if not slots:
        await call.message.answer("No bot slots configured yet.")
    else:
        lines = ["📋 <b>CONFIGURED REACTION BOTS</b>\n"]
        for slot, encrypted, username, enabled in slots:
            status = "🟢 Running" if f"slot-{slot}" in running_bots else "🔴 Stopped"
            lines.append(f"Add ({slot}) — @{username} — {status}")
        await call.message.answer("\n".join(lines), reply_markup=slots_admin_keyboard())
    await call.answer()


@router.message(F.text & ~F.text.startswith("/"))
async def maker_text(message: Message):
    user_id = message.from_user.id
    state = states.get(user_id)
    if not state:
        return
    if state.get("step") != "slot_token":
        return
    if not is_owner(user_id):
        states.pop(user_id, None)
        await message.answer("⛔ Owner only.")
        return

    token = message.text.strip()
    if ":" not in token or len(token) < 25:
        await message.answer("❌ Token format is not valid. Send the token again.")
        return

    test_bot = Bot(token=token)
    try:
        info = await test_bot.get_me()
        username = info.username
        if not username:
            await message.answer("❌ Could not read this bot username.")
            return
        if token == BOT_TOKEN:
            await message.answer("❌ You cannot use the Maker bot as a reaction bot.")
            return

        # Prevent the same bot being assigned to two different slots.
        existing = await db_all(
            "SELECT slot, username FROM bot_slots WHERE username=? AND slot<>?",
            (username, state["slot"])
        )
        if existing:
            await message.answer(
                f"⚠️ @{username} is already assigned to Add ({existing[0][0]})."
            )
            return

        slot = state["slot"]
        await save_slot(slot, token, username)
        await stop_slot_bot(slot)
        started = await start_slot_bot(slot, token)
        states.pop(user_id, None)
        if started:
            await message.answer(
                f"✅ <b>ADD ({slot}) CONFIGURED</b>\n\n"
                f"🤖 @{username}\n"
                "The bot is now running. Users will see its Add button "
                "after they pass the five-channel membership check.",
                reply_markup=owner_menu()
            )
        else:
            await message.answer(
                f"⚠️ Token saved for Add ({slot}), but the bot could not start. "
                "Check the Render logs and token."
            )
    except TelegramAPIError:
        await message.answer("❌ Invalid bot token or Telegram connection error.")
    except Exception:
        logger.exception("Could not configure slot")
        await message.answer("❌ Could not configure this bot. Check Render logs.")
    finally:
        await test_bot.session.close()


@router.callback_query(F.data == "home")
async def maker_home(call: CallbackQuery):
    if not await require_membership_callback(call):
        return
    states.pop(call.from_user.id, None)
    await call.message.answer(
        "🏠 <b>KALID REACTION BOT MAKER</b>",
        reply_markup=owner_menu() if is_owner(call.from_user.id) else None
    )
    await call.answer()


# ================= BROADCAST (OWNER ONLY) =================

@router.callback_query(F.data == "broadcast")
async def broadcast_start(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True)
        return
    if not await require_membership_callback(call):
        return
    await call.message.answer(
        "📢 Choose the broadcast type.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✍️ Send Text", callback_data="broadcast_text")],
            [InlineKeyboardButton(text="🖼 Send Photo", callback_data="broadcast_photo")]
        ])
    )
    await call.answer()


@router.message(F.text & ~F.text.startswith("/"))
async def broadcast_text_handler(message: Message):
    if not is_owner(message.from_user.id):
        return
    state = states.get(message.from_user.id)
    if not state or state.get("step") != "broadcast":
        return
    text = message.text.strip()
    if not text:
        await message.answer("Send a non-empty message.")
        return
    states[message.from_user.id] = {"step": "broadcast_confirm", "text": text}
    await message.answer(
        "👀 <b>PREVIEW</b>\n\n" + text + PROMO_TEXT +
        "\n\nSend to all subscribers?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Send", callback_data="broadcast_send")],
            [InlineKeyboardButton(text="❌ Cancel", callback_data="broadcast_cancel")]
        ])
    )


@router.callback_query(F.data == "broadcast_cancel")
async def broadcast_cancel(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True)
        return
    states.pop(call.from_user.id, None)
    await call.message.answer("Broadcast cancelled.", reply_markup=owner_menu())
    await call.answer("Cancelled")


@router.callback_query(F.data == "broadcast_send")
async def broadcast_send(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True)
        return
    state = states.get(call.from_user.id)
    if not state or state.get("step") != "broadcast_confirm":
        await call.answer("No broadcast waiting.", show_alert=True)
        return
    payload = dict(state)
    states.pop(call.from_user.id, None)
    await call.answer("Broadcast started")
    status = await call.message.answer("⏳ Sending broadcast...")
    success = failed = total = 0

    for slot, encrypted, username, enabled in await get_slots():
        if not enabled:
            continue
        try:
            sender = Bot(
                token=decrypt_token(encrypted),
                default=DefaultBotProperties(parse_mode=ParseMode.HTML)
            )
        except Exception:
            failed += 1
            continue
        try:
            # Subscribers are recorded by each child bot when they use /start.
            subscribers = await db_all(
                "SELECT user_id FROM bot_subscribers WHERE bot_id=?",
                (slot,)
            )
            for (user_id,) in subscribers:
                total += 1
                try:
                    if payload.get("kind") == "photo":
                        caption = (payload.get("caption", "") + PROMO_TEXT).strip()
                        await sender.send_photo(
                            user_id, payload["photo_id"],
                            caption=caption[:1024] if caption else PROMO_TEXT.strip()
                        )
                    else:
                        await sender.send_message(
                            user_id, payload["text"] + PROMO_TEXT
                        )
                    success += 1
                except TelegramAPIError:
                    failed += 1
                await asyncio.sleep(0.04)
        finally:
            await sender.session.close()

    await status.edit_text(
        "📊 <b>BROADCAST FINISHED</b>\n\n"
        f"✅ Successful: {success}\n"
        f"❌ Failed: {failed}\n"
        f"📨 Total: {total}"
    )


# ================= HELP / ADMIN =================

@router.message(Command("help"))
async def help_command(message: Message):
    if not await require_membership_message(message):
        return
    await message.answer(
        "📖 <b>KALID REACTION BOT MAKER</b>\n\n"
        "Join all five required channels. The owner configures Add (1)–Add (20) "
        "with separate bot tokens. Users can then choose a bot and add it "
        "to their own channel or group."
    )


@router.callback_query(F.data == "help")
async def help_button(call: CallbackQuery):
    if not await require_membership_callback(call):
        return
    await call.message.answer(
        "📖 Join all five required channels, verify membership, then use "
        "the Add buttons to add a reaction bot to your channel or group."
    )
    await call.answer()


@router.message(Command("admin"))
async def admin_command(message: Message):
    if not is_owner(message.from_user.id):
        await message.answer("⛔ Owner only.")
        return
    if not await require_membership_message(message):
        return
    users = (await db_one("SELECT COUNT(*) FROM users"))[0]
    configured = (await db_one("SELECT COUNT(*) FROM bot_slots"))[0]
    await message.answer(
        "👑 <b>OWNER PANEL</b>\n\n"
        f"👥 Users: {users}\n"
        f"🤖 Configured bot slots: {configured}/20",
        reply_markup=owner_menu()
    )


# ================= RUNNER / FASTAPI =================

async def run_bot():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")
    maker = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    try:
        await maker.set_my_commands([
            BotCommand(command="start", description="Start Kalid ReactionBot Maker"),
            BotCommand(command="help", description="How to use the maker"),
            BotCommand(command="admin", description="Owner control panel")
        ])
        await maker.delete_webhook(drop_pending_updates=True)
        await start_saved_slots()
        await dp.start_polling(maker)
    finally:
        for slot in range(1, MAX_SLOTS + 1):
            await stop_slot_bot(slot)
        await maker.session.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(run_bot())
    try:
        yield
    finally:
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
        "owner_bot_slots": MAX_SLOTS,
        "reaction_bot": True,
        "mandatory_channel_join": True
    }
