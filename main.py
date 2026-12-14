import asyncio
import hashlib
import html
import logging
import os
import secrets
from contextlib import asynccontextmanager
from typing import Optional

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED
from fastapi import FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, delete, insert, select, update
from telegram import Update

from models import DEFAULT_CHECK_INTERVAL_MINUTES, alerts, engine, init_db
from railway import IST, get_status, now_ist, parse_journey_date, today_ist
from scheduler import scheduler
from telegram_bot import (
    BOT_TOKEN,
    MAX_INTERVAL_MINUTES,
    MIN_INTERVAL_MINUTES,
    SNOOZE_MINUTES,
    STATION_RE,
    WEBHOOK_URL,
    build_application,
    parse_class_list,
    parse_iso_ist,
    parse_snooze_until,
    send_alert,
    send_buzz_message,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("train-alert")

ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "")
BUZZ_INTERVAL_SECONDS = int(os.environ.get("BUZZ_INTERVAL_SECONDS", "15"))
TEST_CHECK_SECRET = os.environ.get("TEST_CHECK_SECRET", "")

# Grace window prevents scheduler jitter (e.g. 59.8s elapsed) from skipping a 1-min alert
INTERVAL_GRACE_SECONDS = 15

# Use explicit WEBHOOK_SECRET if provided, else derive a deterministic token from BOT_TOKEN
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET") or (
    hashlib.sha256(f"tg-webhook:{BOT_TOKEN}".encode()).hexdigest()[:32]
    if BOT_TOKEN
    else ""
)

NO_AVAILABILITY_STATUSES = {
    "REGRET",
    "NOT AVAILABLE",
    "TRAIN DEPARTED",
    "NOT FOUND",
    "TIMEOUT",
    "ERROR",
}


# ── Shared status & due-check helpers ─────────────────────────────────────────
def is_bookable_match(status: str, alert_on: str) -> bool:
    """Return True if status is bookable and satisfies the user's alert_on rule."""
    clean = str(status).strip().upper()
    # Trailing '#' indicates future availability shown before booking opens
    if clean.endswith("#") or clean in NO_AVAILABILITY_STATUSES:
        return False

    rule = (alert_on or "AVAILABLE").upper()
    if rule == "AVAILABLE":
        return clean.startswith(("AVAILABLE", "AVBL", "CURR_AVBL"))
    if rule == "RAC":
        return clean.startswith(("AVAILABLE", "AVBL", "CURR_AVBL", "RAC"))
    if rule == "WL":
        return True
    return False


def is_alert_due(row, current_time) -> bool:
    """Return True if enough time has elapsed since row.last_checked_time."""
    last_dt = parse_iso_ist(getattr(row, "last_checked_time", None))
    if last_dt is None:
        return True

    interval_mins = max(
        MIN_INTERVAL_MINUTES,
        int(getattr(row, "check_interval_minutes", None) or DEFAULT_CHECK_INTERVAL_MINUTES),
    )
    elapsed_seconds = (current_time - last_dt).total_seconds()
    return elapsed_seconds >= (interval_mins * 60 - INTERVAL_GRACE_SECONDS)


# ── Scheduler event listeners ─────────────────────────────────────────────────
def on_scheduler_error(event) -> None:
    job_id = str(event.job_id)
    exc_text = str(event.exception)
    logger.error("Scheduler job '%s' crashed: %s", job_id, exc_text)
    if ADMIN_CHAT_ID:
        send_alert(
            ADMIN_CHAT_ID,
            "⚠️ <b>Scheduler Job Crashed!</b>\n\n"
            f"Job: <code>{html.escape(job_id)}</code>\n"
            f"Error: <code>{html.escape(exc_text[:300])}</code>\n\n"
            "The job will resume at its next scheduled interval.",
        )


def on_scheduler_missed(event) -> None:
    job_id = str(event.job_id)
    scheduled_time = str(event.scheduled_run_time)
    logger.warning("Scheduler job '%s' missed its run at %s", job_id, scheduled_time)
    if ADMIN_CHAT_ID:
        send_alert(
            ADMIN_CHAT_ID,
            "⏰ <b>Scheduler Job Missed!</b>\n\n"
            f"Job: <code>{html.escape(job_id)}</code>\n"
            f"Was due at: <code>{html.escape(scheduled_time)}</code>\n\n"
            "This usually means the server was overloaded or restarting.",
        )


