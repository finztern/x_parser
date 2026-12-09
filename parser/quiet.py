"""
quiet.py — «тихие часы»: ночью (по местному времени ноды аккаунта) аккаунт не опрашивает X.

Живой человек не сидит в поиске 24/7, а круглосуточный опрос с равным шагом — самый заметный признак бота.
Границы окна у каждого аккаунта и каждой ночи слегка разные (детерминированный джиттер ± QUIET_JITTER_MIN минут),
чтобы все аккаунты не засыпали и не просыпались одновременно.

  QUIET_HOURS=1-6          окно в часах местного времени (границы: 1:30-6:15; окно может переходить через полночь: 23-5)
  QUIET_JITTER_MIN=40      максимальный сдвиг начала/конца, мин (по умолчанию 40)
  QUIET_TZ=Europe/Moscow   пояс, если у аккаунта нет meta_N.json (иначе берётся пояс ноды из meta; запасной — UTC)
Пусто = тихие часы выключены.
"""
import random
import re
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except Exception:        # pragma: no cover
    ZoneInfo = None


def parse_window(spec: str):
    """'1-6' / '23:30-5:15' → (старт_мин, конец_мин) от полуночи; None, если пусто/непонятно."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*-\s*(\d{1,2})(?::(\d{2}))?\s*", spec or "")
    if not m:
        return None
    h1, m1, h2, m2 = int(m.group(1)), int(m.group(2) or 0), int(m.group(3)), int(m.group(4) or 0)
    if h1 > 24 or h2 > 24 or m1 > 59 or m2 > 59:
        return None
    start, end = h1 * 60 + m1, h2 * 60 + m2
    return None if start == end else (start, end)


def get_tz(name: str):
    if ZoneInfo and name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return timezone.utc


def _bounds(day, window, jitter_min: int, key: str, tz):
    """Начало и конец окна, которое открывается в местные сутки `day` (с джиттером этого аккаунта на эту дату)."""
    start_min, end_min = window
    rs = random.Random(f"{key}:{day.isoformat()}:s")
    re_ = random.Random(f"{key}:{day.isoformat()}:e")
    start = datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(
        minutes=start_min + rs.uniform(-jitter_min, jitter_min))
    end = datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(
        minutes=end_min + re_.uniform(-jitter_min, jitter_min))
    if end_min <= start_min:             # окно через полночь
        end += timedelta(days=1)
    return start, end


def quiet_end(now_utc: datetime, spec: str, tz_name: str = "", key: str = "", jitter_min: int = 40):
    """Если сейчас тихие часы — вернуть момент их окончания (aware datetime), иначе None."""
    window = parse_window(spec)
    if not window:
        return None
    tz = get_tz(tz_name)
    local = now_utc.astimezone(tz)
    for delta in (-1, 0):                 # окно, открывшееся вчера (ночь через полночь), и сегодняшнее
        day = (local + timedelta(days=delta)).date()
        start, end = _bounds(day, window, jitter_min, key, tz)
        if start <= local < end:
            return end
    return None
