import logging
import os
from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    text,
)

logger = logging.getLogger("train-alert.models")

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///alerts.db")
DEFAULT_CHECK_INTERVAL_MINUTES = max(
    1, min(1440, int(os.environ.get("CHECK_INTERVAL_MINUTES", "5")))
)

# Railway provides postgres://, but SQLAlchemy 2.x requires postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    connect_args={"check_same_thread": False}
    if DATABASE_URL.startswith("sqlite")
    else {},
)

metadata = MetaData()

alerts = Table(
    "alerts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("train_number", String, nullable=False),
    Column("from_station", String, nullable=False),
    Column("to_station", String, nullable=False),
    Column("journey_date", String, nullable=False),
    Column("class_code", String, nullable=False),
    Column("telegram_chat_id", String, nullable=False, index=True),
    Column("is_buzzing", Boolean, default=False, nullable=False),
    Column("is_paused", Boolean, default=False, nullable=False),
    Column("snoozed_until", String, nullable=True),
    Column("alert_on", String, default="AVAILABLE", nullable=False),
    Column(
        "check_interval_minutes",
        Integer,
        default=DEFAULT_CHECK_INTERVAL_MINUTES,
        nullable=False,
    ),
    Column("last_checked_status", String, nullable=True),
    Column("last_checked_time", String, nullable=True),
)


def init_db() -> None:
    """Create tables if missing and apply idempotent column migrations."""
    metadata.create_all(engine)

    with engine.begin() as conn:
        if DATABASE_URL.startswith("sqlite"):
            rows = conn.execute(text("PRAGMA table_info(alerts)")).fetchall()
            columns = {row[1] for row in rows}
        else:
            rows = conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'alerts'"
                )
            ).fetchall()
            columns = {row[0] for row in rows}

        migrations = [
            ("is_buzzing", "ALTER TABLE alerts ADD COLUMN is_buzzing BOOLEAN DEFAULT FALSE"),
            ("is_paused", "ALTER TABLE alerts ADD COLUMN is_paused BOOLEAN DEFAULT FALSE"),
            ("snoozed_until", "ALTER TABLE alerts ADD COLUMN snoozed_until VARCHAR"),
            ("alert_on", "ALTER TABLE alerts ADD COLUMN alert_on VARCHAR DEFAULT 'AVAILABLE'"),
            (
                "check_interval_minutes",
                f"ALTER TABLE alerts ADD COLUMN check_interval_minutes INTEGER DEFAULT {DEFAULT_CHECK_INTERVAL_MINUTES}",
            ),
            ("last_checked_status", "ALTER TABLE alerts ADD COLUMN last_checked_status VARCHAR"),
            ("last_checked_time", "ALTER TABLE alerts ADD COLUMN last_checked_time VARCHAR"),
        ]

        for col_name, ddl in migrations:
            if col_name not in columns:
                conn.execute(text(ddl))
                logger.info("Database migration: added column '%s'", col_name)

        # Backfill NULLs on legacy rows so filters and interval math always work reliably
        conn.execute(text("UPDATE alerts SET is_buzzing = FALSE WHERE is_buzzing IS NULL"))
        conn.execute(text("UPDATE alerts SET is_paused = FALSE WHERE is_paused IS NULL"))
        conn.execute(
            text(
                "UPDATE alerts SET check_interval_minutes = :default_mins "
                "WHERE check_interval_minutes IS NULL OR check_interval_minutes < 1"
            ),
            {"default_mins": DEFAULT_CHECK_INTERVAL_MINUTES},
        )