# ── DB helpers ────────────────────────────────────────────────────────────────
def _update_last_check(alert_id: int, status: str) -> None:
    """Persist last_checked_status and ISO IST timestamp."""
    try:
        time_str = now_ist().isoformat(timespec="seconds")
        with engine.begin() as conn:
            conn.execute(
                update(alerts)
                .where(alerts.c.id == alert_id)
                .values(last_checked_status=status, last_checked_time=time_str)
            )
    except Exception as exc:
        logger.error("Failed to update last check info for alert %s: %s", alert_id, exc)


def _clear_expired_snooze(alert_id: int) -> None:
    """Clear snoozed_until once the snooze window has passed."""
    try:
        with engine.begin() as conn:
            conn.execute(
                update(alerts)
                .where(alerts.c.id == alert_id)
                .values(snoozed_until=None)
            )
    except Exception as exc:
        logger.error("Failed to clear expired snooze for alert %s: %s", alert_id, exc)


def reset_stale_buzzers() -> None:
    """Reset any is_buzzing flags left behind by a restart or redeploy."""
    try:
        with engine.begin() as conn:
            result = conn.execute(
                update(alerts)
                .where(alerts.c.is_buzzing.is_(True))
                .values(is_buzzing=False)
            )
            if result.rowcount:
                logger.info("Reset %d stale buzzing alert(s) on startup", result.rowcount)
    except Exception as exc:
        logger.error("Failed to reset stale buzzers: %s", exc)


# ── Alert expiry ──────────────────────────────────────────────────────────────
def purge_expired_alerts() -> None:
    """Delete alerts whose journey date has already passed in IST."""
    today = today_ist()
    expired_ids = []

    try:
        with engine.connect() as conn:
            rows = conn.execute(select(alerts.c.id, alerts.c.journey_date)).fetchall()
    except Exception as exc:
        logger.error("DB unavailable during purge, skipping: %s", exc)
        return

    for row in rows:
        try:
            if parse_journey_date(row.journey_date) < today:
                expired_ids.append(row.id)
        except ValueError:
            logger.warning("Could not parse date for alert %s: %r", row.id, row.journey_date)

    if not expired_ids:
        logger.info("No expired alerts to purge")
        return

    try:
        with engine.begin() as conn:
            conn.execute(delete(alerts).where(alerts.c.id.in_(expired_ids)))
        for aid in expired_ids:
            try:
                scheduler.remove_job(f"buzz_{aid}")
            except Exception:
                pass
        logger.info("Purged %d expired alert(s): %s", len(expired_ids), expired_ids)
    except Exception as exc:
        logger.error("Failed to purge expired alerts: %s", exc)


# ── Buzz job ──────────────────────────────────────────────────────────────────
def buzz_alert(alert_id: int) -> None:
    """
    Periodically re-check an actively buzzing alert.
    Stops buzzing if the alert was deleted, paused, snoozed, stopped, or no longer matches.
    """
    try:
        with engine.connect() as conn:
            row = conn.execute(select(alerts).where(alerts.c.id == alert_id)).first()
    except Exception as exc:
        logger.error("Error checking DB state for alert %s: %s", alert_id, exc)
        return

    snooze_dt = parse_snooze_until(getattr(row, "snoozed_until", None)) if row else None
    is_snoozed = bool(snooze_dt and snooze_dt > now_ist())

    if not row or not row.is_buzzing or getattr(row, "is_paused", False) or is_snoozed:
        try:
            scheduler.remove_job(f"buzz_{alert_id}")
        except Exception:
            pass
        return

    status, err = get_status(
        row.train_number,
        row.from_station,
        row.to_station,
        row.journey_date,
        row.class_code,
    )

    if status is None:
        logger.warning(
            "Buzz re-check skipped for alert %s (%s)", alert_id, err or "NETWORK_ERROR"
        )
        return

    _update_last_check(alert_id, status)

    if not is_bookable_match(status, row.alert_on):
        logger.info(
            "Alert %s no longer matches rule=%s (status=%s); stopping buzzer",
            alert_id,
            row.alert_on,
            status,
        )
        try:
            with engine.begin() as conn:
                conn.execute(
                    update(alerts)
                    .where(alerts.c.id == alert_id)
                    .values(is_buzzing=False)
                )
        except Exception as exc:
            logger.error("Failed to reset is_buzzing for alert %s: %s", alert_id, exc)

        try:
            scheduler.remove_job(f"buzz_{alert_id}")
        except Exception:
            pass

        send_alert(
            row.telegram_chat_id,
            "😔 <b>Seats no longer match your alert</b>\n\n"
            f"Train: {html.escape(row.train_number)} | "
            f"{html.escape(row.from_station)} → {html.escape(row.to_station)}\n"
            f"Class: {html.escape(row.class_code)} | Status: <code>{html.escape(status)}</code>\n\n"
            "I'll keep watching and alert you again if they open up.",
        )
        return

    logger.info("Buzzing alert %s (status=%s)", alert_id, status)
    send_buzz_message(
        row.telegram_chat_id,
        alert_id,
        "🔔 <b>SEATS AVAILABLE — BOOK NOW!</b>\n\n"
        f"Train: <b>{html.escape(row.train_number)}</b>\n"
        f"Route: {html.escape(row.from_station)} → {html.escape(row.to_station)}\n"
        f"Date: {html.escape(row.journey_date)} | Class: <b>{html.escape(row.class_code)}</b>\n"
        f"Status: <code>{html.escape(status)}</code>\n\n"
        f"<i>Tap</i> 💤 <b>Snooze {SNOOZE_MINUTES}m</b> <i>or</i> 🛑 <b>Stop Alert</b> <i>once you've booked.</i>",
    )


