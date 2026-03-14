import os
import sqlite3
import random
import time
import asyncio
import logging
from datetime import datetime, timedelta

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ChatPermissions
)

from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters
)

# Enable logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO
)
logger = logging.getLogger(__name__)

TOKEN = os.getenv("BOT_TOKEN")

# ---------------- DATABASE ----------------
db = sqlite3.connect("bot.db", check_same_thread=False)
cursor = db.cursor()

cursor.execute(
    "CREATE TABLE IF NOT EXISTS users("
    "chat_id INTEGER, "
    "user_id INTEGER, "
    "username TEXT, "
    "PRIMARY KEY (chat_id, user_id))"
)

cursor.execute(
    "CREATE TABLE IF NOT EXISTS filters(chat_id INTEGER, word TEXT, reply TEXT)"
)

cursor.execute(
    "CREATE TABLE IF NOT EXISTS welcome(chat_id INTEGER PRIMARY KEY, text TEXT, image TEXT)"
)

cursor.execute(
    "CREATE TABLE IF NOT EXISTS warns("
    "chat_id INTEGER, "
    "user_id INTEGER, "
    "reason TEXT, "
    "timestamp INTEGER, "
    "warned_by INTEGER)"
)

db.commit()

# Structure: captcha[user_id] = {'answer': int, 'chat_id': int, 'task': asyncio.Task}
captcha = {}

# ---------------- HELP TEXT ----------------

HELP_TEXT = """
🛡 Moderation *(Admins only)*  
/ban [reply/@username/ID] – Ban user  
/unban [reply/@username/ID] – Unban user  
/mute [reply/@username/ID] [minutes] – Mute user (default 10 min) – *Supergroup only*  
/unmute [reply/@username/ID] – Unmute user – *Supergroup only*  

⚠️ Warnings *(Admins only)*  
/warn [reply/@username/ID] <reason> – Warn a user (auto‑mute after 3 warns)  
/warns [reply/@username/ID] – Show warning history  

📢 Report *(Anyone)*  
/report – Reply to a message to report it to all admins  

🎉 Welcome *(Admins only)*  
/setwelcome <text> – Set welcome message  
/setwelcomeimage – Reply to image  

🚫 Filters *(Admins only)*  
/filter <word> <reply> – Add filter  
/removefilter <word> – Remove filter  
/delfilters – Delete all filters  

👥 Tagging *(Admins only)*  
/tagall – Tag all members  

⚙ Configure *(Admins only)*  
Use Configure button  

🛡 CAPTCHA  
New members must solve a simple math problem within 60 seconds, or they are kicked.
"""

# ---------------- ADMIN CHECK ----------------

async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Return True if the user is an admin in the current chat, otherwise reply and return False."""
    user = update.effective_user
    chat = update.effective_chat

    # Private chat → no admin concept, but we treat as allowed for commands like /start
    if chat.type == "private":
        return True

    try:
        admins = await context.bot.get_chat_administrators(chat.id)
        if user.id in [admin.user.id for admin in admins]:
            return True
    except Exception as e:
        logger.error(f"Error getting admins: {e}")

    await update.message.reply_text("❌ This command is only available to admins.")
    return False

# ---------------- START ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        keyboard = [
            [InlineKeyboardButton(
                "Add Bot To Group",
                url=f"https://t.me/{context.bot.username}?startgroup=true"
            )],
            [InlineKeyboardButton("Help", callback_data="help")]
        ]
    else:
        keyboard = [
            [InlineKeyboardButton("Configure", callback_data="config")],
            [InlineKeyboardButton("Help", callback_data="help")]
        ]

    await update.message.reply_text(
        "Bot is running.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

# ---------------- HELP BUTTON ----------------

async def help_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.message.reply_text(HELP_TEXT)

# ---------------- STORE USERS ----------------

async def store_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Store or update user information on every message."""
    if update.message is None:
        return
    user = update.effective_user
    chat = update.effective_chat
    try:
        cursor.execute(
            "INSERT OR REPLACE INTO users(chat_id, user_id, username) VALUES (?,?,?)",
            (chat.id, user.id, user.username)
        )
        db.commit()
        logger.info(f"Stored user {user.id} ({user.username}) in chat {chat.id}")
    except Exception as e:
        logger.error(f"Error storing user: {e}")

