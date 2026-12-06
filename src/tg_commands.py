"""Telegram side: sending notifications (with /sessiz mute) and the bot commands.

Commands only answer in TELEGRAM_CHAT_ID; anything from other chats is ignored.
Every command has a Turkish and an English name (both always work); the command menu shows the current language's.
Polling runs inside discord.py's event loop (started once from on_ready).
"""
import asyncio
import logging
import math
from datetime import timedelta

from telegram import BotCommand
from telegram.error import RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, filters

import timeutil
from i18n import LL, T
from timeutil import fmt_human, format_duration, tz_label

log = logging.getLogger('telegram_bridge')

# (Turkish name, English name)
NAMES = {'kim': ('kim', 'who'), 'istatistik': ('istatistik', 'stats'), 'sessiz': ('sessiz', 'mute'),
         'durum': ('durum', 'status'), 'yardim': ('yardim', 'help')}


def cmd(key):
    tr, en = NAMES[key]
    return T(en, tr)


def commands():
    """Telegram command menu in the current language."""
    return [
        (cmd('kim'), T("Who is in voice right now, and for how long", 'Şu an seste kim var, ne kadardır')),
        (cmd('istatistik'), T('today | yesterday | week | month | all', 'bugün | dün | hafta | ay | tümü')),
        (cmd('sessiz'), T('30m | 2h | 1d | off', '30dk | 2s | 1g | kapat')),
        (cmd('durum'), T('Bot, Discord, DPI and database status', 'Bot, Discord, DPI ve veritabanı durumu')),
        (cmd('yardim'), T('Command list', 'Komut listesi')),
    ]


def zone_note():
    """Last line of /help: which time zone the times are in."""
    if timeutil.zone_name() == timeutil.DEFAULT_ZONE:
        return T("All times are Turkey time (TRT, UTC+3).", "Tüm saatler TSİ.")
    city, label, utc = timeutil.zone_city(), timeutil.tz_label(), timeutil.utc_offset_text()
    extra = f", {utc}" if label != utc else ''
    return T(f"All times are {city} time ({label}{extra}).", f"Tüm saatler {city} saatine göre ({label}{extra}).")


def help_text():
    return T(
        "🤖 Commands\n"
        "/who — who is in voice right now, and for how long\n"
        "/stats [today|yesterday|week|month|all] — longest in voice / streaming / on camera, busiest hours\n"
        "/mute 30m | 2h | 1d — turn notifications off for a while (recording continues)\n"
        "/mute off — turn notifications back on\n"
        "/status — bot, Discord, DPI and database status\n",
        "🤖 Komutlar\n"
        "/kim — şu an seste kim var, ne kadardır orada\n"
        "/istatistik [bugün|dün|hafta|ay|tümü] — en çok seste / yayında / kamerada kalanlar, en yoğun saatler\n"
        "/sessiz 30dk | 2s | 1g — bildirimleri bir süre kapat (kayıt devam eder)\n"
        "/sessiz kapat — bildirimleri tekrar aç\n"
        "/durum — bot, Discord, DPI ve veritabanı durumu\n") + zone_note()


PERIODS = {
    'bugün': 'today', 'bugun': 'today', 'today': 'today',
    'dün': 'yesterday', 'dun': 'yesterday', 'yesterday': 'yesterday',
    'hafta': 'week', 'week': 'week', 'ay': 'month', 'month': 'month',
    'tümü': 'all', 'tumu': 'all', 'hepsi': 'all', 'all': 'all',
}

MUTE_KEY = 'mute_until_unix'
MUTE_FOREVER_UNIX = 4102444800.0      # 2100-01-01: "off until switched back on" (tray toggle)


def mute_text(until):
    """'süresiz kapalı' or '03.12.2026 22:30 (TSİ) saatine kadar kapalı' (or the English wording)."""
    if until.year >= 2100:
        return T('off until turned back on', 'süresiz kapalı')
    return T(f"off until {fmt_human(until)} ({tz_label()})", f"{fmt_human(until)} ({tz_label()}) saatine kadar kapalı")


