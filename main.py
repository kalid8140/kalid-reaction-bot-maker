import os
import asyncio
import logging
import sqlite3
import random
from contextlib import asynccontextmanager
from datetime import datetime, timezone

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

# ============================================================
# CONFIGURATION
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()  # @kalid_reactionbot
PROMOTION_BOT_TOKEN = os.getenv("PROMOTION_BOT_TOKEN", "").strip()  # @KalidAutoPromotionBot
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()]
DB_PATH = os.getenv("DB_PATH", "reaction_maker.db")
# Separate DB for promotion settings/statistics. Does NOT replace DB_PATH.
_default_promo_db = os.path.join(os.path.dirname(DB_PATH) or ".", "promotion.db")
PROMOTION_DB_PATH = os.getenv("PROMOTION_DB_PATH", _default_promo_db)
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
PROMOTION_USERNAME = "KalidAutoPromotionBot"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("kalid-combined-bots")

router = Router()
dp = Dispatcher()
dp.include_router(router)

# Runtime-only conversation state; durable bot/channel settings live in SQLite.
states = {}
running_bots = {}  # slot-N -> {bot, task, username}
db_lock = asyncio.Lock()
promo_db_lock = asyncio.Lock()


# ============================================================
# ENCRYPTION
# ============================================================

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


# ============================================================
# DATABASES
# Existing reaction DB and tables are retained. No DELETE/DROP/reset.
# ============================================================

def _ensure_parent(path):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)


def init_db():
    _ensure_parent(DB_PATH)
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
        # Preserve legacy tables if they already exist.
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


def init_promotion_db():
    _ensure_parent(PROMOTION_DB_PATH)
    with sqlite3.connect(PROMOTION_DB_PATH) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS promotion_sources (
                source_id TEXT PRIMARY KEY,
                source_username TEXT NOT NULL,
                source_title TEXT,
                mode TEXT NOT NULL DEFAULT 'link',
                enabled INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS promotion_targets (
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                target_username TEXT NOT NULL,
                target_title TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(source_id, target_id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS promotion_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                action_date TEXT NOT NULL,
                result TEXT NOT NULL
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
            con.commit()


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
    return await db_all("SELECT slot, token, username, enabled FROM bot_slots ORDER BY slot")


async def get_slot_chats(slot):
    return await db_all(
        "SELECT chat_id, chat_type, title, enabled FROM slot_chats WHERE slot=? ORDER BY title",
        (slot,)
    )


async def save_slot_chat(slot, chat):
    # Upsert only this bot/chat pair; never clear existing bindings.
    await db_exec("""
        INSERT INTO slot_chats(slot, chat_id, chat_type, title, enabled)
        VALUES (?, ?, ?, ?, 1)
        ON CONFLICT(slot, chat_id) DO UPDATE SET
            chat_type=excluded.chat_type, title=excluded.title, enabled=1
    """, (slot, str(chat.id), str(chat.type), chat.title or str(chat.id)))


async def promo_all(sql, params=()):
    async with promo_db_lock:
        with sqlite3.connect(PROMOTION_DB_PATH) as con:
            return con.execute(sql, params).fetchall()


async def promo_one(sql, params=()):
    rows = await promo_all(sql, params)
    return rows[0] if rows else None


async def promo_exec(sql, params=()):
    async with promo_db_lock:
        with sqlite3.connect(PROMOTION_DB_PATH) as con:
            con.execute(sql, params)
            con.commit()


# ============================================================
# SHARED MEMBERSHIP CHECK
# ============================================================

def join_keyboard():
    rows = [[InlineKeyboardButton(text=f"📢 Join {name}", url=f"https://t.me/{username.lstrip('@')}")]
            for name, username in REQUIRED_CHANNELS]
    rows.append([InlineKeyboardButton(text="✅ Verify Membership", callback_data="verify")])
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
        "🔒 <b>JOIN ALL FIVE CHANNELS FIRST</b>\n\nJoin the five channels below, then press Verify Membership.",
        reply_markup=join_keyboard()
    )
    return False


async def require_membership_callback(call):
    if await check_membership(call.bot, call.from_user.id):
        return True
    await call.answer("Please join all five channels first.", show_alert=True)
    await call.message.answer("🔒 Join all five channels, then verify.", reply_markup=join_keyboard())
    return False


# ============================================================
# REACTION BOT MAKER UI
# ============================================================
def promotion_open_button():
    return [InlineKeyboardButton(
        text="📢 Auto Promotion",
        url=f"https://t.me/{PROMOTION_USERNAME}?start=promotion"
    )]


def owner_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧩 Configure Bot Slots (1–20)", callback_data="owner_slots")],
        [InlineKeyboardButton(text="📋 View Configured Bots", callback_data="owner_list")],
        [InlineKeyboardButton(text="📢 Broadcast to All Bots", callback_data="broadcast")],
        promotion_open_button(),
        [InlineKeyboardButton(text="ℹ️ Help", callback_data="help")]
    ])