# ---------------- TAGALL ----------------

async def tagall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat = update.effective_chat.id
    cursor.execute(
        "SELECT DISTINCT user_id FROM users WHERE chat_id=?",
        (chat,)
    )
    members = cursor.fetchall()
    text = ""
    for m in members:
        text += f"[user](tg://user?id={m[0]}) "
    await update.message.reply_text(
        text,
        parse_mode="Markdown"
    )

# ---------------- HELPER: RESOLVE USERNAME ----------------

async def resolve_username(update: Update, context: ContextTypes.DEFAULT_TYPE, username: str):
    """
    Find user_id for a given @username.
    1. Look in local database.
    2. Try to get the member directly from the group using get_chat_member (username without @).
    3. Fall back to context.bot.get_chat (if user has started bot or is public).
    Returns (user_id, None) or (None, error_message).
    """
    username = username.lstrip('@')  # remove @ if present
    chat_id = update.effective_chat.id

    # Step 1: check database
    cursor.execute(
        "SELECT user_id FROM users WHERE chat_id=? AND username=? COLLATE NOCASE",
        (chat_id, username)
    )
    row = cursor.fetchone()
    if row:
        logger.info(f"Found user {row[0]} in database for @{username}")
        return row[0], None

    # Step 2: try get_chat_member (works for any current member) – pass username without @
    try:
        member = await context.bot.get_chat_member(chat_id, username)
        user_id = member.user.id
        # store for future
        cursor.execute(
            "INSERT OR REPLACE INTO users(chat_id, user_id, username) VALUES (?,?,?)",
            (chat_id, user_id, username)
        )
        db.commit()
        logger.info(f"Found user {user_id} via get_chat_member for @{username}")
        return user_id, None
    except Exception as e:
        logger.warning(f"get_chat_member failed for @{username}: {e}")

    # Step 3: try get_chat (if user has started bot or is public) – pass with @ for get_chat
    try:
        chat = await context.bot.get_chat(f"@{username}")
        user_id = chat.id
        cursor.execute(
            "INSERT OR REPLACE INTO users(chat_id, user_id, username) VALUES (?,?,?)",
            (chat_id, user_id, username)
        )
        db.commit()
        logger.info(f"Found user {user_id} via get_chat for @{username}")
        return user_id, None
    except Exception as e:
        logger.warning(f"get_chat failed for @{username}: {e}")

    return None, f"User @{username} not found. They must be in the group."

# ---------------- HELPER: GET TARGET USER ----------------

