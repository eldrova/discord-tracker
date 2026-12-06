"""Shared core: config, logging, the Discord client and the BotSupervisor that runs it.

Entry points: bot.py / bot_dpi.py (console) and tray.py (the "Discord Tracker" app). All of
them go through BotSupervisor, which runs the bot on its own asyncio loop in a
background thread and can restart it (e.g. when DPI is switched on/off).
"""
import asyncio
import logging
import os
import sys
import threading
import time
from datetime import timedelta
from logging.handlers import TimedRotatingFileHandler

import discord
import telegram
from dotenv import dotenv_values

import secrets_store
import timeutil
from alerts import Alerter, AlertLogHandler
from i18n import LL, L, T
from paths import DB_PATH, ENV_PATH, LOG_DIR, LOG_FILE
from status_tracker import StatusTracker
from storage import Storage
from tg_commands import MUTE_FOREVER_UNIX, MUTE_KEY, Notifier, TelegramBridge, muted_until
from tracker import VoiceTracker

log = logging.getLogger('bot')

DOWNTIME_ALERT_SEC = 5 * 60   # Discord disconnected / not connected / bot offline longer than this -> alert


# --- single instance -----------------------------------------------------------
_instance_mutex = None


def acquire_single_instance():
    """True if this is the only running copy (Windows named mutex), else False.

    A second copy would kill the first one's DPI children, double every
    notification and fight over Telegram getUpdates. Windows releases the
    mutex automatically when the process dies, however it ends.
    """
    global _instance_mutex
    if sys.platform == 'darwin':
        from macos import acquire_single_instance as mac_lock
        return mac_lock()
    if _instance_mutex is not None or os.name != 'nt':
        return True
    import ctypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    handle = k32.CreateMutexW(None, False, 'Local\\discord-bot-voice-tracker')
    if ctypes.get_last_error() == 183:   # ERROR_ALREADY_EXISTS
        return False
    _instance_mutex = handle
    return True


def ensure_single_instance():
    """Console variant: print and exit if another copy is running."""
    if not acquire_single_instance():
        print(L('The bot is already running. A second copy was not started.',
                'Bot zaten çalışıyor. İkinci kopya açılmadı.'))
        raise SystemExit(2)


# --- config ------------------------------------------------------------------
def labels():
    return {
        'DISCORD_TOKEN': 'Discord token',
        'TELEGRAM_TOKEN': 'Telegram bot token',
        'TELEGRAM_CHAT_ID': L('Telegram chat ID', 'Telegram sohbet ID'),
        'DISCORD_GUILD_ID': L('Server ID', 'Sunucu ID'),
        'BANNED_CHANNEL_ID': L('Silent channel ID', 'Bildirimsiz kanal ID'),
        'PRESENCE_MUTE_USER': L('Mute-while-in-voice user', 'Sesteyken susturan kullanıcı'),
        'STATUS_CHANNEL_ID': L('Status tracking channel ID', 'Durum takibi kanal ID'),
    }
REQUIRED = ('DISCORD_TOKEN', 'TELEGRAM_TOKEN', 'TELEGRAM_CHAT_ID', 'DISCORD_GUILD_ID')


def split_ids(text):
    return [p.strip() for p in str(text or '').replace(';', ',').replace(' ', ',').split(',') if p.strip()]


