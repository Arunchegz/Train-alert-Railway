import logging
import os
from datetime import datetime
from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)
from sqlalchemy import insert, select, delete, update
from models import engine, alerts
from railway import _session, BOT_API_URL

# ── Config ────────────────────────────────────────────────────────────────────
BOT_TOKEN   = os.environ.get("BOT_TOKEN", "")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("train-alert-bot")

# ── Conversation states ───────────────────────────────────────────────────────
(
    TRAIN_NUMBER,
    FROM_STATION,
    TO_STATION,
    JOURNEY_DATE,
    CLASS_CODE,
    ALERT_ON,
    CONFIRM,
) = range(7)

CLASS_OPTIONS = [["SL", "3A", "2A"], ["1A", "CC", "2S"], ["EC", "FC"]]

ALERT_ON_OPTIONS = [
    ["Available Only", "RAC or Better", "Waiting List or Better"]
]


# ── Helpers ───────────────────────────────────────────────────────────────────
def send_alert(chat_id: str, message: str) -> None:
    """Send a plain text alert (no inline button), with retry via shared session."""
    try:
        res = _session.post(
            f"{BOT_API_URL}{BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"},
            timeout=30,
        )
        if res.status_code == 400:
            _session.post(
                f"{BOT_API_URL}{BOT_TOKEN}/sendMessage",
                json={"chat_id": chat_id, "text": message},
                timeout=30,
            )
    except Exception as exc:
        logger.error("Failed to send alert to %s: %s", chat_id, exc)


def send_buzz_message(chat_id: str, alert_id: int, message: str) -> None:
    """Send a buzz message with an inline STOP ALERT button, with retry via shared session."""
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛑 Stop Alert", callback_data=f"stop_{alert_id}")]]
    )
    try:
        res = _session.post(
            f"{BOT_API_URL}{BOT_TOKEN}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "Markdown",
                "reply_markup": keyboard.to_dict(),
            },
            timeout=30,
        )
        if res.status_code == 400:
            _session.post(
                f"{BOT_API_URL}{BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": message,
                    "reply_markup": keyboard.to_dict(),
                },
                timeout=30,
            )
    except Exception as exc:
        logger.error("Failed to send buzz to %s: %s", chat_id, exc)


def stop_buzzer(alert_id: int) -> None:
    """
    Stop the buzzer for a specific alert.
    Updates the database and removes the APScheduler job.
    Import scheduler lazily to avoid circular import.
    """
    # Remove APScheduler job first (fix #2)
    try:
        from scheduler import scheduler as _sched
        _sched.remove_job(f"buzz_{alert_id}")
    except Exception:
        pass  # Job may already be gone

    try:
        with engine.connect() as conn:
            conn.execute(
                update(alerts)
                .where(alerts.c.id == alert_id)
                .values(is_buzzing=False)
            )
            conn.execute(delete(alerts).where(alerts.c.id == alert_id))
            conn.commit()
        logger.info(f"Buzzer stopped and alert {alert_id} deleted")
    except Exception as e:
        logger.error(f"Error stopping buzzer/deleting alert {alert_id}: {e}")


# ── Inline button handler ─────────────────────────────────────────────────────
async def handle_stop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    data = query.data
    if not data.startswith("stop_"):
        return

    try:
        alert_id = int(data.split("_", 1)[1])
    except (ValueError, IndexError):
        return

    stop_buzzer(alert_id)

    try:
        await query.edit_message_text(
            text=(
                query.message.text
                + "\n\n✅ *Alert stopped.* You won't receive further notifications for this alert."
            ),
            parse_mode="Markdown",
        )
    except Exception:
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="✅ *Alert stopped.* You won't receive further notifications.",
            parse_mode="Markdown",
        )


# ── /start & /help ────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "👋 Welcome to *Train Alert Bot*!\n\n"
        "I'll notify you the moment a ticket becomes available on IRCTC.\n\n"
        "Commands:\n"
        "  /addalert     — Add a new train alert\n"
        "  /myalerts     — View your active alerts\n"
        "  /deletealert  — Delete a saved alert\n"
        "  /checkstatus  — Manually trigger an alert check\n"
        "  /cancel       — Cancel current operation\n"
        "  /help         — Show this message",
        parse_mode="Markdown",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start(update, context)


# ── /checkstatus ──────────────────────────────────────────────────────────────
async def check_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fix #10: allow manual one-off check from Telegram."""
    chat_id = str(update.effective_chat.id)
    await update.message.reply_text("🔍 Running check now...")
    from main import check_alerts
    check_alerts()
    await update.message.reply_text("✅ Check complete. Use /myalerts to see latest status.")