async def get_target_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Extract user ID from:
      - reply to a message
      - numeric ID provided as first argument
      - @username provided as first argument
    Returns (user_id, error_message)
    """
    # 1. Reply
    if update.message.reply_to_message:
        return update.message.reply_to_message.from_user.id, None

    # 2. Arguments
    if not context.args:
        return None, "No user specified. Reply to a message, provide a numeric ID, or use @username."

    arg = context.args[0]

    # Try as numeric ID first
    try:
        return int(arg), None
    except ValueError:
        # Treat as username
        if arg.startswith('@'):
            return await resolve_username(update, context, arg)
        else:
            return None, "Invalid user identifier. Use a numeric ID, @username, or reply to a message."

# ---------------- CHECK SUPERGROUP ----------------

async def require_supergroup(update: Update) -> bool:
    """Return True if chat is a supergroup, otherwise reply and return False."""
    chat = update.effective_chat
    if chat.type != "supergroup":
        await update.message.reply_text(
            "This command only works in **supergroups**. Please convert this group to a supergroup (by adding more members or promoting it) and try again.",
            parse_mode="Markdown"
        )
        return False
    return True

# ---------------- BAN ----------------

async def ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user_id)
        await update.message.reply_text("✅ User banned.")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to ban: {e}")
        logger.error(f"Ban error: {e}")

# ---------------- UNBAN ----------------

async def unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, user_id)
        await update.message.reply_text("✅ User unbanned.")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to unban: {e}")
        logger.error(f"Unban error: {e}")

# ---------------- MUTE ----------------

async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    # Mute only works in supergroups
    if not await require_supergroup(update):
        return

    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return

    minutes = 10
    if len(context.args) > 1:
        try:
            minutes = int(context.args[1])
        except ValueError:
            pass  # keep default if second arg not a number

    until = datetime.utcnow() + timedelta(minutes=minutes)
    try:
        await context.bot.restrict_chat_member(
            update.effective_chat.id,
            user_id,
            ChatPermissions(can_send_messages=False),
            until_date=until
        )
        await update.message.reply_text(f"✅ User muted for {minutes} minutes.")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to mute: {e}")
        logger.error(f"Mute error: {e}")

# ---------------- UNMUTE ----------------

async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    # Unmute only works in supergroups
    if not await require_supergroup(update):
        return

    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return

    try:
        # Reset only send_messages permission – other permissions remain unchanged.
        await context.bot.restrict_chat_member(
            update.effective_chat.id,
            user_id,
            ChatPermissions(can_send_messages=True)
        )
        await update.message.reply_text("✅ User unmuted.")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to unmute: {e}")
        logger.error(f"Unmute error: {e}")

# ---------------- WARN ----------------

WARN_LIMIT = 3
MUTE_DURATION = 60  # minutes

async def warn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return

    # Get target user
    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return

    # Get reason (everything after the first argument)
    if len(context.args) < 2:
        reason = "No reason provided"
    else:
        reason = " ".join(context.args[1:])

    chat = update.effective_chat

    # Insert warn into database
    cursor.execute(
        "INSERT INTO warns (chat_id, user_id, reason, timestamp, warned_by) VALUES (?,?,?,?,?)",
        (chat.id, user_id, reason, int(time.time()), update.effective_user.id)
    )
    db.commit()

    # Count total warns for this user in this chat
    cursor.execute(
        "SELECT COUNT(*) FROM warns WHERE chat_id=? AND user_id=?",
        (chat.id, user_id)
    )
    count = cursor.fetchone()[0]

    await update.message.reply_text(
        f"⚠️ User warned (warning #{count}/{WARN_LIMIT}).\nReason: {reason}"
    )

    # Auto-mute if limit reached
    if count >= WARN_LIMIT:
        # Mute only works in supergroups
        if chat.type == "supergroup":
            until = datetime.utcnow() + timedelta(minutes=MUTE_DURATION)
            try:
                await context.bot.restrict_chat_member(
                    chat.id,
                    user_id,
                    ChatPermissions(can_send_messages=False),
                    until_date=until
                )
                await context.bot.send_message(
                    chat.id,
                    f"User has reached {WARN_LIMIT} warnings. Automatically muted for {MUTE_DURATION} minutes."
                )
            except Exception as e:
                await context.bot.send_message(
                    chat.id,
                    f"Failed to auto-mute: {e}"
                )
                logger.error(f"Auto-mute error: {e}")
        else:
            await context.bot.send_message(
                chat.id,
                f"User has reached {WARN_LIMIT} warnings, but auto‑mute is only available in supergroups."
            )

# ---------------- WARNS (show warnings) ----------------

async def warns(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return

    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return

    chat = update.effective_chat

    cursor.execute(
        "SELECT reason, timestamp, warned_by FROM warns WHERE chat_id=? AND user_id=? ORDER BY timestamp DESC",
        (chat.id, user_id)
    )
    rows = cursor.fetchall()

    if not rows:
        await update.message.reply_text("No warnings for this user.")
        return

    # Get username for display
    cursor.execute(
        "SELECT username FROM users WHERE chat_id=? AND user_id=?",
        (chat.id, user_id)
    )
    user_row = cursor.fetchone()
    username = user_row[0] if user_row else "Unknown"

    text = f"⚠️ **Warnings for {username}** (total {len(rows)}):\n\n"
    for i, (reason, ts, warned_by) in enumerate(rows, 1):
        date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        text += f"{i}. {reason} – {date} (by {warned_by})\n"

    await update.message.reply_text(text, parse_mode="Markdown")

# ---------------- REPORT (public) ----------------

async def report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Must reply to a message
    if not update.message.reply_to_message:
        await update.message.reply_text("Please reply to the message you want to report.")
        return

    reported_msg = update.message.reply_to_message
    chat = update.effective_chat
    reporter = update.effective_user

    # Get list of admins
    admins = await context.bot.get_chat_administrators(chat.id)
    admin_ids = [admin.user.id for admin in admins]

    # Prepare report message
    report_text = (
        f"📢 **Report from {chat.title}**\n"
        f"Reported by: {reporter.full_name} (@{reporter.username})\n"
        f"Reported message by: {reported_msg.from_user.full_name} (@{reported_msg.from_user.username})\n"
        f"Message: {reported_msg.text or '[non‑text message]'}\n"
    )
    if chat.username:
        report_text += f"Link: https://t.me/{chat.username}/{reported_msg.message_id}"

    # Send to each admin (if they have started the bot)
    sent = 0
    for admin_id in admin_ids:
        try:
            await context.bot.send_message(admin_id, report_text, parse_mode="Markdown")
            sent += 1
        except Exception as e:
            logger.warning(f"Could not send report to admin {admin_id}: {e}")

    await update.message.reply_text(f"✅ Report sent to {sent} admin(s).")

# ---------------- FILTER ADD ----------------

async def filter_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if len(context.args) < 2:
        return
    chat = update.effective_chat.id
    word = context.args[0]
    reply = " ".join(context.args[1:])
    cursor.execute(
        "INSERT INTO filters VALUES(?,?,?)",
        (chat, word, reply)
    )
    db.commit()
    await update.message.reply_text("Filter added")

# ---------------- FILTER CHECK ----------------

async def filter_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    chat = update.effective_chat.id
    text = update.message.text.lower()
    cursor.execute(
        "SELECT word,reply FROM filters WHERE chat_id=?",
        (chat,)
    )
    rows = cursor.fetchall()
    for word, reply in rows:
        if word in text:
            await update.message.reply_text(reply)

# ---------------- SET WELCOME ----------------

async def set_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    text = " ".join(context.args)
    cursor.execute(
        "INSERT OR REPLACE INTO welcome(chat_id,text) VALUES (?,?)",
        (update.effective_chat.id, text)
    )
    db.commit()
    await update.message.reply_text("Welcome message saved")

# ---------------- FIXED CAPTCHA WITH TIMEOUT ----------------

async def captcha_timeout(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE):
    """Kick user if they haven't solved the CAPTCHA within 60 seconds."""
    await asyncio.sleep(60)
    # If the user is still in captcha dict (i.e., hasn't solved)
    if user_id in captcha:
        try:
            # Check if user is still in the group (optional, but we attempt to kick)
            await context.bot.ban_chat_member(chat_id, user_id)
            await context.bot.unban_chat_member(chat_id, user_id)  # unban to allow rejoin
            await context.bot.send_message(chat_id, f"User {user_id} was kicked for failing to solve CAPTCHA in time.")
            logger.info(f"Kicked user {user_id} for CAPTCHA timeout")
        except Exception as e:
            logger.error(f"Failed to kick user {user_id} for CAPTCHA timeout: {e}")
        finally:
            # Remove from dict
            captcha.pop(user_id, None)

