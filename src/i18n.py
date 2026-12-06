"""Two languages (English / Turkish), chosen separately for the app and for Telegram.

- App language (tray panel, settings window, dialogs, menu, log file): L(en, tr).
- Telegram language (notifications, alerts, command replies, command menu): T(en, tr).
- Log messages: LL(en, tr) gives a lazy text that is resolved when the record is formatted, so the log file is written
  in the app language while an ERROR forwarded to Telegram (alerts.AlertLogHandler) is rendered in the Telegram
  language (see forced()).

settings.json: 'language' ('' = follow the Windows display language, 'en', 'tr') and 'telegram_language'
('' = same as the app language, 'en', 'tr'). With nothing chosen: English, unless the Windows display language is
Turkish. Database values (statuses, event names) are never translated.
"""
import contextlib
import ctypes
import sys
import threading

LANGS = (('en', 'English'), ('tr', 'Türkçe'))
_lang = 'en'
_tg_choice = ''
_force = threading.local()      # per-thread override while rendering a log record for Telegram


def detect():
    """'tr' if the Windows display (UI) language is Turkish, else 'en'. The display language, not the regional
    format: a Turkish region on an English Windows stays English. macOS: the first preferred language."""
    if sys.platform == 'darwin':
        from macos import ui_language_is_turkish
        return 'tr' if ui_language_is_turkish() else 'en'
    try:
        langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
    except Exception:
        return 'en'
    return 'tr' if (langid & 0x3FF) == 0x1F else 'en'


def resolve(choice):
    return choice if choice in ('en', 'tr') else detect()


def resolve_tg(choice, app_choice=None):
    """Telegram language for a 'telegram_language' choice; '' follows the app language."""
    if choice in ('en', 'tr'):
        return choice
    return resolve(app_choice) if app_choice is not None else _lang


def set_lang(choice):
    """App language. choice: '' / None = follow Windows, or 'en' / 'tr'. Returns the language now in use."""
    global _lang
    _lang = resolve(choice)
    return _lang


def set_tg_lang(choice):
    """Telegram language. choice: '' / None = same as the app language, or 'en' / 'tr'."""
    global _tg_choice
    _tg_choice = choice if choice in ('en', 'tr') else ''
    return tg_lang()


def lang():
    return getattr(_force, 'lang', None) or _lang


def tg_lang():
    return _tg_choice or _lang


@contextlib.contextmanager
def forced(code):
    """Inside the block, L() and lazy log texts (in this thread) use `code`."""
    old = getattr(_force, 'lang', None)
    _force.lang = code
    try:
        yield
    finally:
        _force.lang = old


def L(en, tr):
    """App language."""
    return tr if lang() == 'tr' else en


def T(en, tr):
    """Telegram language."""
    code = getattr(_force, 'lang', None) or tg_lang()
    return tr if code == 'tr' else en


class _Lazy:
    __slots__ = ('en', 'tr')

    def __init__(self, en, tr):
        self.en, self.tr = en, tr

    def __str__(self):
        return self.tr if lang() == 'tr' else self.en

    def __repr__(self):
        return repr(str(self))


def LL(en, tr):
    """Lazy text for log messages and their arguments: resolved when the record is formatted."""
    return _Lazy(en, tr)