# ── /myalerts ─────────────────────────────────────────────────────────────────
async def my_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    with engine.connect() as conn:
        rows = conn.execute(
            select(alerts).where(alerts.c.telegram_chat_id == chat_id)
        ).fetchall()

    if not rows:
        await update.message.reply_text("You have no active alerts.")
        return

    lines = ["📋 *Your alerts:*\n"]
    for i, row in enumerate(rows, 1):
        if row.is_buzzing:
            status = "🔔 Buzzing — seats available!"
        else:
            status = "⏳ Watching"

        if row.last_checked_status == "IRCTC_MAINTENANCE":
            last_status = "IRCTC Maintenance (23:45–05:00 IST)"
        elif row.last_checked_status == "NETWORK_ERROR":
            last_status = "Network Error (Retrying...)"
        elif row.last_checked_status:
            last_status = row.last_checked_status
        else:
            last_status = "Pending..."

        last_time = row.last_checked_time if row.last_checked_time else ""
        last_check_info = f"\n   Last Check: `{last_status}` at {last_time}" if last_time else f"\n   Last Check: `{last_status}`"

        lines.append(
            f"{i}. Train *{row.train_number}* | {row.from_station} → {row.to_station}\n"
            f"   Date: {row.journey_date} | Class: {row.class_code} | {status}"
            f"{last_check_info}"
        )
    text = "\n".join(lines)
    try:
        await update.message.reply_text(text, parse_mode="Markdown")
    except Exception:
        await update.message.reply_text(text)