def slots_admin_keyboard():
    rows = []
    for start in range(1, 21, 2):
        rows.append([InlineKeyboardButton(text=f"Add / Replace {s}", callback_data=f"setslot:{s}")
                     for s in range(start, min(start + 2, 21))])
    rows.append([InlineKeyboardButton(text="⬅️ Main Menu", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def child_welcome_keyboard(slots):
    rows = []
    for slot, encrypted, username, enabled in slots:
        if enabled:
            rows.append([
                InlineKeyboardButton(text=f"📢 Add {slot}", url=f"https://t.me/{username}?startchannel=true"),
                InlineKeyboardButton(text=f"👥 Add {slot}", url=f"https://t.me/{username}?startgroup=true")
            ])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


# ============================================================
# REACTION ENGINE AND CHILD BOTS
# ============================================================
async def react_for_slot(bot, slot, message):
    chat_id = str(message.chat.id)
    row = await db_one("SELECT enabled FROM slot_chats WHERE slot=? AND chat_id=?", (slot, chat_id))
    if not row or not row[0]:
        return
    try:
        await bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[ReactionTypeEmoji(type="emoji", emoji=random.choice(EMOJIS))]
        )
    except TelegramAPIError as exc:
        logger.warning("Reaction failed for slot %s, chat %s: %s", slot, chat_id, exc)


async def start_slot_bot(slot, token):
    key = f"slot-{slot}"
    old = running_bots.get(key)
    if old and not old["task"].done():
        return True
    if old:
        running_bots.pop(key, None)

    child_bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        me = await child_bot.get_me()
        # Do not discard queued updates during restart/redeploy.
        await child_bot.delete_webhook(drop_pending_updates=False)
        await child_bot.set_my_commands([
            BotCommand(command="start", description="Start this reaction bot"),
            BotCommand(command="help", description="How to use this bot")
        ])
        child_dp = Dispatcher()
        child_router = Router()

        @child_router.message(CommandStart())
        async def child_start(message: Message):
            if not await check_membership(child_bot, message.from_user.id):
                await message.answer("🔒 <b>JOIN OUR FIVE CHANNELS FIRST</b>\n\nYou must join all five Kalid channels to use this bot.", reply_markup=join_keyboard())
                return
            await db_exec("INSERT OR IGNORE INTO bot_subscribers(bot_id, user_id) VALUES (?, ?)", (slot, message.from_user.id))
            keyboard = child_welcome_keyboard(await get_slots())
            text = ("✅ <b>Membership verified!</b>\n\nAdd all bots to your channel and make admin. "
                    "Then they will automatically react to all the posts of your Channel.\n\n📢 <b>Choose a bot below:</b>")
            await message.answer(text, reply_markup=keyboard)

        @child_router.callback_query(F.data == "verify")
        async def child_verify(call: CallbackQuery):
            if await check_membership(child_bot, call.from_user.id):
                await call.message.answer(
                    "✅ <b>Membership verified!</b>\n\nAdd all bots to your channel and make admin. "
                    "Then they will automatically react to all the posts of your Channel.",
                    reply_markup=child_welcome_keyboard(await get_slots())
                )
                await call.answer("Verified!")
            else:
                await call.answer("Join all five channels first.", show_alert=True)

        @child_router.message(Command("help"))
        async def child_help(message: Message):
            await message.answer(
                "📖 <b>HOW TO USE</b>\n\n1. Join all five required channels.\n"
                "2. Press /start and verify membership.\n3. Choose Add 1–20 for a channel or group.\n"
                "4. Add the selected reaction bot and promote it to administrator.\n\n"
                "The bot reacts to new posts/messages in chats where it is an administrator."
            )

        @child_router.my_chat_member()
        async def child_added_to_chat(event: ChatMemberUpdated):
            new_status = event.new_chat_member.status
            if new_status in ("administrator", "creator") and event.chat.type in (ChatType.CHANNEL, ChatType.GROUP, ChatType.SUPERGROUP):
                await save_slot_chat(slot, event.chat)
                logger.info("Slot %s linked to chat %s", slot, event.chat.id)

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
                await child_dp.start_polling(
                    child_bot, handle_signals=False,
                    allowed_updates=child_dp.resolve_used_update_types()
                )
            finally:
                await child_bot.session.close()

        task = asyncio.create_task(polling(), name=f"reaction-slot-{slot}")
        running_bots[key] = {"bot": child_bot, "task": task, "username": me.username}
        logger.info("Reaction slot %s (@%s) polling started", slot, me.username)
        return True
    except Exception:
        await child_bot.session.close()
        logger.exception("Could not start reaction slot %s", slot)
        return False


async def stop_slot_bot(slot):
    runtime = running_bots.pop(f"slot-{slot}", None)
    if runtime:
        runtime["task"].cancel()
        try:
            await runtime["task"]
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Error stopping slot %s", slot)


async def start_saved_slots():
    # Restore all enabled slots from the existing encrypted database after every restart.
    for slot, encrypted, username, enabled in await get_slots():
        if not enabled:
            continue
        try:
            token = decrypt_token(encrypted)
            await start_slot_bot(slot, token)
        except Exception:
            logger.exception("Could not restore saved reaction slot %s (@%s)", slot, username)


# ============================================================
# MAIN MAKER COMMANDS
# ============================================================
@router.message(CommandStart())
async def maker_start(message: Message):
    await save_user(message.from_user.id)
    if not await require_membership_message(message):
        return
    if is_owner(message.from_user.id):
        await message.answer(
            "🤖 <b>KALID REACTION BOT MAKER</b>\n\nOwner Control Panel\nConfigure your 20 reaction-bot slots below.",
            reply_markup=owner_menu()
        )
    else:
        await message.answer(
            "🤖 <b>KALID REACTION BOT MAKER</b>\n\nJoin the required channels, then choose a reaction bot.",
            reply_markup=child_welcome_keyboard(await get_slots())
        )


@router.callback_query(F.data == "verify")
async def maker_verify(call: CallbackQuery):
    if not await require_membership_callback(call):
        return
    await call.message.answer("🎉 <b>Membership verified!</b>", reply_markup=owner_menu() if is_owner(call.from_user.id) else child_welcome_keyboard(await get_slots()))
    await call.answer("Verified!")


@router.callback_query(F.data == "owner_slots")
async def owner_slots(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True); return
    if not await require_membership_callback(call): return
    await call.message.answer(
        "🧩 <b>BOT SLOTS 1–20</b>\n\nChoose a slot, then send its BotFather token. Existing other slots and channel links will remain unchanged.",
        reply_markup=slots_admin_keyboard()
    )
    await call.answer()


@router.callback_query(F.data.startswith("setslot:"))
async def owner_set_slot(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True); return
    if not await require_membership_callback(call): return
    try: slot = int(call.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await call.answer("Invalid slot.", show_alert=True); return
    if not 1 <= slot <= MAX_SLOTS:
        await call.answer("Invalid slot.", show_alert=True); return
    states[call.from_user.id] = {"step": "slot_token", "slot": slot}
    await call.message.answer(f"🔑 <b>CONFIGURE ADD ({slot})</b>\n\nSend the token created with @BotFather. Only this selected slot will be replaced.")
    await call.answer()


@router.callback_query(F.data == "owner_list")
async def owner_list(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True); return
    slots = await get_slots()
    if not slots:
        await call.message.answer("No bot slots configured yet.")
    else:
        lines = ["📋 <b>CONFIGURED REACTION BOTS</b>\n"]
        for slot, encrypted, username, enabled in slots:
            runtime = running_bots.get(f"slot-{slot}")
            status = "🟢 Running" if enabled and runtime and not runtime["task"].done() else "🔴 Stopped"
            chats = await get_slot_chats(slot)
            active_chats = sum(1 for row in chats if row[3])
            lines.append(f"Add ({slot}) — @{username} — {status} — {active_chats} linked chats")
        await call.message.answer("\n".join(lines), reply_markup=slots_admin_keyboard())
    await call.answer()


@router.callback_query(F.data == "home")
async def maker_home(call: CallbackQuery):
    if not await require_membership_callback(call): return
    states.pop(call.from_user.id, None)
    await call.message.answer("🏠 <b>KALID REACTION BOT MAKER</b>", reply_markup=owner_menu() if is_owner(call.from_user.id) else child_welcome_keyboard(await get_slots()))
    await call.answer()


# ============================================================
# BROADCAST (FIXED: one text handler routes all owner states)
# ============================================================
@router.callback_query(F.data == "broadcast")
async def broadcast_start(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True); return
    if not await require_membership_callback(call): return
    await call.message.answer(
        "📢 Choose the broadcast type.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✍️ Send Text", callback_data="broadcast_text")],
            [InlineKeyboardButton(text="🖼 Send Photo", callback_data="broadcast_photo")]
        ])
    )
    await call.answer()


