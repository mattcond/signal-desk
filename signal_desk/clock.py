"""Orari: tutto in millisecondi UTC, come le candele. Il giro è a un'ora locale, quindi segue l'ora legale."""

import os
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
RUN_HOUR = 8
CLOSE_BEFORE = 2         # ore prima della mezzanotte di Roma in cui si chiude un'operazione che scade: 2 = alle 22
NEXT_MORNING = -8        # invece della sera, alle 8 del giorno dopo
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


def check_close_before(hours):
    if hours != NEXT_MORNING and not 0 <= hours <= 14:
        raise ValueError(f"ore prima della mezzanotte: da 0 a 14, o {NEXT_MORNING} per le 8 del giorno dopo; non {hours}")
    return hours


def close_before():
    """CLOSE_BEFORE dall'ambiente: vale per il servizio e per le simulazioni del portafoglio."""
    text = (os.environ.get('CLOSE_BEFORE') or str(CLOSE_BEFORE)).strip()
    try:
        return check_close_before(int(text))
    except ValueError as e:
        raise ValueError(f"CLOSE_BEFORE: {e}") from None


def close_time_ms(last_day_ms, before, tz=TIMEZONE):
    """Quando si chiude un'operazione la cui ultima candela 1d è quella aperta a `last_day_ms`."""
    days, hour = divmod(24 - before, 24)
    return run_time_ms(last_day_ms + days * DAY_MS, hour, tz)


def close_text(before):
    return "alle 8 del giorno dopo l'ultima candela" if before == NEXT_MORNING else \
        f"alle {(24 - before) % 24} dell'ultimo giorno" if before else "a mezzanotte dell'ultimo giorno"


def local(ms, tz=TIMEZONE):
    return datetime.fromtimestamp(ms / 1000, tz=ZoneInfo(tz))
