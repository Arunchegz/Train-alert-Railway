import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Callable, Optional, Sequence, Tuple

from sqlalchemy import and_, delete, insert, select, update
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from models import DEFAULT_CHECK_INTERVAL_MINUTES, alerts, engine
from railway import IST, get_http_session, now_ist, parse_journey_date, today_ist
from scheduler import scheduler

# ── Config ────────────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")
BOT_API_URL = os.environ.get("BOT_API_URL", "https://api.telegram.org/bot")
MANUAL_CHECK_COOLDOWN_SECONDS = int(os.environ.get("MANUAL_CHECK_COOLDOWN_SECONDS", "30"))
SNOOZE_MINUTES = int(os.environ.get("SNOOZE_MINUTES", "15"))

MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 1440  # 24 hours
INTERVAL_PRESETS = [
    [(1, "1 min"), (3, "3 min"), (5, "5 min")],
    [(10, "10 min"), (30, "30 min"), (60, "1 hour")],
]

logger = logging.getLogger("train-alert.bot")

# ── Conversation states ───────────────────────────────────────────────────────
(
    TRAIN_NUMBER,
    FROM_STATION,
    TO_STATION,
    JOURNEY_DATE,
    CLASS_CODE,
    ALERT_ON,
    CHECK_INTERVAL,
    CONFIRM,
) = range(8)

EDIT_INTERVAL_CUSTOM = 100

CLASS_OPTIONS = [["SL", "3A", "3E"], ["2A", "1A", "CC"], ["2S", "EC", "FC"]]
ALL_CLASSES_ORDERED = [c for row in CLASS_OPTIONS for c in row]
VALID_CLASSES = set(ALL_CLASSES_ORDERED)

ALERT_ON_MAPPING = {
    "Available Only": "AVAILABLE",
    "RAC or Better": "RAC",
    "Waiting List or Better": "WL",
}
ALERT_ON_OPTIONS = [list(ALERT_ON_MAPPING.keys())]

STATION_RE = re.compile(r"^[A-Z0-9]{1,5}$")
INTERVAL_RE = re.compile(r"^\s*(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?\s*$", re.I)

_last_manual_check: dict[str, float] = {}


# ── Interval parsing & formatting ─────────────────────────────────────────────
def parse_interval_minutes(raw: str) -> int:
    """
    Parse user interval input such as '5', '15m', '30 min', '1h', '2 hours' into minutes.
    Valid range: 1 to 1440 minutes (24 hours).
    """
    match = INTERVAL_RE.match(str(raw))
    if not match:
        raise ValueError("Enter a number of minutes (e.g. 2, 15, 45m, or 2h)")

    value = int(match.group(1))
    unit = (match.group(2) or "m").lower()
    minutes = value * 60 if unit.startswith("h") else value

    if not (MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES):
        raise ValueError(
            f"Interval must be between {MIN_INTERVAL_MINUTES} min and {MAX_INTERVAL_MINUTES} min (24h)"
        )
    return minutes


def format_interval(minutes: Optional[int]) -> str:
    """Human-friendly interval label (e.g. '1m', '15m', '1h', '1h 30m')."""
    mins = max(MIN_INTERVAL_MINUTES, int(minutes or DEFAULT_CHECK_INTERVAL_MINUTES))
    if mins < 60:
        return f"{mins}m"
    hours, rem = divmod(mins, 60)
    return f"{hours}h" if rem == 0 else f"{hours}h {rem}m"