async def new_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    # Check if bot can restrict members
    bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
    if not bot_member.can_restrict_members:
        logger.warning(f"Bot lacks permission to restrict members in {chat.id}")
        await context.bot.send_message(chat.id, "⚠️ Please grant me **Restrict Members** permission to enable CAPTCHA.")
        return

    for user in update.message.new_chat_members:
        # Ignore the bot itself
        if user.id == context.bot.id:
            continue

        # Store user immediately
        cursor.execute(
            "INSERT OR REPLACE INTO users(chat_id, user_id, username) VALUES (?,?,?)",
            (chat.id, user.id, user.username)
        )
        db.commit()
        logger.info(f"New member {user.id} ({user.username}) stored on join")

        # Generate math problem
        a = random.randint(1, 9)
        b = random.randint(1, 9)
        answer = a + b
        # Create buttons: correct answer and two distractors
        options = [answer, answer+1, answer-1]
        random.shuffle(options)
        buttons = [
            [
                InlineKeyboardButton(str(options[0]), callback_data=f"cap_{user.id}_{options[0]}"),
                InlineKeyboardButton(str(options[1]), callback_data=f"cap_{user.id}_{options[1]}"),
                InlineKeyboardButton(str(options[2]), callback_data=f"cap_{user.id}_{options[2]}")
            ]
        ]

        # Mute the user
        try:
            await context.bot.restrict_chat_member(
                chat.id,
                user.id,
                ChatPermissions(can_send_messages=False)
            )
        except Exception as e:
            logger.error(f"Failed to restrict new member {user.id}: {e}")
            await context.bot.send_message(chat.id, f"❌ Could not restrict {user.first_name}. Make sure I'm admin.")
            continue

        # Send CAPTCHA message
        try:
            msg = await context.bot.send_message(
                chat.id,
                f"{user.first_name}, solve {a}+{b} to prove you're human (60 seconds):",
                reply_markup=InlineKeyboardMarkup(buttons)
            )
        except Exception as e:
            logger.error(f"Failed to send CAPTCHA to {chat.id}: {e}")
            continue

        # Store captcha info and start timeout task
        task = asyncio.create_task(captcha_timeout(chat.id, user.id, context))
        captcha[user.id] = {
            'answer': answer,
            'chat_id': chat.id,
            'task': task,
            'message_id': msg.message_id  # optional, to delete later
        }