class TelegramBridge:
    def __init__(self, token, chat_id, ctx):
        self.chat_id = int(chat_id)
        self.ctx = ctx
        self.app = Application.builder().token(token).build()
        self._started = False
        chat_filter = filters.Chat(chat_id=self.chat_id)
        for key, handler in (('kim', self.cmd_kim), ('istatistik', self.cmd_istatistik),
                             ('sessiz', self.cmd_sessiz), ('durum', self.cmd_durum), ('yardim', self.cmd_yardim)):
            self.app.add_handler(CommandHandler(list(NAMES[key]), handler, filters=chat_filter))
        self.app.add_handler(CommandHandler('start', self.cmd_yardim, filters=chat_filter))

    # --- lifecycle --------------------------------------------------------
    async def start(self):
        if self._started:
            return
        self._started = True
        await self.app.initialize()
        await self.refresh_commands()
        await self.app.start()
        await self.app.updater.start_polling(drop_pending_updates=True, error_callback=self._polling_error)
        log.info(LL('Listening for Telegram commands', 'Telegram komutları dinleniyor'))

    async def refresh_commands(self):
        """(Re)send the command menu in the current language (also after the language is changed)."""
        try:
            await self.app.bot.set_my_commands([BotCommand(n, d) for n, d in commands()])
        except TelegramError as e:
            log.warning(LL('Command menu could not be set: %s', 'Komut menüsü ayarlanamadı: %s'), e)

    @staticmethod
    def _polling_error(error):
        log.error(LL('Telegram polling error: %s', 'Telegram polling hatası: %s'), error)

    async def stop(self):
        if not self._started:
            return
        self._started = False
        try:
            if self.app.updater.running:
                await self.app.updater.stop()
            if self.app.running:
                await self.app.stop()
            await self.app.shutdown()
            log.info(LL('Telegram stopped', 'Telegram durduruldu'))
        except Exception:
            log.exception(LL('Error while closing Telegram', 'Telegram kapatılırken hata'))

    # --- sending ----------------------------------------------------------
    async def send(self, text):
        for attempt in (1, 2):
            try:
                await self.app.bot.send_message(chat_id=self.chat_id, text=text)
                return True
            except RetryAfter as e:
                wait = e.retry_after.total_seconds() if isinstance(e.retry_after, timedelta) else float(e.retry_after)
                log.warning(LL('Telegram rate limit, waiting %.0f s', 'Telegram hız sınırı, %.0f sn bekleniyor'), wait)
                if attempt == 1:
                    await asyncio.sleep(wait + 1)
            except Exception as e:
                log.error(LL('Error while sending the Telegram message: %s', 'Telegram mesajı gönderilirken hata oluştu: %s'), e)
                print(T('Error while sending the Telegram message', 'Telegram mesajı gönderilirken hata oluştu')
                      + f': {e}')
                return False
        return False

    # --- commands ---------------------------------------------------------
    async def _reply(self, update, text):
        await update.effective_message.reply_text(text)

    async def cmd_yardim(self, update, context):
        await self._reply(update, help_text())

    async def cmd_kim(self, update, context):
        guild = self.ctx.guild()
        if guild is None:
            await self._reply(update, T("⚠️ Not connected to Discord, no server info.",
                                        "⚠️ Discord'a bağlı değil, sunucu bilgisi yok."))
            return
        snapshot = self.ctx.tracker.snapshot(guild)
        if not snapshot:
            await self._reply(update, T("🔇 Nobody is in voice right now.", "🔇 Şu an seste kimse yok."))
            return
        lines, any_estimated = [], False
        for channel, is_afk, people in snapshot:
            lines.append(f"{'💤' if is_afk else '🔊'} {channel.name} 👥 {len(people)}")
            for name, voice_sec, voice_est, stream_sec, camera_sec, streaming, camera, _user_id in people:
                parts = [f"• {name}"]
                if voice_sec is not None:
                    parts.append(('≥ ' if voice_est else '') + format_duration(voice_sec))
                    any_estimated = any_estimated or voice_est
                if streaming:
                    parts.append('🎥 ' + (format_duration(stream_sec) if stream_sec is not None else T('on', 'açık')))
                if camera:
                    parts.append('📸 ' + (format_duration(camera_sec) if camera_sec is not None else T('on', 'açık')))
                lines.append(' · '.join(parts))
            lines.append('')
        if any_estimated:
            lines.append(T('≥ : was already there when the bot started, so at least this long.',
                           '≥ : bot açıldığında zaten oradaydı, süre en az bu kadar.'))
        await self._reply(update, '\n'.join(lines).strip())

    def build_stats(self, period):
        storage = self.ctx.storage
        now = timeutil.now()
        today = timeutil.start_of_day(now)
        until = now
        if period == 'today':
            since, title = today, T('Today', 'Bugün')
        elif period == 'yesterday':
            since, until, title = today - timedelta(days=1), today, T('Yesterday', 'Dün')
        elif period == 'week':
            since, title = today - timedelta(days=6), T('Last 7 days', 'Son 7 gün')
        elif period == 'month':
            since, title = today - timedelta(days=29), T('Last 30 days', 'Son 30 gün')
        else:
            since, title = None, T('All time', 'Tüm zamanlar')
        names = storage.user_names()
        span = f"{fmt_human(since)} – {fmt_human(until)}" if since else f"– {fmt_human(until)}"
        lines = [f"📊 {title} · {span} ({tz_label()})", '']

        for kind, label in (('voice', T('🔊 In voice (AFK excluded)', '🔊 Seste (AFK hariç)')),
                            ('stream', T('🎥 Streaming', '🎥 Yayın')), ('camera', T('📸 Camera', '📸 Kamera'))):
            lines.append(label)
            rows = [(u, s) for u, s in storage.totals_by_user(kind, since, until) if s >= 1][:10]
            if not rows:
                lines.append('—')
            for i, (user_id, seconds) in enumerate(rows, 1):
                lines.append(f"{i}. {names.get(user_id, str(user_id))} — {format_duration(seconds)}")
            lines.append('')

        lines.append(T('⏰ Busiest hours', '⏰ En yoğun saatler'))
        for kind, label in (('voice', T('Voice', 'Ses')), ('stream', T('Streaming', 'Yayın')),
                            ('camera', T('Camera', 'Kamera'))):
            hours = [(h, s) for h, s in storage.totals_by_hour(kind, since, until) if s >= 60][:3]
            if hours:
                m = timeutil.display_minute()                  # 30 in zones like India (UTC+5:30)
                text = ' · '.join(f"{h:02d}:{m:02d}–{(h + 1) % 24:02d}:{m:02d} ({format_duration(s)})" for h, s in hours)
                lines.append(f"{label}: {text}")
            else:
                lines.append(f"{label}: —")
        return '\n'.join(lines)

    async def cmd_istatistik(self, update, context):
        arg = context.args[0].lower() if context.args else 'today'
        period = PERIODS.get(arg)
        if period is None:
            await self._reply(update, T("Usage: /stats [today|yesterday|week|month|all]",
                                        "Kullanım: /istatistik [bugün|dün|hafta|ay|tümü]"))
            return
        await self._reply(update, self.build_stats(period))

    async def cmd_sessiz(self, update, context):
        storage = self.ctx.storage
        arg = ' '.join(context.args).strip().lower() if context.args else ''
        now = timeutil.now()
        if not arg:
            until = muted_until(storage)
            if until:
                state = T(f"🔕 Notifications are {mute_text(until)}.", f"🔕 Bildirimler {mute_text(until)}.")
            else:
                state = T("🔔 Notifications are on.", "🔔 Bildirimler açık.")
            await self._reply(update, state + "\n" + T("Usage: /mute 30m | 2h | 1d | off",
                                                        "Kullanım: /sessiz 30dk | 2s | 1g | kapat"))
            return
        if arg in ('kapat', 'aç', 'ac', 'off', 'iptal', 'on', 'cancel'):
            storage.set_state(MUTE_KEY, None)
            storage.log_event(now, 'notify_unmute')
            self.ctx.on_mute_change()
            await self._reply(update, T("🔔 Notifications are back on.", "🔔 Bildirimler tekrar açık."))
            return
        duration = timeutil.parse_duration(arg)
        if duration is None:
            await self._reply(update, T("Couldn't read the duration. Examples: /mute 30m, /mute 2h, /mute 1d, /mute off",
                                        "Süre anlaşılmadı. Örnek: /sessiz 30dk, /sessiz 2s, /sessiz 1g, /sessiz kapat"))
            return
        until = now + duration
        storage.set_state(MUTE_KEY, until.timestamp())
        storage.log_event(now, 'notify_mute', detail={'until': timeutil.fmt_ts(until)})
        self.ctx.on_mute_change()
        await self._reply(update, T(f"🔕 Notifications {mute_text(until)}. Recording continues.",
                                    f"🔕 Bildirimler {mute_text(until)}. Kayıt devam ediyor."))

    async def cmd_durum(self, update, context):
        await self._reply(update, self.build_status())

    def build_status(self):
        ctx, storage = self.ctx, self.ctx.storage
        now = timeutil.now()
        client = ctx.client
        connected = client.is_ready() and not client.is_closed()
        latency = client.latency
        if connected and latency and not math.isnan(latency):
            latency_text = T('latency', 'gecikme') + f" {latency * 1000:.0f} ms"
        else:
            latency_text = T('no latency', 'gecikme yok')
        guild_ok = ctx.guild() is not None
        link = T('✅ connected', '✅ bağlı') if connected else T('❌ not connected', '❌ bağlı değil')
        lines = [f"🤖 {T('Status', 'Durum')} · {fmt_human(now, with_seconds=True)} ({tz_label()})",
                 f"Discord: {link} · {latency_text} · {T('server', 'sunucu')} {'✅' if guild_ok else '❌'}",
                 f"{T('Uptime', 'Çalışma süresi')}: {format_duration((now - ctx.started_at).total_seconds())} "
                 f"({T('started', 'başlangıç')} {fmt_human(ctx.started_at)})"]
        if ctx.dpi is not None:
            st = ctx.dpi.status()
            restarts = sum(ctx.dpi.restarts.values())
            lines.append('DPI: ' + ' · '.join(f"{n} {'✅' if ok else '❌'}" for n, ok in st.items())
                         + f" · {T('restarts', 'yeniden başlatma')} {restarts}")
        else:
            lines.append('DPI: ' + T('not used', 'kullanılmıyor'))
        until = muted_until(storage)
        present = None
        if not until and hasattr(ctx, 'presence_muted_by'):
            try:
                present = ctx.presence_muted_by()
            except Exception:
                log.exception(LL('Mute-while-in-voice state could not be read', 'Sesteyken susturma durumu okunamadı'))
        ntf = T('Notifications', 'Bildirimler')
        if until:
            lines.append(f"{ntf}: 🔕 {mute_text(until)}")
        elif present:
            lines.append(f"{ntf}: 🔕 " + T(f"not sent while {present} is in voice",
                                           f"{present} seste olduğu için gönderilmiyor"))
        else:
            lines.append(f"{ntf}: 🔔 " + T('on', 'açık'))
        c = storage.counts()
        lines.append(T(f"Database: {storage.size_bytes() / 1024 / 1024:.2f} MB · {c['events']} events · "
                       f"{c['sessions']} sessions ({c['open_sessions']} open) · {c['users']} people",
                       f"Veritabanı: {storage.size_bytes() / 1024 / 1024:.2f} MB · {c['events']} olay · "
                       f"{c['sessions']} oturum ({c['open_sessions']} açık) · {c['users']} kişi"))
        hb = storage.get_state('heartbeat_unix')
        if hb:
            lines.append(f"{T('Last heartbeat', 'Son heartbeat')}: "
                         f"{timeutil.from_unix(float(hb)).strftime('%H:%M:%S')}")
        return '\n'.join(lines)


def muted_until(storage):
    value = storage.get_state(MUTE_KEY)
    if not value:
        return None
    until = timeutil.from_unix(float(value))
    return until if until > timeutil.now() else None


class Notifier:
    """async callable used by the tracker; drops messages while /sessiz is active."""

    def __init__(self, bridge, storage):
        self.bridge = bridge
        self.storage = storage

    async def __call__(self, text):
        flat = text.replace('\n', ' | ')
        if muted_until(self.storage):
            log.info(LL('Notification (muted, not sent): %s', 'Bildirim (sessiz, gönderilmedi): %s'), flat)
            return
        log.info(LL('Notification: %s', 'Bildirim: %s'), flat)
        await self.bridge.send(text)