def parse_config(values):
    """Validate raw string values -> config dict. Raises ValueError with a Turkish message (no values in it)."""
    LABELS = labels()
    digits_only = L('must contain digits only', 'sadece rakamlardan oluşmalı')
    missing = [LABELS[k] for k in REQUIRED if not str(values.get(k, '')).strip()]
    if missing:
        raise ValueError(L('Missing settings: ', 'Ayarlar eksik: ') + ', '.join(missing))
    v = {k: str(values.get(k) or '').strip() for k in secrets_store.KEYS}
    for key in ('TELEGRAM_CHAT_ID', 'DISCORD_GUILD_ID'):
        if not v[key].lstrip('-').isdigit():
            raise ValueError(f'{LABELS[key]} {digits_only}')
    banned = split_ids(v['BANNED_CHANNEL_ID'])
    if not all(b.isdigit() for b in banned):
        raise ValueError(f"{LABELS['BANNED_CHANNEL_ID']} {digits_only}")
    if v['STATUS_CHANNEL_ID'] and not v['STATUS_CHANNEL_ID'].isdigit():
        raise ValueError(f"{LABELS['STATUS_CHANNEL_ID']} {digits_only}")
    return {
        'DISCORD_TOKEN': v['DISCORD_TOKEN'],
        'TELEGRAM_TOKEN': v['TELEGRAM_TOKEN'],
        'TELEGRAM_CHAT_ID': v['TELEGRAM_CHAT_ID'],
        'DISCORD_GUILD_ID': int(v['DISCORD_GUILD_ID']),       # Takip edilecek serverın ID'si
        'BANNED_CHANNEL_IDS': [int(b) for b in banned],        # Bildirim gönderilmeyecek kanallar
        'PRESENCE_MUTE_USER': v['PRESENCE_MUTE_USER'],         # name or user ID, '' = none
        'STATUS_CHANNEL_ID': int(v['STATUS_CHANNEL_ID'] or 0) or None,  # statuses: members of this channel only
    }


def load_config():
    """Tokens and IDs from the encrypted store (data/secrets.bin). Re-read on every (re)start.

    If there is no store yet but a legacy .env exists, its values are imported once.
    The .env file itself is left in place.
    """
    try:
        values = secrets_store.load()
    except (OSError, ValueError) as e:
        raise SystemExit(L(f'Saved settings could not be read ({type(e).__name__}). Enter them again in Settings.',
                           f'Kayıtlı ayarlar okunamadı ({type(e).__name__}). Ayarlar penceresinden yeniden gir.'))
    if not values and os.path.exists(ENV_PATH):
        env = {k: (v or '') for k, v in dotenv_values(ENV_PATH).items() if k in secrets_store.KEYS}
        try:
            parse_config(env)
        except ValueError:
            pass
        else:
            secrets_store.save(env)
            log.info(LL('Settings from .env moved to the encrypted store (data/secrets.bin)',
                        '.env içindeki ayarlar şifreli depoya aktarıldı (data/secrets.bin)'))
        values = env
    try:
        return parse_config(values)
    except ValueError as e:
        raise SystemExit(str(e))


# --- logging -----------------------------------------------------------------
class _TsiFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return timeutil.from_unix(record.created).strftime('%Y-%m-%d %H:%M:%S')

    def format(self, record):
        record.tz = timeutil.tz_label(app=True)   # the log file is written in the app language
        return super().format(record)


def setup_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    fmt = _TsiFormatter('%(asctime)s %(tz)s [%(levelname)s] %(name)s: %(message)s')
    file_handler = TimedRotatingFileHandler(LOG_FILE, when='midnight', backupCount=30, encoding='utf-8')
    file_handler.setFormatter(fmt)
    handlers = [file_handler]
    if sys.stdout is not None:            # windowed exe / pythonw have no console
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(fmt)
        handlers.append(console)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers[:] = handlers
    # httpx logs full request URLs at INFO, and Telegram URLs contain the bot token.
    for noisy in ('httpx', 'httpcore', 'apscheduler', 'PIL'):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger('discord').setLevel(logging.INFO)
    logging.getLogger('discord.gateway').setLevel(logging.WARNING)


# --- client ------------------------------------------------------------------
class BotContext:
    def __init__(self, client, storage, tracker, dpi, guild_id):
        self.client = client
        self.storage = storage
        self.tracker = tracker
        self.dpi = dpi
        self.guild_id = guild_id
        self.started_at = timeutil.now()
        self.on_mute_change = lambda: None    # set by the supervisor: tells the tray when /sessiz changes

    def presence_muted_by(self):
        """Name of the watched user if presence-mute is active and they are in voice, else None."""
        return self.tracker.present_user(self.guild()) if self.tracker is not None else None

    def guild(self):
        return self.client.get_guild(self.guild_id)