# ── Alert checker (1-minute tick respecting per-alert intervals) ──────────────
def check_alerts(chat_id: Optional[str] = None, force: bool = False) -> None:
    """
    Evaluate alerts that are active (unpaused, unsnoozed) and due based on each
    alert's check_interval_minutes. Pass force=True to bypass per-alert intervals.
    """
    scope = f"chat_id={chat_id}" if chat_id else "all"
    current_time = now_ist()

    try:
        stmt = select(alerts)
        if chat_id is not None:
            stmt = stmt.where(alerts.c.telegram_chat_id == str(chat_id))
        with engine.connect() as conn:
            rows = conn.execute(stmt).fetchall()
    except Exception as exc:
        logger.error("DB unavailable during alert check, skipping: %s", exc)
        return

    checked_count = 0

    for row in rows:
        if getattr(row, "is_paused", False):
            continue

        snooze_dt = parse_snooze_until(getattr(row, "snoozed_until", None))
        if snooze_dt:
            if snooze_dt > current_time:
                continue
            _clear_expired_snooze(row.id)

        if row.is_buzzing:
            continue

        if not force and not is_alert_due(row, current_time):
            continue

        checked_count += 1
        try:
            status, err = get_status(
                row.train_number,
                row.from_station,
                row.to_station,
                row.journey_date,
                row.class_code,
            )

            if status is None:
                error_code = err or "NETWORK_ERROR"
                logger.warning("Check skipped for alert %s (%s)", row.id, error_code)
                _update_last_check(row.id, error_code)
                continue

            _update_last_check(row.id, status)
            logger.info(
                "Alert %s | Train=%s Class=%s Interval=%sm Status=%s",
                row.id,
                row.train_number,
                row.class_code,
                getattr(row, "check_interval_minutes", DEFAULT_CHECK_INTERVAL_MINUTES),
                status,
            )

            if not is_bookable_match(status, row.alert_on):
                continue

            # Atomic claim: only start buzzing if not buzzing and not paused
            with engine.begin() as conn:
                result = conn.execute(
                    update(alerts)
                    .where(
                        and_(
                            alerts.c.id == row.id,
                            alerts.c.is_buzzing.is_(False),
                            alerts.c.is_paused.is_(False),
                        )
                    )
                    .values(is_buzzing=True, snoozed_until=None)
                )
                if result.rowcount == 0:
                    logger.info("Alert %s already claimed or paused; skipping", row.id)
                    continue

            send_buzz_message(
                row.telegram_chat_id,
                row.id,
                "🔔 <b>SEATS AVAILABLE — BOOK NOW!</b>\n\n"
                f"Train: <b>{html.escape(row.train_number)}</b>\n"
                f"Route: {html.escape(row.from_station)} → {html.escape(row.to_station)}\n"
                f"Date: {html.escape(row.journey_date)} | Class: <b>{html.escape(row.class_code)}</b>\n"
                f"Status: <code>{html.escape(status)}</code>\n\n"
                f"<i>You'll be notified every {BUZZ_INTERVAL_SECONDS}s until you book, "
                f"tap</i> 💤 <b>Snooze {SNOOZE_MINUTES}m</b><i>, or tap</i> 🛑 <b>Stop Alert</b>.",
            )

            scheduler.add_job(
                buzz_alert,
                "interval",
                seconds=BUZZ_INTERVAL_SECONDS,
                id=f"buzz_{row.id}",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                kwargs={"alert_id": row.id},
            )
            logger.info("Buzzer started for alert %s", row.id)

        except Exception as exc:
            logger.exception("Error checking alert %s: %s", row.id, exc)

    if checked_count or force:
        logger.info(
            "Check cycle (%s, force=%s) checked %d/%d alert(s) at %s",
            scope,
            force,
            checked_count,
            len(rows),
            current_time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        )


