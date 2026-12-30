"""Orari: tutto in millisecondi UTC, come le candele. Il giro è a un'ora locale, quindi segue l'ora legale."""

import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
RUN_HOUR = 8
EVENING_HOUR = 22        # giro serale: le operazioni che scadono con la candela di oggi
TIMEZONE = 'Europe/Rome'


def now_ms():
    return int(time.time() * 1000)


def day_start(ms):
    """Mezzanotte UTC del giorno che contiene `ms`."""
    return ms // DAY_MS * DAY_MS


def run_time_ms(utc_day_ms, hour=RUN_HOUR, tz=TIMEZONE):
    """Istante (ms) del giro delle `hour` locali nel giorno che inizia, in UTC, a `utc_day_ms`."""
    day = datetime.fromtimestamp(utc_day_ms / 1000, tz=timezone.utc)
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=ZoneInfo(tz)).timestamp() * 1000)


def local(ms, tz=TIMEZONE):
    return datetime.fromtimestamp(ms / 1000, tz=ZoneInfo(tz))