class TrackerClient(discord.Client):
    def __init__(self, config, storage, alerter, dpi=None, on_state=None, presence_user=None,
                 on_mute_change=None, status_notify=None, **options):
        super().__init__(**options)
        self.config = config
        self.storage = storage
        self.dpi = dpi
        self.alerter = alerter
        self.on_state = on_state or (lambda state: None)
        self.ctx = BotContext(self, storage, None, dpi, config['DISCORD_GUILD_ID'])
        if on_mute_change is not None:
            self.ctx.on_mute_change = on_mute_change
        self.telegram = TelegramBridge(config['TELEGRAM_TOKEN'], config['TELEGRAM_CHAT_ID'], self.ctx)
        notifier = Notifier(self.telegram, storage)
        self.tracker = VoiceTracker(storage, notifier,
                                    config['DISCORD_GUILD_ID'], config['BANNED_CHANNEL_IDS'],
                                    presence_user=presence_user)
        self.ctx.tracker = self.tracker
        self.status = StatusTracker(storage, notifier, config['DISCORD_GUILD_ID'], mute_reason=self.ctx.presence_muted_by,
                                    notify_enabled=status_notify,
                                    channel_id=config.get('STATUS_CHANNEL_ID'))
        self._background_started = False
        self._disconnected_at = None   # log a disconnect once, not on every reconnect attempt
        self._down_alerted = False

    async def _reconnected(self, how):
        self.on_state('connected')
        if self._disconnected_at is None:
            return
        down_sec = timeutil.now().timestamp() - self._disconnected_at
        log.info(LL('Discord connection is back (%s, after %.0f s)', 'Discord bağlantısı geri geldi (%s, %.0f sn sonra)'), how,
                 down_sec)
        self._disconnected_at = None
        if self._down_alerted:
            self._down_alerted = False
            dur = timeutil.format_duration(down_sec)
            await self.alerter.alert('discord_up', T(f"✅ Discord connection is back. It was down for {dur}.",
                                                     f"✅ Discord bağlantısı geri geldi. {dur} kopuk kaldı."),
                                     cooldown=False)

    async def on_ready(self):
        print(L('Logged in.', 'Giriş yapıldı.'))
        log.info(LL('Discord login done', 'Discord girişi tamam'))
        first_ready = not self._background_started
        reconcile = None
        guild = self.get_guild(self.config['DISCORD_GUILD_ID'])
        if guild:
            print(L('Connected to the server.', 'Sunucuya bağlanıldı.'))
            last_seen = self.storage.get_state('heartbeat_unix')    # read before reconcile moves it to now
            reconcile = self.tracker.reconcile(guild)
            await self._subscribe_status(guild, float(last_seen) if last_seen else None)
        else:
            print(L('Could not connect to the server!', 'Sunucuya bağlanılamadı!'))
            log.error(LL('Server not found: %s', 'Sunucu bulunamadı: %s'), self.config['DISCORD_GUILD_ID'], extra={'no_alert': True})
            await self.alerter.alert('guild_missing', T(
                "⚠️ The tracked server was not found, voice channels can't be watched.\n"
                "The account may have been removed from the server, or the server ID is wrong.",
                "⚠️ Takip edilen sunucu bulunamadı, ses kanalları izlenemiyor.\n"
                "Hesap sunucudan çıkarılmış ya da DISCORD_GUILD_ID yanlış olabilir."))
        await self._reconnected('yeni oturum')

        if first_ready:                              # on_ready fires again after reconnects
            self._background_started = True
            self.loop.create_task(self._heartbeat_loop())
            self.loop.create_task(self._connection_monitor())
            if self.dpi is not None:
                self.dpi.alert = self.alerter.alert
                self.dpi.start_watchdog()
            try:
                await self.telegram.start()
            except Exception:
                log.exception(LL('Telegram commands could not start (notifications are still sent)',
                                 'Telegram komutları başlatılamadı (bildirimler yine gönderilir)'))
            offline = (reconcile or {}).get('offline_sec')
            if offline and offline > DOWNTIME_ALERT_SEC:
                now = timeutil.now()
                since = now - timedelta(seconds=offline)
                end = now.strftime('%H:%M') if since.date() == now.date() else timeutil.fmt_human(now)   # display zone
                span = f"{timeutil.fmt_human(since)} – {end} {timeutil.tz_label()} ({timeutil.format_duration(offline)})"
                await self.alerter.alert('startup', T(f"🔄 Bot started again.\nIt was off: {span}",
                                                      f"🔄 Bot yeniden açıldı.\nKapalıydı: {span}"),
                                         cooldown=False)

    async def on_resumed(self):
        await self._reconnected('oturum devam etti')
        guild = self.get_guild(self.config['DISCORD_GUILD_ID'])
        if guild:
            # not known whether the member-list subscription survives a resume: ask again, keeping the mirror
            await self._subscribe_status(guild, timeutil.now().timestamp(), reset=False)

    async def _subscribe_status(self, guild, last_seen, reset=True):
        try:
            await self.status.subscribe(self, guild, last_seen, reset=reset)
        except Exception:
            log.exception(LL('Status tracking could not start', 'Durum takibi başlatılamadı'))

    async def on_socket_response(self, msg):
        if msg.get('t') == 'GUILD_MEMBER_LIST_UPDATE':
            await self.status.handle(msg.get('d') or {})

    async def on_disconnect(self):
        # discord.py fires this on every failed reconnect attempt; keep only the first one.
        if self._disconnected_at is None and not self.is_closed():
            self._disconnected_at = timeutil.now().timestamp()
            log.warning(LL('Discord connection lost, reconnecting', 'Discord bağlantısı koptu, yeniden bağlanılıyor'))
            self.on_state('reconnecting')

    async def _connection_monitor(self):
        """Alert once if Discord stays disconnected longer than DOWNTIME_ALERT_SEC."""
        while not self.is_closed():
            await asyncio.sleep(30)
            await self._check_connection()

    async def _check_connection(self):
        since = self._disconnected_at
        if since is None or self._down_alerted:
            return
        down_sec = timeutil.now().timestamp() - since
        if down_sec >= DOWNTIME_ALERT_SEC:
            self._down_alerted = True
            await self.alerter.alert(
                'discord_down',
                T(f"⚠️ Discord connection has been down for {timeutil.format_duration(down_sec)} "
                  f"(since {timeutil.from_unix(since).strftime('%H:%M')} {timeutil.tz_label()}).\n"
                  f"The bot keeps trying to reconnect. Could be the internet or DPI; voice events are missed meanwhile.",
                  f"⚠️ Discord bağlantısı {timeutil.format_duration(down_sec)} süredir kopuk "
                  f"(kopma: {timeutil.from_unix(since).strftime('%H:%M')} {timeutil.tz_label()}).\n"
                  f"Bot yeniden bağlanmayı deniyor. İnternet ya da DPI sorunu olabilir; bu sürede ses olayları kaçar."),
                cooldown=False)

    async def on_voice_state_update(self, member, before, after):
        try:
            await self.tracker.handle(member, before, after)
        except Exception:
            log.exception(LL('Error while handling a voice event', 'Ses olayı işlenirken hata'))

    async def _heartbeat_loop(self):
        while not self.is_closed():
            # Only while connected: after an outage, reconcile closes sessions at the last time we could see them.
            if self._disconnected_at is None:
                try:
                    self.tracker.heartbeat()
                except Exception:
                    log.exception(LL('Heartbeat could not be written', 'Heartbeat yazılamadı'))
            await asyncio.sleep(60)

    async def close(self):
        if self.is_closed():
            return
        log.info(LL('Bot shutting down', 'Bot kapanıyor'))
        try:
            if self._disconnected_at is None and self._background_started:
                self.tracker.heartbeat()
            self.storage.log_event(timeutil.now(), 'bot_stop')
        except Exception:
            log.exception(LL('Shutdown record could not be written', 'Kapanış kaydı yazılamadı'))
        self.status.stop()
        await self.telegram.stop()
        await super().close()