def parse_iso_ist(raw: Optional[str]) -> Optional[datetime]:
    """Parse an ISO timestamp string into an IST-aware datetime."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST)
    except ValueError:
        return None


# Alias kept for clarity
parse_snooze_until = parse_iso_ist


# ── Helpers ───────────────────────────────────────────────────────────────────
def _post_telegram_message(payload: dict) -> None:
    """Send a Telegram message via thread-local session, falling back to plain text on 400."""
    if not BOT_TOKEN:
        logger.warning("BOT_TOKEN not configured; skipping Telegram send")
        return

    url = f"{BOT_API_URL}{BOT_TOKEN}/sendMessage"
    session = get_http_session()
    try:
        res = session.post(url, json=payload, timeout=30)
        if res.status_code == 400 and "parse_mode" in payload:
            fallback_payload = {k: v for k, v in payload.items() if k != "parse_mode"}
            session.post(url, json=fallback_payload, timeout=30)
    except Exception as exc:
        logger.error(
            "Failed to send Telegram message to %s: %s",
            payload.get("chat_id"),
            type(exc).__name__,
        )


def send_alert(chat_id: str, message: str) -> None:
    """Send an HTML-formatted alert message without inline buttons."""
    _post_telegram_message(
        {
            "chat_id": str(chat_id),
            "text": message,
            "parse_mode": "HTML",
        }
    )


def send_buzz_message(chat_id: str, alert_id: int, message: str) -> None:
    """Send an HTML-formatted buzz alert with inline Snooze and Stop Alert buttons."""
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"💤 Snooze {SNOOZE_MINUTES}m", callback_data=f"snooze_{alert_id}"
                ),
                InlineKeyboardButton("🛑 Stop Alert", callback_data=f"stop_{alert_id}"),
            ]
        ]
    )
    _post_telegram_message(
        {
            "chat_id": str(chat_id),
            "text": message,
            "parse_mode": "HTML",
            "reply_markup": keyboard.to_dict(),
        }
    )


def stop_buzzer(alert_id: int, chat_id: Optional[str] = None) -> bool:
    """
    Delete an alert (optionally enforcing chat_id ownership) and stop its buzz job.
    Returns True if an alert row was actually deleted.
    """
    conditions = [alerts.c.id == alert_id]
    if chat_id is not None:
        conditions.append(alerts.c.telegram_chat_id == str(chat_id))

    try:
        with engine.begin() as conn:
            result = conn.execute(delete(alerts).where(and_(*conditions)))
            deleted = result.rowcount > 0
    except Exception as exc:
        logger.error("Error deleting alert %s: %s", alert_id, exc)
        return False

    if deleted:
        try:
            scheduler.remove_job(f"buzz_{alert_id}")
        except Exception:
            pass
        logger.info("Stopped buzzer and deleted alert %s", alert_id)

    return deleted


def snooze_buzzer(
    alert_id: int, chat_id: Optional[str] = None, minutes: int = SNOOZE_MINUTES
) -> Optional[datetime]:
    """
    Snooze an alert for `minutes`: stops the active buzz job, sets is_buzzing=False,
    and records snoozed_until in IST.
    """
    resume_at = now_ist() + timedelta(minutes=minutes)
    resume_iso = resume_at.isoformat(timespec="seconds")

    conditions = [alerts.c.id == alert_id]
    if chat_id is not None:
        conditions.append(alerts.c.telegram_chat_id == str(chat_id))

    try:
        with engine.begin() as conn:
            result = conn.execute(
                update(alerts)
                .where(and_(*conditions))
                .values(is_buzzing=False, snoozed_until=resume_iso)
            )
            updated = result.rowcount > 0
    except Exception as exc:
        logger.error("Error snoozing alert %s: %s", alert_id, exc)
        return None

    if not updated:
        return None

    try:
        scheduler.remove_job(f"buzz_{alert_id}")
    except Exception:
        pass

    logger.info("Snoozed alert %s until %s", alert_id, resume_iso)
    return resume_at


def toggle_pause_alert(alert_id: int, chat_id: str) -> Optional[bool]:
    """
    Toggle pause/resume for an alert owned by chat_id.
    - If paused or actively snoozed: resumes immediately (is_paused=False, snoozed_until=None).
    - If active: pauses (is_paused=True, is_buzzing=False, snoozed_until=None) and stops buzz job.
    """
    try:
        with engine.begin() as conn:
            row = conn.execute(
                select(alerts.c.id, alerts.c.is_paused, alerts.c.snoozed_until).where(
                    and_(
                        alerts.c.id == alert_id,
                        alerts.c.telegram_chat_id == str(chat_id),
                    )
                )
            ).first()
            if not row:
                return None

            snooze_dt = parse_snooze_until(row.snoozed_until)
            is_snoozed = bool(snooze_dt and snooze_dt > now_ist())
            new_paused = False if (bool(row.is_paused) or is_snoozed) else True

            values = {"is_paused": new_paused, "snoozed_until": None}
            if new_paused:
                values["is_buzzing"] = False

            conn.execute(
                update(alerts)
                .where(
                    and_(
                        alerts.c.id == alert_id,
                        alerts.c.telegram_chat_id == str(chat_id),
                    )
                )
                .values(**values)
            )
    except Exception as exc:
        logger.error("Error toggling pause for alert %s: %s", alert_id, exc)
        return None

    if new_paused:
        try:
            scheduler.remove_job(f"buzz_{alert_id}")
        except Exception:
            pass
        logger.info("Paused alert %s", alert_id)
    else:
        logger.info("Resumed alert %s", alert_id)

    return new_paused


def update_alert_interval(alert_id: int, chat_id: str, minutes: int) -> bool:
    """Update check_interval_minutes for an alert owned by chat_id."""
    try:
        with engine.begin() as conn:
            result = conn.execute(
                update(alerts)
                .where(
                    and_(
                        alerts.c.id == alert_id,
                        alerts.c.telegram_chat_id == str(chat_id),
                    )
                )
                .values(check_interval_minutes=minutes)
            )
            return result.rowcount > 0
    except Exception as exc:
        logger.error("Error updating interval for alert %s: %s", alert_id, exc)
        return False


def _build_class_keyboard(selected: set[str]) -> InlineKeyboardMarkup:
    """Build an inline multi-select keyboard for Indian Railways travel classes."""
    rows = []
    for row_codes in CLASS_OPTIONS:
        rows.append(
            [
                InlineKeyboardButton(
                    f"✅ {code}" if code in selected else f"⬜ {code}",
                    callback_data=f"cls_toggle:{code}",
                )
                for code in row_codes
            ]
        )

    rows.append(
        [
            InlineKeyboardButton("☑️ Select All", callback_data="cls_all"),
            InlineKeyboardButton("🗑️ Clear", callback_data="cls_clear"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                f"Done ({len(selected)} selected) ➡️",
                callback_data="cls_done",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def _build_add_interval_keyboard() -> InlineKeyboardMarkup:
    """Inline preset + custom keyboard used during /addalert."""
    rows = [
        [
            InlineKeyboardButton(label, callback_data=f"add_intv:{mins}")
            for mins, label in preset_row
        ]
        for preset_row in INTERVAL_PRESETS
    ]
    rows.append([InlineKeyboardButton("✏️ Custom value", callback_data="add_intv:custom")])
    return InlineKeyboardMarkup(rows)


def _build_edit_interval_keyboard(alert_id: int, current_mins: int) -> InlineKeyboardMarkup:
    """Inline preset + custom + back keyboard for editing an existing alert's interval."""
    rows = []
    for preset_row in INTERVAL_PRESETS:
        rows.append(
            [
                InlineKeyboardButton(
                    f"✅ {label}" if mins == current_mins else label,
                    callback_data=f"edit_intv_set:{alert_id}:{mins}",
                )
                for mins, label in preset_row
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("✏️ Custom", callback_data=f"edit_intv_custom:{alert_id}"),
            InlineKeyboardButton("⬅️ Back", callback_data="edit_intv_back"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _build_myalerts_keyboard(rows: Sequence) -> InlineKeyboardMarkup:
    """Build one-tap Pause/Resume, Interval, and Delete buttons for each alert."""
    current = now_ist()
    buttons = []
    for i, row in enumerate(rows, 1):
        snooze_dt = parse_snooze_until(getattr(row, "snoozed_until", None))
        is_inactive = bool(getattr(row, "is_paused", False)) or bool(
            snooze_dt and snooze_dt > current
        )
        interval_label = format_interval(getattr(row, "check_interval_minutes", None))

        pause_btn = (
            InlineKeyboardButton(f"▶️ #{i} Resume", callback_data=f"alert_pause_{row.id}")
            if is_inactive
            else InlineKeyboardButton(f"⏸️ #{i} Pause", callback_data=f"alert_pause_{row.id}")
        )
        interval_btn = InlineKeyboardButton(
            f"⏱️ {interval_label}", callback_data=f"alert_intv_{row.id}"
        )
        delete_btn = InlineKeyboardButton(
            f"🗑️ #{i}", callback_data=f"alert_del_{row.id}"
        )
        buttons.append([pause_btn, interval_btn, delete_btn])
    return InlineKeyboardMarkup(buttons)


def parse_class_list(raw: str) -> list[str]:
    """
    Parse single, comma/space-separated travel classes, or 'ALL'.
    Raises ValueError if empty or if any token is not a valid class code.
    """
    cleaned = raw.strip().upper()
    if not cleaned:
        raise ValueError("No class provided")
    if cleaned == "ALL":
        return list(ALL_CLASSES_ORDERED)

    tokens = [tok for tok in re.split(r"[,\s]+", cleaned) if tok]
    if not tokens:
        raise ValueError("No class provided")

    invalid = [tok for tok in tokens if tok not in VALID_CLASSES]
    if invalid:
        raise ValueError(f"Invalid class code(s): {', '.join(invalid)}")

    selected_set = set(tokens)
    return [c for c in ALL_CLASSES_ORDERED if c in selected_set]


def _format_last_status(raw_status: Optional[str]) -> str:
    if raw_status == "IRCTC_MAINTENANCE":
        return "IRCTC Maintenance (23:45–05:00 IST)"
    if raw_status == "NETWORK_ERROR":
        return "Network Error (Retrying...)"
    if raw_status == "TIMEOUT":
        return "Upstream Timeout (Retrying...)"
    if raw_status:
        return raw_status
    return "Pending..."


def _format_alert_state(row) -> str:
    if getattr(row, "is_paused", False):
        return "⏸️ Paused"
    snooze_dt = parse_snooze_until(getattr(row, "snoozed_until", None))
    if snooze_dt and snooze_dt > now_ist():
        return f"💤 Snoozed until {snooze_dt.strftime('%H:%M IST')}"
    if row.is_buzzing:
        return "🔔 Buzzing — seats available!"
    return "⏳ Watching"


def format_alert_list(rows: Sequence, header: str) -> str:
    """Render a user's alerts safely in Telegram HTML format."""
    lines = [header, ""]
    for i, row in enumerate(rows, 1):
        state = _format_alert_state(row)
        interval_str = format_interval(getattr(row, "check_interval_minutes", None))
        last_status = html.escape(_format_last_status(row.last_checked_status))
        last_time = html.escape(row.last_checked_time) if row.last_checked_time else ""
        check_line = (
            f"   Last Check: <code>{last_status}</code> at {last_time}"
            if last_time
            else f"   Last Check: <code>{last_status}</code>"
        )
        lines.append(
            f"{i}. Train <b>{html.escape(row.train_number)}</b> | "
            f"{html.escape(row.from_station)} → {html.escape(row.to_station)}\n"
            f"   Date: {html.escape(row.journey_date)} | "
            f"Class: <b>{html.escape(row.class_code)}</b> | "
            f"Rule: {html.escape(row.alert_on or 'AVAILABLE')} | "
            f"Every <b>{interval_str}</b> | {state}\n"
            f"{check_line}"
        )
    return "\n".join(lines)


# ── Inline button handlers ────────────────────────────────────────────────────
async def handle_stop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    await query.answer()

    if not query.data.startswith("stop_") or not query.message:
        return

    try:
        alert_id = int(query.data.split("_", 1)[1])
    except (ValueError, IndexError):
        return

    chat_id = str(query.message.chat_id)
    deleted = await asyncio.to_thread(stop_buzzer, alert_id, chat_id)

    if not deleted:
        try:
            await query.edit_message_text(
                text=f"{html.escape(query.message.text or '')}\n\nℹ️ This alert was already stopped or removed.",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    stopped_suffix = (
        "\n\n✅ <b>Alert stopped.</b> You won't receive further notifications for this alert."
    )
    try:
        await query.edit_message_text(
            text=f"{html.escape(query.message.text or '')}{stopped_suffix}",
            parse_mode="HTML",
        )
    except Exception:
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="✅ <b>Alert stopped.</b> You won't receive further notifications.",
            parse_mode="HTML",
        )


async def handle_snooze_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Snooze a buzzing alert for SNOOZE_MINUTES (default 15m)."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return

    try:
        alert_id = int(query.data.split("_", 1)[1])
    except (ValueError, IndexError):
        await query.answer()
        return

    chat_id = str(query.message.chat_id)
    resume_at = await asyncio.to_thread(snooze_buzzer, alert_id, chat_id, SNOOZE_MINUTES)

    if resume_at is None:
        await query.answer("Alert no longer exists.", show_alert=True)
        try:
            await query.edit_message_text(
                text=f"{html.escape(query.message.text or '')}\n\nℹ️ This alert was already stopped or removed.",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    resume_str = resume_at.strftime("%H:%M IST")
    await query.answer(f"💤 Snoozed until {resume_str}")

    snooze_suffix = (
        f"\n\n💤 <b>Snoozed for {SNOOZE_MINUTES} min.</b> "
        f"Checking will resume automatically at <b>{resume_str}</b>."
    )
    try:
        await query.edit_message_text(
            text=f"{html.escape(query.message.text or '')}{snooze_suffix}",
            parse_mode="HTML",
        )
    except Exception:
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=(
                f"💤 <b>Alert snoozed for {SNOOZE_MINUTES} min.</b> "
                f"Resuming at <b>{resume_str}</b>."
            ),
            parse_mode="HTML",
        )


async def _refresh_myalerts_message(query, chat_id: str) -> None:
    rows = await asyncio.to_thread(_fetch_user_alerts, chat_id)
    if not rows:
        try:
            await query.edit_message_text("You have no active alerts.")
        except Exception:
            pass
        return

    text = format_alert_list(rows, "📋 <b>Your alerts:</b>")
    try:
        await query.edit_message_text(
            text=text,
            parse_mode="HTML",
            reply_markup=_build_myalerts_keyboard(rows),
        )
    except Exception:
        pass


async def handle_myalerts_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle one-tap Pause/Resume, Delete, and Interval-menu buttons inside /myalerts."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return

    chat_id = str(query.message.chat_id)

    # Open per-alert interval picker
    if query.data.startswith("alert_intv_"):
        try:
            alert_id = int(query.data.split("_", 2)[2])
        except (ValueError, IndexError):
            await query.answer()
            return

        row = await asyncio.to_thread(_fetch_single_alert, alert_id, chat_id)
        if not row:
            await query.answer("Alert no longer exists.", show_alert=True)
            await _refresh_myalerts_message(query, chat_id)
            return

        current_mins = int(
            getattr(row, "check_interval_minutes", None) or DEFAULT_CHECK_INTERVAL_MINUTES
        )
        await query.answer()
        try:
            await query.edit_message_text(
                text=(
                    "⏱️ <b>Update Check Interval</b>\n\n"
                    f"Train <b>{html.escape(row.train_number)}</b> "
                    f"({html.escape(row.from_station)} → {html.escape(row.to_station)}, "
                    f"{html.escape(row.journey_date)}, <b>{html.escape(row.class_code)}</b>)\n"
                    f"Current interval: <b>{format_interval(current_mins)}</b>\n\n"
                    "Choose a new interval or tap <b>✏️ Custom</b>:"
                ),
                parse_mode="HTML",
                reply_markup=_build_edit_interval_keyboard(alert_id, current_mins),
            )
        except Exception:
            pass
        return

    # Save preset interval from picker
    if query.data.startswith("edit_intv_set:"):
        parts = query.data.split(":")
        if len(parts) != 3:
            await query.answer()
            return
        try:
            alert_id = int(parts[1])
            minutes = int(parts[2])
        except ValueError:
            await query.answer()
            return

        if not (MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES):
            await query.answer("Invalid interval.", show_alert=True)
            return

        updated = await asyncio.to_thread(update_alert_interval, alert_id, chat_id, minutes)
        if updated:
            await query.answer(f"⏱️ Updated to every {format_interval(minutes)}")
        else:
            await query.answer("Alert no longer exists.", show_alert=True)
        await _refresh_myalerts_message(query, chat_id)
        return

    # Return from interval picker to /myalerts list
    if query.data == "edit_intv_back":
        await query.answer()
        await _refresh_myalerts_message(query, chat_id)
        return

    # Pause / Resume / Delete
    match = re.match(r"^alert_(pause|del)_(\d+)$", query.data)
    if not match:
        await query.answer()
        return

    action, raw_id = match.groups()
    alert_id = int(raw_id)

    if action == "pause":
        new_state = await asyncio.to_thread(toggle_pause_alert, alert_id, chat_id)
        if new_state is None:
            await query.answer("Alert no longer exists.", show_alert=True)
        elif new_state:
            await query.answer("⏸️ Alert paused")
        else:
            await query.answer("▶️ Alert resumed")
    elif action == "del":
        deleted = await asyncio.to_thread(stop_buzzer, alert_id, chat_id)
        if deleted:
            await query.answer("🗑️ Alert deleted")
        else:
            await query.answer("Alert already deleted.", show_alert=True)

    await _refresh_myalerts_message(query, chat_id)


# ── Custom interval edit conversation (from /myalerts -> ⏱️ -> ✏️ Custom) ──────
async def edit_interval_custom_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return ConversationHandler.END

    try:
        alert_id = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.answer()
        return ConversationHandler.END

    chat_id = str(query.message.chat_id)
    row = await asyncio.to_thread(_fetch_single_alert, alert_id, chat_id)
    if not row:
        await query.answer("Alert no longer exists.", show_alert=True)
        await _refresh_myalerts_message(query, chat_id)
        return ConversationHandler.END

    context.user_data["edit_interval_alert_id"] = alert_id
    await query.answer()

    try:
        await query.edit_message_text(
            text=(
                f"✏️ <b>Custom Check Interval</b> for Train <b>{html.escape(row.train_number)}</b> "
                f"({html.escape(row.class_code)})\n\n"
                "Reply with a number of minutes between <b>1</b> and <b>1440</b> "
                "(e.g. <code>2</code>, <code>15</code>, <code>45m</code>, or <code>2h</code>).\n"
                "Send /cancel to keep the current interval."
            ),
            parse_mode="HTML",
        )
    except Exception:
        await query.message.reply_text(
            "Reply with a custom check interval (1–1440 minutes, e.g. <code>2</code>, <code>15</code>, or <code>2h</code>), or /cancel:",
            parse_mode="HTML",
        )
    return EDIT_INTERVAL_CUSTOM


async def edit_interval_custom_save(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    alert_id = context.user_data.get("edit_interval_alert_id")
    if alert_id is None:
        return ConversationHandler.END

    try:
        minutes = parse_interval_minutes(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(
            f"⚠️ {html.escape(str(exc))}. Try again or send /cancel:",
            parse_mode="HTML",
        )
        return EDIT_INTERVAL_CUSTOM

    chat_id = str(update.effective_chat.id)
    updated = await asyncio.to_thread(update_alert_interval, alert_id, chat_id, minutes)
    context.user_data.pop("edit_interval_alert_id", None)

    if not updated:
        await update.message.reply_text("ℹ️ That alert no longer exists.")
        return ConversationHandler.END

    await update.message.reply_text(
        f"✅ Check interval updated to every <b>{format_interval(minutes)}</b>.",
        parse_mode="HTML",
    )

    rows = await asyncio.to_thread(_fetch_user_alerts, chat_id)
    if rows:
        await update.message.reply_text(
            format_alert_list(rows, "📋 <b>Your alerts:</b>"),
            parse_mode="HTML",
            reply_markup=_build_myalerts_keyboard(rows),
        )
    return ConversationHandler.END


# ── /start & /help ────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "👋 Welcome to <b>Train Alert Bot</b>!\n\n"
        "I'll notify you the moment a ticket matches your alert on IRCTC.\n\n"
        "<b>Commands:</b>\n"
        "/addalert — Add a new train alert (multi-class & custom interval)\n"
        "/myalerts — View, pause/resume, change interval, or delete alerts\n"
        "/deletealert — Delete a saved alert by number\n"
        "/checkstatus — Manually check all your active alerts now\n"
        "/cancel — Cancel current operation\n"
        "/help — Show this message",
        parse_mode="HTML",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start(update, context)


# ── /checkstatus ──────────────────────────────────────────────────────────────
async def check_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manually trigger an immediate forced check scoped only to the requesting user."""
    chat_id = str(update.effective_chat.id)
    now = time.monotonic()
    last_run = _last_manual_check.get(chat_id, 0.0)
    remaining = int(MANUAL_CHECK_COOLDOWN_SECONDS - (now - last_run))

    if remaining > 0:
        await update.message.reply_text(
            f"⏳ Please wait {remaining}s before running another manual check."
        )
        return

    check_alerts_fn: Optional[Callable[..., None]] = context.bot_data.get(
        "check_alerts_fn"
    )
    if not check_alerts_fn:
        await update.message.reply_text("⚠️ Checker service is not ready yet.")
        return

    _last_manual_check[chat_id] = now
    await update.message.reply_text("🔍 Checking your alerts now...")

    try:
        await asyncio.to_thread(check_alerts_fn, chat_id, True)
        await update.message.reply_text("✅ Check complete. Use /myalerts to see the latest status.")
    except Exception as exc:
        logger.exception("Manual check failed for chat %s: %s", chat_id, exc)
        await update.message.reply_text("❌ Check failed due to an internal error. Please try again.")


# ── /myalerts ─────────────────────────────────────────────────────────────────
def _fetch_user_alerts(chat_id: str):
    with engine.connect() as conn:
        return conn.execute(
            select(alerts)
            .where(alerts.c.telegram_chat_id == chat_id)
            .order_by(alerts.c.id.asc())
        ).fetchall()


def _fetch_single_alert(alert_id: int, chat_id: str):
    with engine.connect() as conn:
        return conn.execute(
            select(alerts).where(
                and_(
                    alerts.c.id == alert_id,
                    alerts.c.telegram_chat_id == str(chat_id),
                )
            )
        ).first()


async def my_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    rows = await asyncio.to_thread(_fetch_user_alerts, chat_id)

    if not rows:
        await update.message.reply_text("You have no active alerts.")
        return

    text = format_alert_list(rows, "📋 <b>Your alerts:</b>")
    await update.message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=_build_myalerts_keyboard(rows),
    )


# ── /addalert conversation ────────────────────────────────────────────────────
async def add_alert_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text(
        "🚆 Let's set up a new alert.\n\n"
        "Enter the <b>train number</b> (e.g. 12345):",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )
    return TRAIN_NUMBER


async def recv_train_number(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if not (text.isdigit() and 4 <= len(text) <= 5):
        await update.message.reply_text("⚠️ Please enter a valid 4- or 5-digit train number:")
        return TRAIN_NUMBER
    context.user_data["train_number"] = text
    await update.message.reply_text(
        "Enter the <b>FROM station code</b> (e.g. CLT or NDLS):",
        parse_mode="HTML",
    )
    return FROM_STATION


async def recv_from_station(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    code = update.message.text.strip().upper()
    if not STATION_RE.match(code):
        await update.message.reply_text("⚠️ Enter a valid station code (1–5 letters/digits, e.g. CLT):")
        return FROM_STATION
    context.user_data["from_station"] = code
    await update.message.reply_text(
        "Enter the <b>TO station code</b> (e.g. ERS or MMCT):",
        parse_mode="HTML",
    )
    return TO_STATION


async def recv_to_station(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    code = update.message.text.strip().upper()
    if not STATION_RE.match(code):
        await update.message.reply_text("⚠️ Enter a valid station code (1–5 letters/digits, e.g. ERS):")
        return TO_STATION
    if code == context.user_data.get("from_station"):
        await update.message.reply_text("⚠️ Destination station cannot be the same as origin. Enter TO station code:")
        return TO_STATION
    context.user_data["to_station"] = code
    await update.message.reply_text(
        "Enter the <b>journey date</b> in DD-MM-YYYY format (e.g. 25-12-2026):",
        parse_mode="HTML",
    )
    return JOURNEY_DATE


async def recv_journey_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    try:
        parsed = parse_journey_date(text)
    except ValueError:
        await update.message.reply_text(
            "⚠️ Invalid date format. Please use DD-MM-YYYY (e.g. 25-12-2026):"
        )
        return JOURNEY_DATE

    if parsed < today_ist():
        await update.message.reply_text(
            "⚠️ Journey date cannot be in the past. Please enter today or a future date (DD-MM-YYYY):"
        )
        return JOURNEY_DATE

    context.user_data["journey_date"] = parsed.strftime("%d-%m-%Y")
    context.user_data["selected_classes"] = set()

    await update.message.reply_text(
        "Choose one or more <b>travel classes</b>:\n"
        "<i>Tap classes below to toggle, then tap <b>Done</b> — or type codes like "
        "<code>SL, 3A, 3E</code> or <code>ALL</code>.</i>",
        parse_mode="HTML",
        reply_markup=_build_class_keyboard(set()),
    )
    return CLASS_CODE


async def recv_class_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle inline multi-select toggles for travel classes."""
    query = update.callback_query
    if not query or not query.data:
        return CLASS_CODE

    selected: set[str] = context.user_data.setdefault("selected_classes", set())
    data = query.data

    if data.startswith("cls_toggle:"):
        code = data.split(":", 1)[1]
        if code in VALID_CLASSES:
            if code in selected:
                selected.remove(code)
            else:
                selected.add(code)
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=_build_class_keyboard(selected))
        except Exception:
            pass
        return CLASS_CODE

    if data == "cls_all":
        selected.update(VALID_CLASSES)
        await query.answer("Selected all classes")
        try:
            await query.edit_message_reply_markup(reply_markup=_build_class_keyboard(selected))
        except Exception:
            pass
        return CLASS_CODE

    if data == "cls_clear":
        selected.clear()
        await query.answer("Cleared selection")
        try:
            await query.edit_message_reply_markup(reply_markup=_build_class_keyboard(selected))
        except Exception:
            pass
        return CLASS_CODE

    if data == "cls_done":
        if not selected:
            await query.answer("Please select at least one travel class!", show_alert=True)
            return CLASS_CODE

        ordered = [c for c in ALL_CLASSES_ORDERED if c in selected]
        context.user_data["class_codes"] = ordered
        await query.answer()

        try:
            await query.edit_message_text(
                f"✅ Selected travel class(es): <b>{html.escape(', '.join(ordered))}</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass

        await query.message.reply_text(
            "Choose the <b>notification condition</b>:",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardMarkup(
                ALERT_ON_OPTIONS, one_time_keyboard=True, resize_keyboard=True
            ),
        )
        return ALERT_ON

    await query.answer()
    return CLASS_CODE


async def recv_class_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Text fallback allowing comma/space-separated travel classes or 'ALL'."""
    try:
        ordered = parse_class_list(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(
            f"⚠️ {exc}.\n"
            f"Valid options: {', '.join(ALL_CLASSES_ORDERED)} (or type <code>ALL</code>, "
            "or use the buttons above).",
            parse_mode="HTML",
        )
        return CLASS_CODE

    context.user_data["class_codes"] = ordered
    await update.message.reply_text(
        f"✅ Selected: <b>{html.escape(', '.join(ordered))}</b>\n\n"
        "Choose the <b>notification condition</b>:",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardMarkup(
            ALERT_ON_OPTIONS, one_time_keyboard=True, resize_keyboard=True
        ),
    )
    return ALERT_ON


async def recv_alert_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    choice = update.message.text.strip()
    if choice not in ALERT_ON_MAPPING:
        await update.message.reply_text(
            "⚠️ Please choose one of the options from the keyboard."
        )
        return ALERT_ON

    context.user_data["alert_on"] = ALERT_ON_MAPPING[choice]
    context.user_data["alert_on_label"] = choice

    await update.message.reply_text(
        "⏱️ Choose how often to check this alert:\n"
        "<i>Pick a preset below, tap <b>✏️ Custom</b>, or type a value like "
        "<code>2</code>, <code>15</code>, or <code>2h</code>.</i>",
        parse_mode="HTML",
        reply_markup=_build_add_interval_keyboard(),
    )
    return CHECK_INTERVAL


def _build_confirm_summary(d: dict) -> str:
    class_list = d.get("class_codes", [])
    classes_str = ", ".join(class_list)
    count_note = f" ({len(class_list)} alerts)" if len(class_list) > 1 else ""
    interval_str = format_interval(d.get("check_interval_minutes"))
    alert_label = d.get("alert_on_label") or d.get("alert_on", "AVAILABLE")

    return (
        "📝 <b>Alert summary:</b>\n\n"
        f"Train    : {html.escape(d['train_number'])}\n"
        f"From     : {html.escape(d['from_station'])}\n"
        f"To       : {html.escape(d['to_station'])}\n"
        f"Date     : {html.escape(d['journey_date'])}\n"
        f"Class(es): <b>{html.escape(classes_str)}</b>{count_note}\n"
        f"Alert On : {html.escape(alert_label)}\n"
        f"Interval : Every <b>{interval_str}</b>\n\n"
        "Confirm? (Yes / No)"
    )


async def recv_interval_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle preset or custom button taps during /addalert."""
    query = update.callback_query
    if not query or not query.data:
        return CHECK_INTERVAL

    val = query.data.split(":", 1)[1]
    if val == "custom":
        await query.answer()
        try:
            await query.edit_message_text(
                "✏️ Enter your custom check interval in minutes (<b>1–1440</b>), "
                "e.g. <code>2</code>, <code>15</code>, <code>45m</code>, or <code>2h</code>:",
                parse_mode="HTML",
            )
        except Exception:
            await query.message.reply_text(
                "✏️ Enter custom check interval (1–1440 minutes, e.g. <code>2</code>, <code>15</code>, or <code>2h</code>):",
                parse_mode="HTML",
            )
        return CHECK_INTERVAL

    try:
        minutes = int(val)
        if not (MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES):
            raise ValueError
    except ValueError:
        await query.answer("Invalid interval.", show_alert=True)
        return CHECK_INTERVAL

    context.user_data["check_interval_minutes"] = minutes
    await query.answer(f"Set to every {format_interval(minutes)}")

    try:
        await query.edit_message_text(
            f"✅ Check interval: <b>Every {format_interval(minutes)}</b>",
            parse_mode="HTML",
        )
    except Exception:
        pass

    await query.message.reply_text(
        _build_confirm_summary(context.user_data),
        parse_mode="HTML",
        reply_markup=ReplyKeyboardMarkup(
            [["Yes", "No"]], one_time_keyboard=True, resize_keyboard=True
        ),
    )
    return CONFIRM


async def recv_interval_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle typed custom interval values during /addalert."""
    try:
        minutes = parse_interval_minutes(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(
            f"⚠️ {html.escape(str(exc))}. Please try again (or tap a preset above):",
            parse_mode="HTML",
        )
        return CHECK_INTERVAL

    context.user_data["check_interval_minutes"] = minutes
    await update.message.reply_text(
        _build_confirm_summary(context.user_data),
        parse_mode="HTML",
        reply_markup=ReplyKeyboardMarkup(
            [["Yes", "No"]], one_time_keyboard=True, resize_keyboard=True
        ),
    )
    return CONFIRM


async def recv_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    answer = update.message.text.strip().lower()
    if answer in ("yes", "y"):
        try:
            saved_classes, skipped_classes = await asyncio.to_thread(
                _save_alerts, dict(context.user_data), str(update.effective_chat.id)
            )
            interval_str = format_interval(context.user_data.get("check_interval_minutes"))
            parts = []
            if saved_classes:
                noun = "alert" if len(saved_classes) == 1 else "alerts"
                parts.append(
                    f"✅ Saved {len(saved_classes)} {noun} "
                    f"(<b>{html.escape(', '.join(saved_classes))}</b>, checking every <b>{interval_str}</b>)! "
                    "I'll notify you as soon as a matching seat opens."
                )
            if skipped_classes:
                parts.append(
                    f"ℹ️ Already watching: <b>{html.escape(', '.join(skipped_classes))}</b> "
                    "(skipped duplicates)."
                )
            await update.message.reply_text(
                "\n".join(parts) or "ℹ️ No new alerts were added.",
                parse_mode="HTML",
                reply_markup=ReplyKeyboardRemove(),
            )
        except Exception as exc:
            logger.exception("Error saving alert(s): %s", exc)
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


def _save_alerts(data: dict, chat_id: str) -> Tuple[list[str], list[str]]:
    """Save one alert row per selected class, skipping exact duplicates."""
    class_codes: list[str] = data.get("class_codes") or [data["class_code"]]
    interval_mins = int(data.get("check_interval_minutes") or DEFAULT_CHECK_INTERVAL_MINUTES)
    saved: list[str] = []
    skipped: list[str] = []

    with engine.begin() as conn:
        existing_rows = conn.execute(
            select(alerts.c.class_code).where(
                and_(
                    alerts.c.telegram_chat_id == str(chat_id),
                    alerts.c.train_number == data["train_number"],
                    alerts.c.from_station == data["from_station"],
                    alerts.c.to_station == data["to_station"],
                    alerts.c.journey_date == data["journey_date"],
                )
            )
        ).fetchall()
        existing_classes = {row[0] for row in existing_rows}

        for cls_code in class_codes:
            if cls_code in existing_classes:
                skipped.append(cls_code)
                continue
            conn.execute(
                insert(alerts).values(
                    train_number=data["train_number"],
                    from_station=data["from_station"],
                    to_station=data["to_station"],
                    journey_date=data["journey_date"],
                    class_code=cls_code,
                    telegram_chat_id=str(chat_id),
                    is_buzzing=False,
                    is_paused=False,
                    snoozed_until=None,
                    alert_on=data.get("alert_on", "AVAILABLE"),
                    check_interval_minutes=interval_mins,
                    last_checked_status=None,
                    last_checked_time=None,
                )
            )
            saved.append(cls_code)

    return saved, skipped


# ── /deletealert ──────────────────────────────────────────────────────────────
async def delete_alert(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    rows = await asyncio.to_thread(_fetch_user_alerts, chat_id)

    if not rows:
        await update.message.reply_text("You have no alerts to delete.")
        return

    if not context.args:
        text = format_alert_list(
            rows,
            "Which alert do you want to delete?\n"
            "Tap a button below or use: <code>/deletealert &lt;number&gt;</code>",
        )
        await update.message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=_build_myalerts_keyboard(rows),
        )
        return

    try:
        index = int(context.args[0])
        if not (1 <= index <= len(rows)):
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            f"⚠️ Please provide a number between 1 and {len(rows)}.\n"
            "Use /deletealert to see the list."
        )
        return

    target = rows[index - 1]
    await asyncio.to_thread(stop_buzzer, target.id, chat_id)

    msg = (
        f"🗑️ Deleted alert for train <b>{html.escape(target.train_number)}</b> "
        f"({html.escape(target.from_station)} → {html.escape(target.to_station)}, "
        f"{html.escape(target.journey_date)}, {html.escape(target.class_code)})."
    )
    await update.message.reply_text(msg, parse_mode="HTML")


# ── App builder ───────────────────────────────────────────────────────────────
def build_application(
    check_alerts_fn: Optional[Callable[..., None]] = None,
) -> Application:
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(10)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(10)
        .build()
    )

    if check_alerts_fn is not None:
        app.bot_data["check_alerts_fn"] = check_alerts_fn

    add_conv_handler = ConversationHandler(
        entry_points=[CommandHandler("addalert", add_alert_start)],
        states={
            TRAIN_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_train_number)],
            FROM_STATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_from_station)],
            TO_STATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_to_station)],
            JOURNEY_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_journey_date)],
            CLASS_CODE: [
                CallbackQueryHandler(recv_class_toggle, pattern=r"^cls_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, recv_class_text),
            ],
            ALERT_ON: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_alert_on)],
            CHECK_INTERVAL: [
                CallbackQueryHandler(recv_interval_callback, pattern=r"^add_intv:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, recv_interval_text),
            ],
            CONFIRM: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_confirm)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    edit_interval_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(edit_interval_custom_start, pattern=r"^edit_intv_custom:\d+$")
        ],
        states={
            EDIT_INTERVAL_CUSTOM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, edit_interval_custom_save)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        conversation_timeout=180,
        allow_reentry=True,
    )

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error(
            "Exception while handling Telegram update: %s",
            context.error,
            exc_info=context.error,
        )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("myalerts", my_alerts))
    app.add_handler(CommandHandler("deletealert", delete_alert))
    app.add_handler(CommandHandler("checkstatus", check_status_command))
    app.add_handler(add_conv_handler)
    app.add_handler(edit_interval_conv)
    app.add_handler(CallbackQueryHandler(handle_stop_callback, pattern=r"^stop_\d+$"))
    app.add_handler(CallbackQueryHandler(handle_snooze_callback, pattern=r"^snooze_\d+$"))
    app.add_handler(
        CallbackQueryHandler(
            handle_myalerts_action,
            pattern=r"^(alert_(pause|del|intv)_\d+|edit_intv_set:\d+:\d+|edit_intv_back)$",
        )
    )
    app.add_error_handler(on_error)
    return app