@router.callback_query(F.data == "broadcast_text")
async def broadcast_text_start(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True); return
    states[call.from_user.id] = {"step": "broadcast_text"}
    await call.message.answer("✍️ Send the text you want to broadcast to subscribers of the configured child bots.")
    await call.answer()


@router.callback_query(F.data == "broadcast_photo")
async def broadcast_photo_start(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True); return
    states[call.from_user.id] = {"step": "broadcast_photo"}
    await call.message.answer("🖼 Send the photo with an optional caption.")
    await call.answer()


async def prepare_broadcast(message, payload):
    states[message.from_user.id] = {"step": "broadcast_confirm", **payload}
    preview = payload.get("text") or payload.get("caption") or "Photo broadcast"
    await message.answer(
        "👀 <b>PREVIEW</b>\n\n" + preview[:3000] + PROMO_TEXT + "\n\nSend to all subscribers?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Send", callback_data="broadcast_send")],
            [InlineKeyboardButton(text="❌ Cancel", callback_data="broadcast_cancel")]
        ])
    )


@router.message(F.text & ~F.text.startswith("/"))
async def maker_text_router(message: Message):
    user_id = message.from_user.id
    state = states.get(user_id)
    if not state:
        return
    if not is_owner(user_id):
        states.pop(user_id, None)
        return
    if state.get("step") == "slot_token":
        token = message.text.strip()
        if ":" not in token or len(token) < 25:
            await message.answer("❌ Token format is not valid. Send it again."); return
        test_bot = Bot(token=token)
        try:
            info = await test_bot.get_me()
            username = info.username
            if not username:
                await message.answer("❌ Could not read this bot username."); return
            if token == BOT_TOKEN or token == PROMOTION_BOT_TOKEN:
                await message.answer("❌ Do not use either control bot as a reaction bot."); return
            existing = await db_all("SELECT slot, username FROM bot_slots WHERE username=? AND slot<>?", (username, state["slot"]))
            if existing:
                await message.answer(f"⚠️ @{username} is already assigned to Add ({existing[0][0]})."); return
            slot = state["slot"]
            # Only the selected slot token changes. slot_chats for all slots remain intact.
            await save_slot(slot, token, username)
            await stop_slot_bot(slot)
            started = await start_slot_bot(slot, token)
            states.pop(user_id, None)
            if started:
                await message.answer(f"✅ <b>ADD ({slot}) CONFIGURED</b>\n\n🤖 @{username}\nThe bot is running. Existing other slots and channel links were kept.", reply_markup=owner_menu())
            else:
                await message.answer(f"⚠️ Token saved for Add ({slot}), but it could not start. Check Render logs.")
        except TelegramAPIError:
            await message.answer("❌ Invalid bot token or Telegram connection error.")
        except Exception:
            logger.exception("Could not configure slot")
            await message.answer("❌ Could not configure this bot. Check Render logs.")
        finally:
            await test_bot.session.close()
        return
    if state.get("step") == "broadcast_text":
        await prepare_broadcast(message, {"kind": "text", "text": message.text.strip()})
        return


