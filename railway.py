import logging
import os
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))

logger = logging.getLogger("train-alert.railway")

DEFAULT_USER_ID = os.environ.get("RAILYATRI_USER_ID")
DEFAULT_AUTH_TOKEN = os.environ.get("RAILYATRI_AUTH_TOKEN")

_thread_local = threading.local()


def get_http_session() -> requests.Session:
    """Return a thread-local requests.Session configured with retry backoff."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        retry_strategy = Retry(
            total=3,
            backoff_factor=1.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "POST"],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local.session = session
    return session


def now_ist() -> datetime:
    """Current timezone-aware datetime in IST."""
    return datetime.now(IST)


def today_ist() -> date:
    """Current calendar date in IST."""
    return now_ist().date()


def parse_journey_date(journey_date: str) -> date:
    """
    Parse journey date from DD-MM-YYYY, D-M-YYYY, or YYYY-MM-DD into a date object.
    Raises ValueError on invalid format or nonexistent calendar date.
    """
    raw = str(journey_date).strip()
    for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unsupported date format: {journey_date!r}")


def format_display_date(journey_date: str) -> str:
    """Normalize a date string to canonical DD-MM-YYYY storage format."""
    return parse_journey_date(journey_date).strftime("%d-%m-%Y")


def normalize_api_date(journey_date: str) -> str:
    """Normalize a date string to YYYY-MM-DD for RailYatri's seat enquiry endpoint."""
    return parse_journey_date(journey_date).strftime("%Y-%m-%d")


def get_status(
    train_no: str,
    source: str,
    destination: str,
    journey_date: str,
    travel_class: str,
    quota: str = "GN",
    user_id: Optional[str] = None,
    auth_token: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Fetch seat availability from RailYatri.

    Returns:
        (status, error_code):
            - On success: (normalized_status_str, None)
            - On temporary/upstream failure: (None, error_code_str)
    """
    user_id = user_id or DEFAULT_USER_ID
    auth_token = auth_token or DEFAULT_AUTH_TOKEN

    try:
        parsed_date = parse_journey_date(journey_date)
    except ValueError:
        logger.warning("Invalid journey_date for train %s: %r", train_no, journey_date)
        return None, "INVALID_DATE"

    clean_date = parsed_date.strftime("%Y-%m-%d")
    clean_train = str(train_no).strip()
    clean_src = source.strip().upper()
    clean_dst = destination.strip().upper()
    clean_class = travel_class.strip().upper()
    clean_quota = quota.strip().upper()

    url = (
        f"https://sa.railyatri.in/api/seat/enquiry/"
        f"{clean_train}/{clean_date}/{clean_src}/{clean_dst}/{clean_class}/{clean_quota}.json"
    )

    params = {
        "device_type_id": "4",
        "src": "ttb_landing",
        "utm_source": "mwebhome_search_trains",
        "is_update": "true",
        "update_duration": "0",
        "d_day": "0",
        "user_id": user_id,
        "authentication_token": auth_token,
    }

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 10; Mobile) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": (
            f"https://www.railyatri.in/m/trains-between-stations-v2/"
            f"{clean_src.lower()}-to-{clean_dst.lower()}"
        ),
        "Origin": "https://www.railyatri.in",
    }

    session = get_http_session()

    try:
        response = session.get(url, params=params, headers=headers, timeout=20)
        response.raise_for_status()
    except requests.exceptions.Timeout:
        logger.error("RailYatri request timed out | train=%s", clean_train)
        return None, "TIMEOUT"
    except requests.exceptions.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else "unknown"
        # Do not log exc directly because it can contain query-string auth tokens
        logger.error(
            "RailYatri HTTP error | train=%s | status_code=%s",
            clean_train,
            status_code,
        )
        return None, "API_ERROR"
    except requests.exceptions.RequestException as exc:
        logger.error(
            "RailYatri network error | train=%s | type=%s",
            clean_train,
            type(exc).__name__,
        )
        return None, "NETWORK_ERROR"

    try:
        data = response.json()
    except ValueError:
        logger.error(
            "RailYatri returned non-JSON response | train=%s | snippet=%s",
            clean_train,
            response.text[:300],
        )
        return None, "API_ERROR"

    if not data.get("success", False):
        msg = data.get("message") or data.get("error")
        logger.warning("RailYatri success=False | train=%s | message=%s", clean_train, msg)
        return None, "API_ERROR"

    error_msg = data.get("error")
    if error_msg:
        error_upper = str(error_msg).upper()
        if "VALID TRAIN NUMBER" in error_upper:
            return "NOT FOUND", None
        if "DEPARTED" in error_upper:
            return "TRAIN DEPARTED", None
        logger.warning("RailYatri upstream error | train=%s | error=%s", clean_train, error_msg)
        if "UNABLE TO PROCESS" in error_upper or "TRY AGAIN" in error_upper:
            return None, "IRCTC_MAINTENANCE"

    seats = data.get("seat_availibility") or data.get("seat_availability") or []
    if not seats:
        logger.warning("No seat availability records returned | train=%s", clean_train)
        return None, "NO_DATA"

    target_record = seats[0]
    day_variants = {
        f"{parsed_date.day}-{parsed_date.month}-{parsed_date.year}",
        parsed_date.strftime("%d-%m-%Y"),
    }
    for rec in seats:
        rec_date = rec.get("availablity_date") or rec.get("Date (DD-MM-YYYY)")
        if rec_date in day_variants:
            target_record = rec
            break

    status = (
        target_record.get("availablity_status")
        or target_record.get(f"Class - {clean_class}")
        or target_record.get(clean_class)
        or target_record.get("status")
        or target_record.get("current_status")
    )

    if not status:
        return None, "NO_DATA"

    return str(status).strip().upper(), None