# --- supervisor ----------------------------------------------------------------
_WAIT_FOR_USER = 'wait'      # don't retry by itself (bad token, DPI files missing): wait for restart()


class BotSupervisor:
    """Runs the bot on its own asyncio loop in a background thread.

    Thread-safe controls: start(), restart(use_dpi=None), stop(), status(),
    set_notifications(). State: stopped / starting / connected / reconnecting /
    waiting (retry back-off) / error (needs the user: bad token, DPI missing).
    """

    def __init__(self, use_dpi, on_state=None, exit_on_fatal=False, on_mute=None):
        self.use_dpi = use_dpi
        self.on_state = on_state or (lambda state, detail: None)
        self.on_mute = on_mute or (lambda until: None)   # until (datetime) or None; called on the bot thread
        self._mute_timer = None
        import settings as settings_mod
        loaded = settings_mod.load()
        self.presence_enabled = bool(loaded.get('presence_mute_enabled'))
        self.status_notify = bool(loaded.get('status_notify_enabled', True))
        self._presence_name = ''
        self.exit_on_fatal = exit_on_fatal          # console: exit instead of waiting for a restart
        self.state, self.detail = 'stopped', ''
        self.loop = None
        self.thread = None
        self.client = None
        self.dpi = None
        self.storage = None
        self.alerter = None
        self.started_at = timeutil.now()
        self._stop = False
        self._restart = False
        self._wake = None
        self._attempt = 0
        self._not_connected_since = None
        self._tg_bot = None
        self._tg_token = None
        self._tg_ready = False
        self._chat_id = None
        self._last_status = {}

    # ---- thread-safe API ------------------------------------------------------
    def start(self):
        self.thread = threading.Thread(target=self._thread_main, name='bot-core', daemon=True)
        self.thread.start()

    def restart(self, use_dpi=None):
        def _do():
            if use_dpi is not None:
                self.use_dpi = use_dpi
            self._restart = True
            self._wake.set()
            if self.client is not None and not self.client.is_closed():
                self.loop.create_task(self.client.close())
        self._call(_do)

    def stop(self, timeout=20):
        def _do():
            self._stop = True
            self._wake.set()
            if self.client is not None and not self.client.is_closed():
                self.loop.create_task(self.client.close())
        self._call(_do)
        if self.thread is not None:
            self.thread.join(timeout)

    def status(self, timeout=1.5):
        """Snapshot for the tray panel (collected on the bot thread; SQLite is bound to it)."""
        if self.loop is None or not self.loop.is_running():
            return dict(self._last_status, state=self.state, detail=self.detail, use_dpi=self.use_dpi)
        try:
            fut = asyncio.run_coroutine_threadsafe(self._collect_status(), self.loop)
            self._last_status = fut.result(timeout)
        except Exception:
            self._last_status = dict(self._last_status, state=self.state, detail=self.detail, use_dpi=self.use_dpi)
        return self._last_status

    def set_notifications(self, enabled, timeout=2):
        async def _do():
            now = timeutil.now()
            if enabled:
                self.storage.set_state(MUTE_KEY, None)
                self.storage.log_event(now, 'notify_unmute', detail={'source': 'tray'})
            else:
                self.storage.set_state(MUTE_KEY, MUTE_FOREVER_UNIX)
                self.storage.log_event(now, 'notify_mute', detail={'source': 'tray', 'until': 'süresiz'})
            self._mute_changed()
        if self.loop is not None and self.loop.is_running():
            asyncio.run_coroutine_threadsafe(_do(), self.loop).result(timeout)

    def presence_user(self):
        """Watched user (name or ID) while the feature is on, else None. Read on every notification."""
        return self._presence_name if self.presence_enabled and self._presence_name else None

    def refresh_language(self):
        """After the Telegram language changed: re-send the command menu in it (texts follow on their own)."""
        client, loop = self.client, self.loop
        telegram = getattr(client, 'telegram', None) if client is not None else None
        if telegram is None or loop is None or not loop.is_running():
            return
        asyncio.run_coroutine_threadsafe(telegram.refresh_commands(), loop)

    def set_status_notify(self, enabled):
        self.status_notify = bool(enabled)           # read by StatusTracker on every send
        log.info(LL('Status notifications: %s', 'Durum bildirimleri: %s'), LL('on', 'açık') if enabled else LL('off', 'kapalı'))

    def set_presence_mute(self, enabled):
        self.presence_enabled = bool(enabled)        # plain attribute: takes effect on the next notification
        log.info(LL('Mute while in voice: %s', 'Sesteyken susturma: %s'), LL('on', 'açık') if enabled else LL('off', 'kapalı'))

    def _call(self, fn):
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(fn)

    # ---- internals (bot thread) -------------------------------------------------
    def _set_state(self, state, detail=''):
        if state == 'connected':
            self._attempt = 0
            self._not_connected_since = None
        elif self._not_connected_since is None and state in ('starting', 'waiting'):
            self._not_connected_since = time.time()
        if (state, detail) != (self.state, self.detail):
            log.info(LL('State: %s %s', 'Durum: %s %s'), state, detail)
        self.state, self.detail = state, detail
        try:
            self.on_state(state, detail)
        except Exception:
            log.exception(LL('State callback (on_state) error', 'Durum bildirimi (on_state) hatası'))

    def _client_state(self, state):
        self._set_state(state, '')
        if state == 'connected':
            self._mute_changed()        # a mute saved before a restart: tell the tray, arm its expiry

    def _mute_changed(self):
        """Bot thread. Push the current mute to the tray (instead of the tray polling for it) and wake up once
        more when a timed /sessiz runs out, so the menu's "Bildirimler" check comes back by itself."""
        if self._mute_timer is not None:
            self._mute_timer.cancel()
            self._mute_timer = None
        until = muted_until(self.storage) if self.storage is not None else None
        if until is not None and until.year < 2100:
            delay = (until - timeutil.now()).total_seconds() + 1
            self._mute_timer = self.loop.call_later(max(1.0, delay), self._mute_changed)
        try:
            self.on_mute(until)
        except Exception:
            log.exception(LL('Mute callback (on_mute) error', 'Sessiz bildirimi (on_mute) hatası'))

    def _thread_main(self):
        self.loop = asyncio.SelectorEventLoop() if os.name == 'nt' else asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except Exception:
            log.exception(LL('Bot core crashed', 'Bot çekirdeği çöktü'))
        finally:
            if self.storage is not None:
                self.storage.close()
            self.loop.close()

    async def _main(self):
        self._wake = asyncio.Event()
        self.storage = Storage(DB_PATH)
        self.alerter = Alerter(self._send_alert)
        self.alerter.attach_loop(self.loop)
        handler = AlertLogHandler(self.alerter)
        logging.getLogger().addHandler(handler)      # once per process, not per (re)start
        watch = self.loop.create_task(self._not_connected_watch())
        try:
            while not self._stop:
                self._restart = False
                self._wake.clear()
                result = await self._run_once()
                if self._stop:
                    break
                if self._restart:
                    self._not_connected_since = None
                    continue
                if result == _WAIT_FOR_USER:
                    if self.exit_on_fatal:
                        break
                    await self._wake.wait()
                    continue
                if result is not None:                 # back-off before retrying
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=result)
                    except asyncio.TimeoutError:
                        pass
        finally:
            watch.cancel()
            logging.getLogger().removeHandler(handler)
            await self._close_alert_bot()
            self._set_state('stopped')

    def _backoff(self):
        self._attempt += 1
        return min(300, 10 * 2 ** (self._attempt - 1))

    async def _run_once(self):
        """One bot lifetime. Returns None (stopped/restarted), seconds to wait before retry, or _WAIT_FOR_USER."""
        self._set_state('starting', L('Starting DPI', 'DPI başlatılıyor') if self.use_dpi else L('Connecting', 'Bağlanılıyor'))
        try:
            config = load_config()
        except SystemExit as e:
            log.error(LL('Settings error: %s', 'Ayar hatası: %s'), e, extra={'no_alert': True})
            self._set_state('error', str(e))
            return _WAIT_FOR_USER
        self.alerter.secrets = [config['DISCORD_TOKEN'], config['TELEGRAM_TOKEN']]
        self._presence_name = config['PRESENCE_MUTE_USER']
        if config['TELEGRAM_TOKEN'] != self._tg_token:        # one alert Bot per token, not per restart
            await self._close_alert_bot()
            self._tg_token = config['TELEGRAM_TOKEN']
            self._tg_bot = telegram.Bot(self._tg_token)
        self._chat_id = int(config['TELEGRAM_CHAT_ID'])

        dpi = None
        if self.use_dpi:
            from dpi import DpiManager
            try:
                dpi = DpiManager()
                await self.loop.run_in_executor(None, dpi.start)
            except SystemExit as e:
                missing = 'not found' in str(e) or 'bulunamadı' in str(e)
                hint = ("\n" + T('The dpi\\ subfolder of the bot folder is missing',
                                 'Bot klasöründeki dpi\\ alt klasörü eksik')
                        + " (dt-ciadpi.exe, dt-sing-box.exe, sing-box.json)." if missing else '')
                log.error(LL('DPI could not start: %s', 'DPI başlatılamadı: %s'), e, extra={'no_alert': True})
                await self.alerter.alert('dpi_start', T("⚠️ Bot could not start (DPI)", "⚠️ Bot başlatılamadı (DPI)")
                                         + f": {e}{hint}")
                self._set_state('error', L('DPI could not start', 'DPI başlatılamadı') + f': {e}')
                return _WAIT_FOR_USER
        self.dpi = dpi
        if self._stop or self._restart:
            if dpi:
                dpi.stop()
            self.dpi = None
            return None

        self._set_state('starting', L('Connecting to Discord', 'Discord\'a bağlanılıyor'))
        client = TrackerClient(config, self.storage, self.alerter, dpi=dpi, on_state=self._client_state,
                               on_mute_change=self._mute_changed,
                               presence_user=self.presence_user,
                               status_notify=lambda: self.status_notify,
                               loop=self.loop, intents=discord.Intents.all(),
                               proxy=dpi.proxy_url if dpi else None)
        self.client = client
        self.storage.log_event(timeutil.now(), 'bot_start', detail={'proxy': bool(dpi)})
        log.info(LL('Bot starting (DPI: %s)', 'Bot başlıyor (DPI: %s)'), LL('on', 'açık') if dpi else LL('off', 'kapalı'))
        result = None
        try:
            await client.start(config['DISCORD_TOKEN'], bot=False)
        except discord.LoginFailure:
            if not (self._stop or self._restart):
                log.error(LL('Discord token is invalid', 'Discord token geçersiz'), extra={'no_alert': True})
                await self.alerter.alert('login_failure', T(
                    "⚠️ Bot stopped: the Discord token is invalid (401).\n"
                    "Get a new token from the browser and enter it in Settings (tray icon > Settings).",
                    "⚠️ Bot durdu: Discord token geçersiz (401).\n"
                    "Tarayıcıdan yeni token alıp Ayarlar penceresine gir (tray simgesi > Ayarlar)."))
                self._set_state('error', L('Discord token is invalid', 'Discord token geçersiz'))
                result = _WAIT_FOR_USER
        except Exception as e:
            if not (self._stop or self._restart):
                delay = self._backoff()
                log.exception(LL('Bot failed, retrying in %d s', 'Bot hata verdi, %d sn sonra yeniden denenecek'), delay, extra={'no_alert': True})
                await self.alerter.alert('crash', T(f"⚠️ The bot failed, retrying in {delay} s.",
                                                    f"⚠️ Bot hata verdi, {delay} sn sonra yeniden denenecek.")
                                         + f"\n{type(e).__name__}: {e}")
                self._set_state('waiting', L(f'Retrying in {delay} s', f'{delay} sn sonra yeniden denenecek'))
                result = delay
        finally:
            try:
                if not client.is_closed():
                    await client.close()
            except Exception:
                log.exception(LL('Error while closing the client', 'İstemci kapatılırken hata'))
            self.client = None
            if dpi is not None:
                dpi.stop()
            self.dpi = None
        return result

    async def _not_connected_watch(self):
        """Alert if the bot hasn't reached Discord for DOWNTIME_ALERT_SEC since starting (no network at boot,
        DPI off without VPN, ...). Disconnects after a successful login are alerted by TrackerClient."""
        alerted_for = None
        while True:
            await asyncio.sleep(30)
            since = self._not_connected_since
            if since is None or self.state not in ('starting', 'waiting'):
                continue
            if time.time() - since >= DOWNTIME_ALERT_SEC and alerted_for != since:
                alerted_for = since
                await self.alerter.alert(
                    'not_connected',
                    T(f"⚠️ The bot hasn't been able to connect to Discord for "
                      f"{timeutil.format_duration(time.time() - since)} (DPI {'on' if self.use_dpi else 'off'}).\n"
                      f"Check the internet connection or the DPI setting.",
                      f"⚠️ Bot {timeutil.format_duration(time.time() - since)} süredir Discord'a bağlanamadı "
                      f"(DPI {'açık' if self.use_dpi else 'kapalı'}).\n"
                      f"İnternet bağlantısını ya da DPI ayarını kontrol et."))

    async def _send_alert(self, text):
        """Alerts use their own Telegram Bot object so they work even while the client is down."""
        if self._tg_bot is None:
            return False
        try:
            if not self._tg_ready:
                await self._tg_bot.initialize()
                self._tg_ready = True
            await self._tg_bot.send_message(chat_id=self._chat_id, text=text)
            return True
        except Exception as e:
            log.error(LL('Alert could not be sent to Telegram: %s', 'Uyarı Telegram\'a gönderilemedi: %s'), e, extra={'no_alert': True})
            return False

    async def _close_alert_bot(self):
        bot, ready = self._tg_bot, self._tg_ready
        self._tg_bot, self._tg_ready = None, False
        if bot is not None and ready:
            try:
                await bot.shutdown()
            except Exception:
                log.warning(LL('Alert bot could not be closed', 'Uyarı botu kapatılamadı'), exc_info=True)

    async def _collect_status(self):
        client = self.client
        connected = client is not None and client.is_ready() and not client.is_closed() and self.state == 'connected'
        latency = None
        if connected and client.latency == client.latency:      # NaN check
            latency = round(client.latency * 1000)
        guild = client.get_guild(client.config['DISCORD_GUILD_ID']) if client is not None and client.is_ready() else None
        voice = []
        if guild is not None:
            for channel, is_afk, people in client.tracker.snapshot(guild):
                voice.append({'name': channel.name, 'afk': is_afk, 'people': [
                    {'name': p[0], 'voice_sec': p[1], 'estimated': p[2], 'stream_sec': p[3], 'camera_sec': p[4],
                     'streaming': p[5], 'camera': p[6], 'status': client.status.status_of(p[7])} for p in people]})
        until = muted_until(self.storage)
        dpi_status = self.dpi.status() if self.dpi is not None else {}
        return {
            'state': self.state, 'detail': self.detail, 'use_dpi': self.use_dpi,
            'latency_ms': latency, 'guild_ok': guild is not None,
            'uptime_sec': (timeutil.now() - self.started_at).total_seconds(),
            'dpi_procs': dpi_status,
            'muted_until': until,
            'presence_enabled': self.presence_enabled,
            'presence_muted_by': client.tracker.present_user(guild) if guild is not None else None,
            'online': client.status.online_summary() if guild is not None else None,
            'voice': voice,
        }


# --- console entry -------------------------------------------------------------
def main(use_dpi):
    import settings as settings_mod
    from i18n import set_lang, set_tg_lang
    saved = settings_mod.load()
    set_lang(saved.get('language', ''))
    set_tg_lang(saved.get('telegram_language', ''))
    timeutil.set_timezone(saved.get('timezone', ''))
    ensure_single_instance()
    setup_logging()
    log.info(LL('Time zone: %s (%s)', 'Saat dilimi: %s (%s)'), timeutil.zone_name(), timeutil.utc_offset_text())
    supervisor = BotSupervisor(use_dpi, exit_on_fatal=True)
    supervisor.start()
    try:
        while supervisor.thread.is_alive():
            supervisor.thread.join(0.5)
    except KeyboardInterrupt:
        print(L('Shutting down...', 'Kapatılıyor...'))
        supervisor.stop()
    log.info(LL('Bot stopped', 'Bot durdu'))