# ── /addalert conversation ────────────────────────────────────────────────────
async def add_alert_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text(
        "🚆 Let's set up a new alert.\n\n"
        "Enter the *train number* (e.g. 12345):",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    return TRAIN_NUMBER


async def recv_train_number(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if not text.isdigit():
        await update.message.reply_text("⚠️ Please enter a valid numeric train number:")
        return TRAIN_NUMBER
    context.user_data["train_number"] = text
    await update.message.reply_text(
        "Enter the *FROM station code* (e.g. NDLS for New Delhi):",
        parse_mode="Markdown",
    )
    return FROM_STATION


async def recv_from_station(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["from_station"] = update.message.text.strip().upper()
    await update.message.reply_text(
        "Enter the *TO station code* (e.g. MMCT for Mumbai Central):",
        parse_mode="Markdown",
    )
    return TO_STATION


async def recv_to_station(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["to_station"] = update.message.text.strip().upper()
    await update.message.reply_text(
        "Enter the *journey date* in DD-MM-YYYY format (e.g. 25-07-2025):",
        parse_mode="Markdown",
    )
    return JOURNEY_DATE


async def recv_journey_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    try:
        datetime.strptime(text, "%d-%m-%Y")
        context.user_data["journey_date"] = text
        await update.message.reply_text(
            "Choose the *travel class*:",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardMarkup(
                CLASS_OPTIONS, one_time_keyboard=True, resize_keyboard=True
            ),
        )
        return CLASS_CODE
    except ValueError:
        await update.message.reply_text(
            "⚠️ Invalid date format. Please use DD-MM-YYYY (e.g. 25-07-2025):"
        )
        return JOURNEY_DATE


async def recv_class_code(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    code = update.message.text.strip().upper()
    valid = {c for row in CLASS_OPTIONS for c in row}
    if code not in valid:
        await update.message.reply_text(
            f"⚠️ Please pick a class from the keyboard. Valid options: {', '.join(sorted(valid))}"
        )
        return CLASS_CODE
    context.user_data["class_code"] = code

    await update.message.reply_text(
        "Choose the *notification condition*:",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardMarkup(
            ALERT_ON_OPTIONS, one_time_keyboard=True, resize_keyboard=True
        ),
    )
    return ALERT_ON


async def recv_alert_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    choice = update.message.text.strip()

    mapping = {
        "Available Only": "AVAILABLE",
        "RAC or Better": "RAC",
        "Waiting List or Better": "WL"
    }

    alert_on_value = mapping.get(choice, "AVAILABLE")
    context.user_data["alert_on"] = alert_on_value

    d = context.user_data
    summary = (
        f"📝 *Alert summary:*\n\n"
        f"Train  : {d['train_number']}\n"
        f"From   : {d['from_station']}\n"
        f"To     : {d['to_station']}\n"
        f"Date   : {d['journey_date']}\n"
        f"Class  : {d['class_code']}\n"
        f"Alert On: {choice}\n\n"
        f"Confirm? (yes / no)"
    )
    await update.message.reply_text(
        summary,
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardMarkup(
            [["Yes", "No"]], one_time_keyboard=True, resize_keyboard=True
        ),
    )
    return CONFIRM


async def recv_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    answer = update.message.text.strip().lower()
    if answer in ("yes", "y"):
        try:
            _save_alert(context.user_data, update.effective_chat.id)
            await update.message.reply_text(
                "✅ Alert saved! I'll notify you as soon as a seat opens.",
                reply_markup=ReplyKeyboardRemove(),
            )
        except Exception as exc:
            logger.exception("Error saving alert: %s", exc)
            await update.message.reply_text(
                "❌ Something went wrong while saving. Please try /addalert again.",
                reply_markup=ReplyKeyboardRemove(),
            )
    else:
        await update.message.reply_text(
            "❌ Alert cancelled. Use /addalert to start over.",
            reply_markup=ReplyKeyboardRemove(),
        )
    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text(
        "Operation cancelled.", reply_markup=ReplyKeyboardRemove()
    )
    return ConversationHandler.END


def _save_alert(data: dict, chat_id: str) -> None:
    with engine.connect() as conn:
        conn.execute(
            insert(alerts).values(
                train_number=data["train_number"],
                from_station=data["from_station"],
                to_station=data["to_station"],
                journey_date=data["journey_date"],
                class_code=data["class_code"],
                telegram_chat_id=str(chat_id),
                notified=False,
                is_buzzing=False,
                alert_on=data.get("alert_on", "AVAILABLE"),
                last_checked_status=None,
                last_checked_time=None,
            )
        )
        conn.commit()


# ── /deletealert ──────────────────────────────────────────────────────────────
async def delete_alert(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)

    with engine.connect() as conn:
        rows = conn.execute(
            select(alerts).where(alerts.c.telegram_chat_id == chat_id)
        ).fetchall()

    if not rows:
        await update.message.reply_text("You have no alerts to delete.")
        return

    if not context.args:
        lines = ["Which alert do you want to delete?\nUse: /deletealert <number>\n"]
        for i, row in enumerate(rows, 1):
            if row.is_buzzing:
                status = "🔔 Buzzing"
            elif row.notified:
                status = "✅ Notified"
            else:
                status = "⏳ Watching"

            if row.last_checked_status == "IRCTC_MAINTENANCE":
                last_status = "IRCTC Maintenance (23:45–05:00 IST)"
            elif row.last_checked_status == "NETWORK_ERROR":
                last_status = "Network Error (Retrying...)"
            elif row.last_checked_status:
                last_status = row.last_checked_status
            else:
                last_status = "Pending..."

            last_time = row.last_checked_time if row.last_checked_time else ""
            last_check_info = f"\n   Last Check: `{last_status}` at {last_time}" if last_time else f"\n   Last Check: `{last_status}`"

            lines.append(
                f"{i}. Train *{row.train_number}* | {row.from_station} → {row.to_station}\n"
                f"   Date: {row.journey_date} | Class: {row.class_code} | {status}"
                f"{last_check_info}"
            )
        text = "\n".join(lines)
        try:
            await update.message.reply_text(text, parse_mode="Markdown")
        except Exception:
            await update.message.reply_text(text)
        return

    try:
        index = int(context.args[0])
        if not (1 <= index <= len(rows)):
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            f"⚠️ Please provide a number between 1 and {len(rows)}.\n"
            f"Use /deletealert to see the list."
        )
        return

    target = rows[index - 1]
    stop_buzzer(target.id)

    msg = (
        f"🗑️ Deleted alert for train *{target.train_number}* "
        f"({target.from_station} → {target.to_station}, "
        f"{target.journey_date}, {target.class_code})."
    )
    try:
        await update.message.reply_text(msg, parse_mode="Markdown")
    except Exception:
        await update.message.reply_text(msg.replace("*", ""))


# ── App builder ───────────────────────────────────────────────────────────────
def build_application() -> Application:
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        # Longer network timeouts help absorb brief Telegram API latency.
        .connect_timeout(10)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(10)
        .build()
    )

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("addalert", add_alert_start)],
        states={
            TRAIN_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_train_number)],
            FROM_STATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_from_station)],
            TO_STATION:   [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_to_station)],
            JOURNEY_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_journey_date)],
            CLASS_CODE:   [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_class_code)],
            ALERT_ON:     [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_alert_on)],
            CONFIRM:      [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_confirm)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error("Exception while handling Telegram update: %s", context.error, exc_info=context.error)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("myalerts", my_alerts))
    app.add_handler(CommandHandler("deletealert", delete_alert))
    app.add_handler(CommandHandler("checkstatus", check_status_command))
    app.add_handler(conv_handler)
    app.add_handler(CallbackQueryHandler(handle_stop_callback, pattern=r"^stop_\d+$"))
    app.add_error_handler(on_error)

    return app
