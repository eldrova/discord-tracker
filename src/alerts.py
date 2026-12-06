"""Error alerts to Telegram.

- Alerter: rate-limited (per key) async alerts; ignores /sessiz on purpose.
- AlertLogHandler: forwards every ERROR log record as a short alert.
- send_alert_blocking: for fatal errors outside discord.py's event loop
  (startup failures, crashes after the loop has closed).
Everything sent is passed through redact() so tokens never leave the machine.
"""
import asyncio
import logging
import re
import time

from telegram import Bot

import i18n
from i18n import LL, T

log = logging.getLogger('alerts')

DEFAULT_COOLDOWN_SEC = 30 * 60
MAX_LEN = 1000

_TOKEN_PATTERNS = [
    re.compile(r'[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}'),   # Discord token
    re.compile(r'\d{8,10}:[A-Za-z0-9_-]{35}'),                                # Telegram bot token
]


def redact(text, secrets=()):
    for secret in secrets:
        if secret:
            text = text.replace(secret, '[gizli]')
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub('[gizli]', text)
    return text if len(text) <= MAX_LEN else text[:MAX_LEN - 1] + '…'


def send_alert_blocking(token, chat_id, text, secrets=()):
    """Send one message without relying on any running event loop. Never raises."""
    async def _send():
        bot = Bot(token)
        async with bot:
            await bot.send_message(chat_id=int(chat_id), text=redact(text, secrets))
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(asyncio.wait_for(_send(), timeout=20))
        return True
    except Exception as e:
        log.error(LL('Alert could not be sent to Telegram: %s', 'Uyarı Telegram\'a gönderilemedi: %s'), redact(str(e), secrets), extra={'no_alert': True})
        return False
    finally:
        loop.close()


class Alerter:
    def __init__(self, send, secrets=(), cooldown_sec=DEFAULT_COOLDOWN_SEC):
        self._send = send                 # async callable(text) -> bool, must NOT honour /sessiz
        self.secrets = [s for s in secrets if s]
        self.cooldown_sec = cooldown_sec
        self._last_sent = {}              # key -> unix time
        self.loop = None
        self.sending = False              # set while sending, so failures while alerting don't alert again

    def attach_loop(self, loop):
        self.loop = loop

    async def alert(self, key, text, cooldown=True):
        now = time.time()
        if cooldown and now - self._last_sent.get(key, 0) < self.cooldown_sec:
            log.info(LL('Alert within its repeat limit, not sent: %s', 'Uyarı tekrar sınırında, gönderilmedi: %s'), key)
            return False
        self._last_sent[key] = now
        self.sending = True
        try:
            return await self._send(redact(text, self.secrets))
        finally:
            self.sending = False

    def alert_soon(self, key, text):
        """Schedule an alert from sync code (e.g. a logging handler), on any thread."""
        if self.loop is None or self.loop.is_closed():
            return
        self.loop.call_soon_threadsafe(lambda: self.loop.create_task(self.alert(key, text)))


class AlertLogHandler(logging.Handler):
    """Turns ERROR log records into Telegram alerts (rate-limited per message shape)."""

    def __init__(self, alerter):
        super().__init__(level=logging.ERROR)
        self.alerter = alerter

    def emit(self, record):
        try:
            if getattr(record, 'no_alert', False) or self.alerter.sending:
                return
            with i18n.forced(i18n.tg_lang()):              # log texts are lazy: render this one for Telegram
                message = record.getMessage()
            lines = [f"⚠️ {T('Bot error', 'Bot hatası')} ({record.name})", message]
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                lines.append(f"{type(exc).__name__}: {exc}")
                tb = record.exc_info[2]
                while tb is not None and tb.tb_next is not None:
                    tb = tb.tb_next
                if tb is not None:
                    code = tb.tb_frame.f_code
                    lines.append(f"{T('Where', 'Yer')}: {code.co_filename.split(chr(92))[-1]}:{tb.tb_lineno} ({code.co_name})")
            lines.append(T('Details', 'Ayrıntı') + ': logs\\bot.log')
            key = 'log:' + record.name + ':' + re.sub(r'\d+', '#', message)[:100]
            self.alerter.alert_soon(key, '\n'.join(lines))
        except Exception:
            self.handleError(record)
