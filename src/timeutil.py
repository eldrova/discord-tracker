"""Time helpers. Everything user-facing and stored is in TSI (Turkey Time, UTC+3).

Turkey has stayed on UTC+3 all year since 2016, so a fixed offset is exact and
avoids needing tzdata on Windows.
"""
import re
from datetime import datetime, timedelta, timezone

from i18n import L, T, tg_lang

TSI = timezone(timedelta(hours=3), 'TSI')


def now():
    """Current time as an aware TSI datetime."""
    return datetime.now(TSI)


def from_unix(ts):
    return datetime.fromtimestamp(ts, TSI)


def fmt_ts(dt):
    """'YYYY-MM-DD HH:MM:SS' in TSI, used for DB text columns."""
    return dt.astimezone(TSI).strftime('%Y-%m-%d %H:%M:%S')


def fmt_human(dt, with_seconds=False):
    """'03.12.2026 21:05' (Turkish) / '2026-12-03 21:05' (English) in TSI, used in Telegram replies.
    Always ends with HH:MM[:SS] (callers slice the time off the end)."""
    day = T('%Y-%m-%d', '%d.%m.%Y')
    return dt.astimezone(TSI).strftime(day + (' %H:%M:%S' if with_seconds else ' %H:%M'))


def tz_label():
    """Short name of the time zone shown next to times."""
    return T('TRT', 'TSİ')


def start_of_day(dt):
    dt = dt.astimezone(TSI)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def format_duration(seconds):
    """'2 saat 5 dakika' / '2 hours 5 minutes' (Turkish wording the notifications have always used)."""
    def n(count, one, many, tr):
        return f'{count} {tr}' if tg_lang() == 'tr' else f"{count} {one if count == 1 else many}"
    total_seconds = max(0.0, float(seconds))
    if total_seconds < 60:
        return n(int(total_seconds), 'second', 'seconds', 'saniye')
    total_minutes = total_seconds // 60
    hours = int(total_minutes // 60)
    minutes = int(total_minutes % 60)
    if hours > 0:
        return n(hours, 'hour', 'hours', 'saat') + ' ' + n(minutes, 'minute', 'minutes', 'dakika')
    return n(minutes, 'minute', 'minutes', 'dakika')


def format_short(seconds):
    """Compact form for the tray panel: '45 sn', '12 dk', '1 sa 5 dk' / '45 s', '12 min', '1 h 5 min'."""
    total = int(max(0.0, float(seconds)))
    if total < 60:
        return f"{total} {L('s', 'sn')}"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} {L('min', 'dk')}"
    return f"{minutes // 60} {L('h', 'sa')} {minutes % 60} {L('min', 'dk')}"


def split_into_hours(start_unix, end_unix):
    """Split [start, end) into TSI clock-hour buckets: [(hour_start_dt, seconds), ...]."""
    buckets = []
    if end_unix <= start_unix:
        return buckets
    cur = from_unix(start_unix)
    end = from_unix(end_unix)
    while cur < end:
        hour_start = cur.replace(minute=0, second=0, microsecond=0)
        next_hour = hour_start + timedelta(hours=1)
        seg_end = min(next_hour, end)
        buckets.append((hour_start, (seg_end - cur).total_seconds()))
        cur = seg_end
    return buckets


_DURATION_RE = re.compile(r'^\s*(\d+)\s*([a-zğüşıöç]*)\s*$')
_UNITS = {
    '': 60, 'm': 60, 'mins': 60, 'minutes': 60, 'minute': 60, 'hours': 3600, 'hour': 3600, 'days': 86400, 'day': 86400, 'dk': 60, 'dak': 60, 'dakika': 60, 'min': 60,
    's': 3600, 'sa': 3600, 'saat': 3600, 'h': 3600,
    'g': 86400, 'gün': 86400, 'gun': 86400, 'd': 86400,
}


def parse_duration(text):
    """'30dk' / '30' / '30m' -> 30 min, '2s' / '2sa' / '2saat' / '2h' -> 2 h, '1g' / '1d' -> 1 day. None if invalid.
    In English 's' would read as seconds, so there it (and 'sa') is rejected instead of meaning hours."""
    m = _DURATION_RE.match(text.lower())
    if not m or m.group(2) not in _UNITS:
        return None
    if tg_lang() != 'tr' and m.group(2) in ('s', 'sa'):
        return None
    seconds = int(m.group(1)) * _UNITS[m.group(2)]
    return timedelta(seconds=seconds) if seconds > 0 else None
