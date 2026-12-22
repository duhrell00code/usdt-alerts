"""SG business-day helpers shared by the tracker and the redemption due dates."""
import datetime
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

HOLIDAYS_FILE = Path(__file__).resolve().parent / "sg_holidays.json"


def _holidays() -> dict:
    try:
        return json.loads(HOLIDAYS_FILE.read_text())["sg_public_holidays"]
    except Exception as e:
        logger.error(f"Couldn't read {HOLIDAYS_FILE.name}: {e}")
        return {}


def sg_holiday(day: datetime.date) -> str | None:
    hols = _holidays()
    if hols and not any(k.startswith(f"{day.year}-") for k in hols):
        logger.warning(f"{HOLIDAYS_FILE.name} has no {day.year} dates; add them (holidays treated as working days)")
    return hols.get(day.isoformat())


def is_business_day(day: datetime.date) -> bool:
    return day.weekday() < 5 and not sg_holiday(day)


def next_business_day(day: datetime.date) -> datetime.date:
    day += datetime.timedelta(days=1)
    while not is_business_day(day):
        day += datetime.timedelta(days=1)
    return day


def add_business_days(day: datetime.date, n: int) -> datetime.date:
    for _ in range(n):
        day = next_business_day(day)
    return day