# ── Auth helper ───────────────────────────────────────────────────────────────
def _verify_admin_secret(x_secret: str) -> None:
    """Fail-closed secret verification for administrative HTTP endpoints."""
    if not TEST_CHECK_SECRET or not secrets.compare_digest(x_secret, TEST_CHECK_SECRET):
        raise HTTPException(status_code=403, detail="Forbidden")


# ── FastAPI lifespan ──────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    for attempt in range(15):
        try:
            await asyncio.to_thread(init_db)
            await asyncio.to_thread(reset_stale_buzzers)
            logger.info("Database connected and ready")
            break
        except Exception as exc:
            logger.warning("Database not ready (%d/15): %s", attempt + 1, exc)
            await asyncio.sleep(5)
    else:
        logger.error("Database never became ready — proceeding anyway")

    bot_app = build_application(check_alerts_fn=check_alerts)
    app.state.bot_app = bot_app
    app.state.bot_initialized = False
    app.state.bot_started = False
    app.state.bot_ready = False
    app.state.bot_retry_task = None

    async def connect_telegram() -> None:
        retry_delay = 30
        while True:
            try:
                if not app.state.bot_initialized:
                    await bot_app.initialize()
                    app.state.bot_initialized = True
                    logger.info("Telegram bot initialized")

                if not app.state.bot_started:
                    await bot_app.start()
                    app.state.bot_started = True
                    logger.info("Telegram application started")

                await bot_app.bot.set_webhook(
                    url=f"{WEBHOOK_URL.rstrip('/')}/webhook",
                    secret_token=WEBHOOK_SECRET,
                    drop_pending_updates=False,
                )
                app.state.bot_ready = True
                logger.info("Telegram webhook is ready")
                return

            except asyncio.CancelledError:
                raise
            except Exception:
                app.state.bot_ready = False
                logger.exception(
                    "Telegram setup failed; retrying in %s seconds", retry_delay
                )
                await asyncio.sleep(retry_delay)

    if BOT_TOKEN and WEBHOOK_URL:
        app.state.bot_retry_task = asyncio.create_task(connect_telegram())
    else:
        logger.warning("BOT_TOKEN or WEBHOOK_URL missing — Telegram bot disabled")

    # 1-minute scheduler tick evaluates only alerts whose individual interval is due
    scheduler.add_job(
        check_alerts,
        "interval",
        minutes=1,
        id="train_alert_checker",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        purge_expired_alerts,
        "cron",
        hour=0,
        minute=5,
        timezone=IST,
        id="purge_expired_alerts",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_listener(on_scheduler_error, EVENT_JOB_ERROR)
    scheduler.add_listener(on_scheduler_missed, EVENT_JOB_MISSED)
    scheduler.start()
    logger.info("Scheduler started (1-minute per-alert dispatch tick)")

    yield

    retry_task = app.state.bot_retry_task
    if retry_task:
        retry_task.cancel()
        try:
            await retry_task
        except asyncio.CancelledError:
            pass

    if app.state.bot_started:
        try:
            await bot_app.stop()
        except Exception:
            logger.exception("Error stopping Telegram application")

    if app.state.bot_initialized:
        try:
            await bot_app.shutdown()
        except Exception:
            logger.exception("Error shutting down Telegram application")

    scheduler.shutdown(wait=False)
    logger.info("Shutdown complete")


app = FastAPI(lifespan=lifespan)
templates = Jinja2Templates(directory="templates")


# ── Webhook endpoint ──────────────────────────────────────────────────────────
@app.post("/webhook")
async def webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str = Header(default=""),
):
    if not getattr(request.app.state, "bot_ready", False):
        raise HTTPException(status_code=503, detail="Telegram bot is temporarily unavailable")

    if not WEBHOOK_SECRET or not secrets.compare_digest(
        x_telegram_bot_api_secret_token, WEBHOOK_SECRET
    ):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    data = await request.json()
    tg_update = Update.de_json(data, request.app.state.bot_app.bot)
    await request.app.state.bot_app.process_update(tg_update)
    return JSONResponse(content={"ok": True})