@router.message(F.photo)
async def maker_photo_router(message: Message):
    state = states.get(message.from_user.id)
    if not state or state.get("step") != "broadcast_photo" or not is_owner(message.from_user.id):
        return
    await prepare_broadcast(message, {
        "kind": "photo", "photo_id": message.photo[-1].file_id,
        "caption": message.caption or ""
    })


@router.callback_query(F.data == "broadcast_cancel")
async def broadcast_cancel(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True); return
    states.pop(call.from_user.id, None)
    await call.message.answer("Broadcast cancelled.", reply_markup=owner_menu())
    await call.answer("Cancelled")


@router.callback_query(F.data == "broadcast_send")
async def broadcast_send(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only.", show_alert=True); return
    state = states.get(call.from_user.id)
    if not state or state.get("step") != "broadcast_confirm":
        await call.answer("No broadcast waiting.", show_alert=True); return
    payload = dict(state)
    states.pop(call.from_user.id, None)
    await call.answer("Broadcast started")
    status = await call.message.answer("⏳ Sending broadcast...")
    success = failed = total = 0
    for slot, encrypted, username, enabled in await get_slots():
        if not enabled: continue
        try:
            sender = Bot(token=decrypt_token(encrypted), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        except Exception:
            failed += 1; continue
        try:
            subscribers = await db_all("SELECT user_id FROM bot_subscribers WHERE bot_id=?", (slot,))
            for (user_id,) in subscribers:
                total += 1
                try:
                    if payload.get("kind") == "photo":
                        caption = (payload.get("caption", "") + PROMO_TEXT).strip()
                        await sender.send_photo(user_id, payload["photo_id"], caption=caption[:1024] if caption else PROMO_TEXT.strip())
                    else:
                        await sender.send_message(user_id, payload["text"] + PROMO_TEXT)
                    success += 1
                except TelegramAPIError:
                    failed += 1
                await asyncio.sleep(0.04)
        finally:
            await sender.session.close()
    await status.edit_text(f"📊 <b>BROADCAST FINISHED</b>\n\n✅ Successful: {success}\n❌ Failed: {failed}\n📨 Total: {total}")


@router.message(Command("help"))
async def help_command(message: Message):
    if not await require_membership_message(message): return
    await message.answer(
        "📖 <b>KALID REACTION BOT MAKER</b>\n\nJoin all five required channels. The owner configures Add (1)–Add (20) with separate bot tokens. Users can choose a bot and add it to their own channel or group.\n\nUse the Auto Promotion button for channel promotion tools."
    )


@router.callback_query(F.data == "help")
async def help_button(call: CallbackQuery):
    if not await require_membership_callback(call): return
    await call.message.answer("📖 Join all five required channels, verify membership, then use the Add buttons. Auto Promotion opens the separate promotion bot.")
    await call.answer()


@router.message(Command("admin"))
async def admin_command(message: Message):
    if not is_owner(message.from_user.id):
        await message.answer("⛔ Owner only."); return
    if not await require_membership_message(message): return
    users = (await db_one("SELECT COUNT(*) FROM users"))[0]
    configured = (await db_one("SELECT COUNT(*) FROM bot_slots WHERE enabled=1"))[0]
    await message.answer(f"👑 <b>OWNER PANEL</b>\n\n👥 Users: {users}\n🤖 Configured bot slots: {configured}/20", reply_markup=owner_menu())


# ============================================================
# AUTO PROMOTION BOT
# One bot handles promotion; its configuration is stored separately.
# ============================================================
promo_router = Router()
promo_dp = Dispatcher()
promo_dp.include_router(promo_router)


def promo_main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚙️ Configure Promotion", callback_data="p_sources")],
        [InlineKeyboardButton(text="▶️ / ⏸ Start or Stop", callback_data="p_status")],
        [InlineKeyboardButton(text="📊 Analytics", callback_data="p_analytics")],
        [InlineKeyboardButton(text="📅 Daily Report", callback_data="p_daily")],
    ])