async def captcha_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data.split("_")
    uid = int(data[1])
    ans = int(data[2])

    user_data = captcha.get(uid)
    if not user_data:
        await query.edit_message_text("⏰ This CAPTCHA has expired or already been solved.")
        return

    if user_data['answer'] == ans:
        # Correct answer
        try:
            await context.bot.restrict_chat_member(
                user_data['chat_id'],
                uid,
                ChatPermissions(can_send_messages=True)
            )
            await query.edit_message_text("✅ Verification successful! You can now speak.")
            # Cancel the timeout task
            user_data['task'].cancel()
            # Remove from captcha dict
            captcha.pop(uid, None)
        except Exception as e:
            logger.error(f"Failed to unrestrict user {uid}: {e}")
            await query.edit_message_text("❌ Verification failed due to bot permissions.")
    else:
        await query.answer("❌ Wrong answer, try again!", show_alert=True)

# ---------------- CONFIG PANEL ----------------

async def configure(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Only admins can access config panel
    if not await is_admin(update, context):
        await update.callback_query.answer("Only admins can configure the bot.", show_alert=True)
        return

    query = update.callback_query
    await query.answer()
    keyboard = [
        [InlineKeyboardButton("Welcome", callback_data="w")],
        [InlineKeyboardButton("Filters", callback_data="f")],
        [InlineKeyboardButton("Protection", callback_data="p")],
        [InlineKeyboardButton("Back", callback_data="back")]
    ]
    await query.edit_message_text(
        "Configure settings",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

# ---------------- MAIN ----------------

def main():
    app = ApplicationBuilder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("ban", ban))
    app.add_handler(CommandHandler("unban", unban))
    app.add_handler(CommandHandler("mute", mute))
    app.add_handler(CommandHandler("unmute", unmute))
    app.add_handler(CommandHandler("warn", warn))
    app.add_handler(CommandHandler("warns", warns))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("tagall", tagall))
    app.add_handler(CommandHandler("filter", filter_add))
    app.add_handler(CommandHandler("setwelcome", set_welcome))

    # Message handlers – order matters!
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, filter_check))
    app.add_handler(MessageHandler(filters.ALL, store_user))  # stores every message
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, new_member))

    app.add_handler(CallbackQueryHandler(help_button, pattern="help"))
    app.add_handler(CallbackQueryHandler(configure, pattern="config"))
    app.add_handler(CallbackQueryHandler(captcha_button, pattern="cap_"))

    logger.info("Bot started. Press Ctrl+C to stop.")
    app.run_polling()

if __name__ == "__main__":
    main()