# ── Web routes ────────────────────────────────────────────────────────────────
@app.head("/")
def health_head():
    return Response(status_code=200)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


@app.post("/add-alert")
async def add_alert_web(
    train_number: str = Form(...),
    from_station: str = Form(...),
    to_station: str = Form(...),
    journey_date: str = Form(...),
    class_code: str = Form(...),
    telegram_chat_id: str = Form(...),
    alert_on: str = Form("AVAILABLE"),
    check_interval_minutes: int = Form(DEFAULT_CHECK_INTERVAL_MINUTES),
    x_secret: str = Header(default=""),
):
    """
    Create one or more alerts via HTTP.
    class_code accepts a single class (e.g. '3A'), comma-separated ('SL,3A,3E'), or 'ALL'.
    check_interval_minutes accepts 1 to 1440 (default from CHECK_INTERVAL_MINUTES env var).
    """
    _verify_admin_secret(x_secret)

    clean_train = train_number.strip()
    clean_from = from_station.strip().upper()
    clean_to = to_station.strip().upper()
    clean_chat = telegram_chat_id.strip()
    clean_rule = alert_on.strip().upper()

    if not (clean_train.isdigit() and 4 <= len(clean_train) <= 5):
        raise HTTPException(status_code=422, detail="Invalid train_number")
    if not STATION_RE.match(clean_from) or not STATION_RE.match(clean_to):
        raise HTTPException(status_code=422, detail="Invalid station code")
    if clean_from == clean_to:
        raise HTTPException(status_code=422, detail="from_station and to_station must differ")
    if not clean_chat.lstrip("-").isdigit():
        raise HTTPException(status_code=422, detail="Invalid telegram_chat_id")
    if clean_rule not in {"AVAILABLE", "RAC", "WL"}:
        raise HTTPException(status_code=422, detail="Invalid alert_on value")
    if not (MIN_INTERVAL_MINUTES <= check_interval_minutes <= MAX_INTERVAL_MINUTES):
        raise HTTPException(
            status_code=422,
            detail=f"check_interval_minutes must be between {MIN_INTERVAL_MINUTES} and {MAX_INTERVAL_MINUTES}",
        )

    try:
        selected_classes = parse_class_list(class_code)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        parsed_date = parse_journey_date(journey_date)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid journey_date format")

    if parsed_date < today_ist():
        raise HTTPException(status_code=422, detail="journey_date cannot be in the past")

    canonical_date = parsed_date.strftime("%d-%m-%Y")

    def _insert():
        saved = []
        skipped = []
        with engine.begin() as conn:
            existing = {
                row[0]
                for row in conn.execute(
                    select(alerts.c.class_code).where(
                        and_(
                            alerts.c.telegram_chat_id == clean_chat,
                            alerts.c.train_number == clean_train,
                            alerts.c.from_station == clean_from,
                            alerts.c.to_station == clean_to,
                            alerts.c.journey_date == canonical_date,
                        )
                    )
                ).fetchall()
            }
            for cls_code in selected_classes:
                if cls_code in existing:
                    skipped.append(cls_code)
                    continue
                conn.execute(
                    insert(alerts).values(
                        train_number=clean_train,
                        from_station=clean_from,
                        to_station=clean_to,
                        journey_date=canonical_date,
                        class_code=cls_code,
                        telegram_chat_id=clean_chat,
                        is_buzzing=False,
                        is_paused=False,
                        snoozed_until=None,
                        alert_on=clean_rule,
                        check_interval_minutes=check_interval_minutes,
                        last_checked_status=None,
                        last_checked_time=None,
                    )
                )
                saved.append(cls_code)
        return saved, skipped

    saved, skipped = await asyncio.to_thread(_insert)
    return {
        "success": True,
        "saved_classes": saved,
        "skipped_duplicates": skipped,
        "check_interval_minutes": check_interval_minutes,
    }


@app.post("/test-check")
async def test_check(x_secret: str = Header(default="")):
    _verify_admin_secret(x_secret)
    await asyncio.to_thread(check_alerts, None, True)
    return {"success": True, "message": "Manual check complete"}
