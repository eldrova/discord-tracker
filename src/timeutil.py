"""Time helpers.

Two zones:
- storage: always TSI (Turkey Time, UTC+3, fixed; Turkey has had no DST since 2016). DB text columns and the
  hour buckets (fmt_ts, split_into_hours) use it, so old and new rows never mix when the setting changes.
- display: the "timezone" setting (settings.json; '' = the computer's zone, else an IANA name). Everything shown
  (Telegram, log file, panel) uses it via now(), from_unix(), local(), fmt_human(), start_of_day(), tz_label().
  Europe/Istanbul is the fixed TSI object itself, so the default on a Turkish PC is exactly the old behaviour.
"""
import logging
import re
from datetime import datetime, timedelta, timezone

from i18n import LL, L, T, tg_lang

TSI = timezone(timedelta(hours=3), 'TSI')
DEFAULT_ZONE = 'Europe/Istanbul'
_display = TSI
_display_name = DEFAULT_ZONE

# Offered in Settings (besides "the computer's zone"); sorted by UTC offset when shown.
ZONES = (
    'Pacific/Honolulu', 'America/Anchorage', 'America/Los_Angeles', 'America/Denver', 'America/Chicago',
    'America/New_York', 'America/Halifax', 'America/Sao_Paulo', 'America/Argentina/Buenos_Aires', 'Atlantic/Azores',
    'UTC', 'Europe/London', 'Europe/Lisbon', 'Europe/Dublin', 'Europe/Paris', 'Europe/Berlin', 'Europe/Amsterdam',
    'Europe/Madrid', 'Europe/Rome', 'Europe/Warsaw', 'Europe/Stockholm', 'Africa/Cairo', 'Europe/Athens',
    'Europe/Bucharest', 'Europe/Kyiv', 'Europe/Istanbul', 'Europe/Moscow', 'Asia/Riyadh', 'Asia/Dubai', 'Asia/Baku',
    'Asia/Tbilisi', 'Asia/Karachi', 'Asia/Tashkent', 'Asia/Kolkata', 'Asia/Almaty', 'Asia/Bangkok', 'Asia/Shanghai',
    'Asia/Singapore', 'Asia/Tokyo', 'Asia/Seoul', 'Australia/Sydney', 'Pacific/Auckland',
)


def _zone(name):
    """tzinfo for an IANA name; the fixed TSI object for Istanbul; None if unknown / no tz database."""
    if name == DEFAULT_ZONE:
        return TSI
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return None


def system_zone_name():
    """IANA name of the computer's time zone (Windows: mapped from the registry by tzlocal), or None."""
    try:
        import tzlocal
        name = tzlocal.get_localzone_name()
    except Exception:
        return None
    return name if name and _zone(name) is not None else None


def resolve_zone(choice):
    """IANA name in use for a setting value: the chosen zone, '' -> the computer's zone, fallback Istanbul."""
    if choice and _zone(choice) is not None:
        return choice
    return system_zone_name() or DEFAULT_ZONE


def set_timezone(choice):
    """Apply the "timezone" setting to everything shown from now on. Returns the IANA name in use."""
    global _display, _display_name
    name = resolve_zone(choice)
    if choice and name != choice:
        logging.getLogger('time').warning(LL('Unknown time zone %r, using %s', 'Bilinmeyen saat dilimi %r, %s kullanılıyor'),
                                          choice, name)
    _display, _display_name = _zone(name), name
    return name


def zone_name():
    return _display_name


def zone_city(name=None):
    """'Europe/Istanbul' -> 'Istanbul', 'America/Argentina/Buenos_Aires' -> 'Buenos Aires', 'UTC' -> 'UTC'."""
    return (name or _display_name).rsplit('/', 1)[-1].replace('_', ' ')


def zone_offset_minutes(name):
    """Current UTC offset of a zone in minutes (for sorting the Settings list)."""
    off = datetime.now(_zone(name)).utcoffset() or timedelta(0)
    return int(off.total_seconds() // 60)


def utc_offset_text(name=None, at=None):
    """'UTC+3', 'UTC+5:30', 'UTC-4', 'UTC' for a zone (default: the display zone) at a moment (default: now)."""
    tz = _zone(name) if name else _display
    off = (at or datetime.now(timezone.utc)).astimezone(tz).utcoffset() or timedelta(0)
    minutes = int(off.total_seconds() // 60)
    if minutes == 0:
        return 'UTC'
    sign, minutes = ('+' if minutes > 0 else '-'), abs(minutes)
    return f"UTC{sign}{minutes // 60}" + (f":{minutes % 60:02d}" if minutes % 60 else '')


def now():
    """Current time as an aware datetime in the display zone."""
    return datetime.now(_display)


def from_unix(ts):
    return datetime.fromtimestamp(ts, _display)


def local(dt):
    """An aware datetime in the display zone (for values made before the setting changed)."""
    return dt.astimezone(_display)


def tsi_hour(dt):
    """Start of the TSI clock hour containing dt (the storage buckets' grid)."""
    return dt.astimezone(TSI).replace(minute=0, second=0, microsecond=0)


def store_to_display(text):
    """A stored TSI 'YYYY-MM-DD HH:MM:SS' text as an aware display-zone datetime."""
    return datetime.strptime(text[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=TSI).astimezone(_display)


def fmt_ts(dt):
    """'YYYY-MM-DD HH:MM:SS' in TSI, used for DB text columns."""
    return dt.astimezone(TSI).strftime('%Y-%m-%d %H:%M:%S')


def fmt_human(dt, with_seconds=False):
    """'03.12.2026 21:05' (Turkish) / '2026-12-03 21:05' (English) in the display zone, used in Telegram replies.
    Always ends with HH:MM[:SS] (callers slice the time off the end)."""
    day = T('%Y-%m-%d', '%d.%m.%Y')
    return dt.astimezone(_display).strftime(day + (' %H:%M:%S' if with_seconds else ' %H:%M'))


def tz_label(app=False):
    """Short name of the display zone shown next to times: TRT / TSİ for Turkey, else the zone's abbreviation
    (CET, EST, ...) or 'UTC+4' where it has none. app=True: in the app language (log file), else Telegram's."""
    if _display is TSI:
        return (L if app else T)('TRT', 'TSİ')
    abbr = datetime.now(_display).tzname() or ''
    return abbr if abbr[:1].isalpha() and abbr != 'UTC' else utc_offset_text()


def start_of_day(dt):
    dt = dt.astimezone(_display)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def display_minute():
    """Minute offset of the display zone's clock hours against whole UTC hours (30 for India, else 0)."""
    off = datetime.now(_display).utcoffset() or timedelta(0)
    return int(off.total_seconds() // 60) % 60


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
    """Split [start, end) into TSI clock-hour buckets: [(hour_start_dt, seconds), ...]. Always TSI (storage zone),
    whatever the display setting is: the DB's hour_start / day / hour / weekday columns come from these."""
    buckets = []
    if end_unix <= start_unix:
        return buckets
    cur = datetime.fromtimestamp(start_unix, TSI)
    end = datetime.fromtimestamp(end_unix, TSI)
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