def source_keyboard():
    rows = [[InlineKeyboardButton(text=f"📢 {name}", callback_data=f"ps:{username.lstrip('@')}")]
            for name, username in REQUIRED_CHANNELS]
    rows.append([InlineKeyboardButton(text="🏠 Main Menu", callback_data="p_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def resolve_channel(bot, username):
    chat = await bot.get_chat(username)
    return chat


async def ensure_source_record(bot, username):
    chat = await resolve_channel(bot, username)
    uname = (chat.username or username.lstrip("@")).lstrip("@")
    await promo_exec("""
        INSERT INTO promotion_sources(source_id, source_username, source_title, mode, enabled)
        VALUES (?, ?, ?, 'link', 0)
        ON CONFLICT(source_id) DO UPDATE SET source_username=excluded.source_username, source_title=excluded.source_title
    """, (str(chat.id), uname, chat.title or username))
    return chat


async def get_source_rows():
    return await promo_all("SELECT source_id, source_username, source_title, mode, enabled FROM promotion_sources ORDER BY source_title")


async def get_source(source_id):
    return await promo_one("SELECT source_id, source_username, source_title, mode, enabled FROM promotion_sources WHERE source_id=?", (str(source_id),))


async def get_targets(source_id):
    return await promo_all("SELECT target_id, target_username, target_title, enabled FROM promotion_targets WHERE source_id=? ORDER BY target_title", (str(source_id),))


async def promo_config_keyboard(source_id):
    source = await get_source(source_id)
    if not source: return source_keyboard()
    targets = await get_targets(source_id)
    selected = {row[1].lstrip("@") for row in targets if row[3]}
    source_username = source[1].lstrip("@")
    rows = [
        [InlineKeyboardButton(
            text=f"{'☑️' if username.lstrip('@') in selected else '⬜'} {name}",
            callback_data=f"pt:{source_id}:{username.lstrip('@')}"
        )]
        for name, username in REQUIRED_CHANNELS
        if username.lstrip("@") != source_username
    ]
    rows.append([InlineKeyboardButton(text=f"Mode: {'Full Post' if source[3] == 'copy' else 'Link Only'} 🔄", callback_data=f"pm:{source_id}")])
    rows.append([InlineKeyboardButton(text="▶️ Start" if not source[4] else "⏸ Stop", callback_data=f"pr:{source_id}")])
    rows.append([InlineKeyboardButton(text="⬅️ Sources", callback_data="p_sources")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def promo_source_label(source_id):
    row = await get_source(source_id)
    return row[2] if row else str(source_id)


@promo_router.message(CommandStart())
async def promotion_start(message: Message):
    if not is_owner(message.from_user.id):
        await message.answer("⛔ This Auto Promotion control panel is available to the owner only.")
        return
    await message.answer(
        "📢 <b>KALID AUTO PROMOTION</b>\n\nSelect a source channel, choose target channels, then choose Link Only or Full Post. Start promotion when ready.",
        reply_markup=promo_main_menu()
    )


@promo_router.message(Command("help"))
async def promotion_help(message: Message):
    await promotion_start(message)


@promo_router.callback_query(F.data == "p_home")
async def promotion_home(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    await call.message.answer("📢 <b>KALID AUTO PROMOTION</b>", reply_markup=promo_main_menu())
    await call.answer()


@promo_router.callback_query(F.data == "p_sources")
async def promotion_sources(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    await call.message.answer("Choose the source channel:", reply_markup=source_keyboard())
    await call.answer()


@promo_router.callback_query(F.data.startswith("ps:"))
async def promotion_choose_source(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    short_name = call.data.split(":", 1)[1]
    username = "@" + short_name
    try:
        chat = await ensure_source_record(call.bot, username)
        await call.message.answer(
            f"⚙️ <b>Source:</b> {chat.title or username}\n\nChoose one or more target channels below. The source itself cannot be selected as a target.",
            reply_markup=await promo_config_keyboard(str(chat.id))
        )
    except TelegramAPIError as exc:
        await call.message.answer(f"❌ Cannot access {username}. Add the promotion bot as an administrator to that channel, then try again.\n\n{str(exc)[:300]}")
    await call.answer()


@promo_router.callback_query(F.data.startswith("pt:"))
async def promotion_toggle_target(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    try:
        _, source_id, short_name = call.data.split(":", 2)
        target_username = "@" + short_name
        target_chat = await resolve_channel(call.bot, target_username)
        if str(target_chat.id) == str(source_id):
            await call.answer("Source cannot also be a target.", show_alert=True); return
        old = await promo_one("SELECT enabled FROM promotion_targets WHERE source_id=? AND target_id=?", (str(source_id), str(target_chat.id)))
        if old and old[0]:
            await promo_exec("UPDATE promotion_targets SET enabled=0 WHERE source_id=? AND target_id=?", (str(source_id), str(target_chat.id)))
            notice = "Target removed"
        else:
            await promo_exec("""
                INSERT INTO promotion_targets(source_id, target_id, target_username, target_title, enabled)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(source_id, target_id) DO UPDATE SET enabled=1, target_username=excluded.target_username, target_title=excluded.target_title
            """, (str(source_id), str(target_chat.id), (target_chat.username or short_name), target_chat.title or target_username))
            notice = "Target selected"
        await call.message.answer(f"{notice}: {target_chat.title or target_username}", reply_markup=await promo_config_keyboard(source_id))
        await call.answer(notice)
    except TelegramAPIError as exc:
        await call.answer("Could not access target channel. Add promotion bot as admin first.", show_alert=True)
        logger.warning("Promotion target lookup failed: %s", exc)
    except Exception:
        logger.exception("Target toggle failed")
        await call.answer("Could not update target", show_alert=True)


@promo_router.callback_query(F.data.startswith("pm:"))
async def promotion_toggle_mode(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    source_id = call.data.split(":", 1)[1]
    source = await get_source(source_id)
    if not source:
        await call.answer("Select a source first", show_alert=True); return
    new_mode = "link" if source[3] == "copy" else "copy"
    await promo_exec("UPDATE promotion_sources SET mode=? WHERE source_id=?", (new_mode, source_id))
    await call.message.answer(f"Promotion mode changed to: {'Link Only' if new_mode == 'link' else 'Full Post'}", reply_markup=await promo_config_keyboard(source_id))
    await call.answer("Mode updated")


@promo_router.callback_query(F.data.startswith("pr:"))
async def promotion_start_stop(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    source_id = call.data.split(":", 1)[1]
    source = await get_source(source_id)
    if not source:
        await call.answer("Source not found", show_alert=True); return
    targets = [r for r in await get_targets(source_id) if r[3]]
    if not source[4] and not targets:
        await call.answer("Choose at least one target first", show_alert=True); return
    enabled = 0 if source[4] else 1
    await promo_exec("UPDATE promotion_sources SET enabled=? WHERE source_id=?", (enabled, source_id))
    await call.message.answer(
        f"{'▶️ Promotion STARTED' if enabled else '⏸ Promotion STOPPED'}\nSource: {source[2]}\nSelected targets: {len(targets)}",
        reply_markup=await promo_config_keyboard(source_id)
    )
    await call.answer("Updated")


@promo_router.callback_query(F.data == "p_status")
async def promotion_status(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    rows = await get_source_rows()
    if not rows:
        await call.message.answer("No sources configured yet. Press Configure Promotion first.")
    else:
        lines = ["📋 <b>PROMOTION STATUS</b>\n"]
        for source_id, username, title, mode, enabled in rows:
            count = sum(1 for target in await get_targets(source_id) if target[3])
            lines.append(f"{'🟢 ON' if enabled else '🔴 OFF'} — {title} — {count} targets — {'Full Post' if mode == 'copy' else 'Link Only'}")
        await call.message.answer("\n".join(lines), reply_markup=source_keyboard())
    await call.answer()


async def build_analytics(days=1):
    rows = await promo_all("""
        SELECT action_date, result, COUNT(*) FROM promotion_stats
        WHERE action_date >= date('now', ?)
        GROUP BY action_date, result ORDER BY action_date DESC
    """, (f"-{days - 1} days",))
    totals = {"success": 0, "failed": 0}
    per_day = {}
    for day, result, count in rows:
        per_day.setdefault(day, {"success": 0, "failed": 0})[result] = count
        totals[result] = totals.get(result, 0) + count
    return totals, per_day


@promo_router.callback_query(F.data == "p_analytics")
async def promotion_analytics(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    totals, per_day = await build_analytics(30)
    await call.message.answer(
        "📊 <b>PROMOTION ANALYTICS — LAST 30 DAYS</b>\n\n"
        f"✅ Successful deliveries: {totals.get('success', 0)}\n"
        f"❌ Failed deliveries: {totals.get('failed', 0)}\n\n"
        "Note: these are delivery attempts recorded by this bot, not channel view counts."
    )
    await call.answer()


@promo_router.callback_query(F.data == "p_daily")
async def promotion_daily(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Owner only", show_alert=True); return
    totals, per_day = await build_analytics(1)
    today = datetime.now(timezone.utc).date().isoformat()
    today_stats = per_day.get(today, {})
    await call.message.answer(
        f"📅 <b>DAILY PROMOTION REPORT — {today} UTC</b>\n\n"
        f"✅ Successful deliveries: {today_stats.get('success', 0)}\n"
        f"❌ Failed deliveries: {today_stats.get('failed', 0)}\n\n"
        "This report counts bot deliveries, not views."
    )
    await call.answer()


async def record_promo_result(source_id, target_id, result):
    day = datetime.now(timezone.utc).date().isoformat()
    await promo_exec("INSERT INTO promotion_stats(source_id, target_id, action_date, result) VALUES (?, ?, ?, ?)",
                     (str(source_id), str(target_id), day, result))


async def process_promotion_post(promo_bot, message):
    source = await get_source(str(message.chat.id))
    if not source or not source[4]:
        return
    source_id, source_username, source_title, mode, enabled = source
    targets = [r for r in await get_targets(source_id) if r[3]]
    if not targets:
        return
    for target_id, target_username, target_title, target_enabled in targets:
        try:
            if mode == "copy":
                await promo_bot.copy_message(
                    chat_id=int(target_id), from_chat_id=message.chat.id,
                    message_id=message.message_id
                )
            else:
                # The five configured source channels are public; use their stable post link.
                link = f"https://t.me/{source_username}/{message.message_id}"
                await promo_bot.send_message(
                    chat_id=int(target_id),
                    text=f"📢 <b>{source_title}</b>\n\n{link}\n\n👉 @{PROMOTION_USERNAME}"
                )
            await record_promo_result(source_id, target_id, "success")
        except TelegramAPIError as exc:
            logger.warning("Promotion delivery failed %s -> %s: %s", source_id, target_id, exc)
            await record_promo_result(source_id, target_id, "failed")
        await asyncio.sleep(0.08)


@promo_router.channel_post()
async def promotion_channel_post(message: Message):
    # Channel-post updates are delivered only for channels where this bot is an admin.
    await process_promotion_post(message.bot, message)


# ============================================================
# RUNNER / FASTAPI
# ============================================================
async def run_maker_bot():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")
    maker = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        await maker.set_my_commands([
            BotCommand(command="start", description="Start Kalid ReactionBot Maker"),
            BotCommand(command="help", description="How to use the maker"),
            BotCommand(command="admin", description="Owner control panel")
        ])
        # Preserve queued updates through restarts.
        await maker.delete_webhook(drop_pending_updates=False)
        await start_saved_slots()
        await dp.start_polling(maker, allowed_updates=dp.resolve_used_update_types())
    finally:
        for slot in range(1, MAX_SLOTS + 1):
            await stop_slot_bot(slot)
        await maker.session.close()


async def run_promotion_bot():
    if not PROMOTION_BOT_TOKEN:
        logger.warning("PROMOTION_BOT_TOKEN is not set; Auto Promotion bot will not start. Reaction Maker remains active.")
        return
    if PROMOTION_BOT_TOKEN == BOT_TOKEN:
        logger.error("PROMOTION_BOT_TOKEN must be a different token from BOT_TOKEN. Auto Promotion bot will not start.")
        return
    promotion_bot = Bot(token=PROMOTION_BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        me = await promotion_bot.get_me()
        await promotion_bot.set_my_commands([
            BotCommand(command="start", description="Open Auto Promotion"),
            BotCommand(command="help", description="Auto Promotion help")
        ])
        await promotion_bot.delete_webhook(drop_pending_updates=False)
        logger.info("Auto Promotion bot @%s polling started", me.username)
        await promo_dp.start_polling(
            promotion_bot, handle_signals=False,
            allowed_updates=promo_dp.resolve_used_update_types()
        )
    finally:
        await promotion_bot.session.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    init_promotion_db()
    maker_task = asyncio.create_task(run_maker_bot(), name="kalid-maker")
    promo_task = asyncio.create_task(run_promotion_bot(), name="kalid-auto-promotion")
    try:
        yield
    finally:
        for task in (maker_task, promo_task):
            task.cancel()
        for task in (maker_task, promo_task):
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Bot shutdown error")
        for slot in range(1, MAX_SLOTS + 1):
            await stop_slot_bot(slot)


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def health():
    configured = 0
    try:
        with sqlite3.connect(DB_PATH) as con:
            configured = con.execute("SELECT COUNT(*) FROM bot_slots WHERE enabled=1").fetchone()[0]
    except Exception:
        pass
    return {
        "status": "online",
        "service": "Kalid Reaction Maker + Auto Promotion",
        "reaction_bot_slots": MAX_SLOTS,
        "configured_reaction_bots": configured,
        "auto_promotion_configured": bool(PROMOTION_BOT_TOKEN),
        "existing_reaction_database_preserved": True
    }
