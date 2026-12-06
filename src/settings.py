"""Small persistent tray settings (data/settings.json), the Windows autostart entry and the
"is this still the same PC" check.

Autostart uses the per-user Run key (HKCU\\...\\Run), which needs no admin rights
and is removed again by switching the menu item off.

The bot folder is portable. settings.json remembers which PC + Windows user it belongs to
(machine_id); when the folder is opened somewhere else, prepare_for_this_pc() resets what
belongs to the old PC: the encrypted keys (DPAPI can't read them there anyway), the DPI
strategy (depends on the ISP) and the autostart/presence switches. bot.db and logs stay.
"""
import ctypes
import hashlib
import json
import logging
import os
import sys

MAC = sys.platform == 'darwin'
if not MAC:
    import winreg
    from ctypes import wintypes

from i18n import LL, L
from paths import FROZEN, SETTINGS_PATH

DEFAULTS = {
    'dpi_enabled': False,
    'dpi_strategy': '',               # ciadpi arguments, found by dpi_finder on each PC
    'dpi_setup_done': False,          # the first-run "DPI kullanmak istiyor musun?" was answered
    'presence_mute_enabled': False,   # no Telegram notifications while PRESENCE_MUTE_USER is in voice
    'status_notify_enabled': True,    # Telegram messages for Discord status changes (always recorded)
    'autostart_initialized': False,   # autostart defaults to on, applied once on the exe's first run
    'language': '',                   # app (tray, log): '' = follow the Windows display language, 'en' / 'tr'
    'telegram_language': '',          # Telegram texts: '' = same as the app language, 'en' / 'tr'
    'timezone': '',                   # shown times: '' = the computer's time zone, else an IANA name (timeutil)
    'machine_id': '',                 # PC + Windows user these settings were made on
}

RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
RUN_NAME = 'DiscordTakip'   # internal id (old name), kept so existing autostart entries keep working


def load():
    try:
        with open(SETTINGS_PATH, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    return {**DEFAULTS, **{k: v for k, v in data.items() if k in DEFAULTS}}


def save(settings):
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    tmp = SETTINGS_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(settings, f, indent=2)
    os.replace(tmp, SETTINGS_PATH)


def autostart_command():
    """Only the frozen exe registers itself; running from source has nothing stable to point at."""
    return f'"{os.path.abspath(sys.executable)}"' if FROZEN else None


def autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_NAME)
        return bool(value)
    except OSError:
        return False


def repair_autostart():
    """If autostart is on but points at another exe path (the exe was moved), rewrite it. True if changed."""
    command = autostart_command()
    if command is None or not autostart_enabled():
        return False
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        current, _ = winreg.QueryValueEx(key, RUN_NAME)
    if os.path.normcase(current) == os.path.normcase(command):
        return False
    set_autostart(True)
    return True


def set_autostart(enabled):
    command = autostart_command()
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            if command is None:
                raise RuntimeError(L('Start with Windows can only be set in the exe version.',
                                   'Windows ile başlatma sadece exe sürümünde ayarlanabilir.'))
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass


# --- same PC? ---------------------------------------------------------------------
def _user_sid():
    adv = ctypes.WinDLL('advapi32', use_last_error=True)
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):   # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))                    # TokenUser
        buf = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        text = wintypes.LPWSTR()
        if not adv.ConvertSidToStringSidW(psid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        value = text.value
        k32.LocalFree(text)
        return value
    finally:
        k32.CloseHandle(token)


def this_machine_id():
    """Short hash of this Windows installation (MachineGuid) + Windows user (SID); no raw IDs are stored.
    None if either can't be read: a guessed fallback would hash differently on the same PC and wipe its keys."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography', 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            guid = winreg.QueryValueEx(key, 'MachineGuid')[0]
        user = _user_sid()
    except OSError:
        return None
    if not guid or not user:
        return None
    return hashlib.sha256(f'{guid}|{user}'.encode('utf-8')).hexdigest()[:16]


def prepare_for_this_pc():
    """Load the settings and make them fit this PC. Returns (settings, new_pc).

    - same machine_id: nothing changes.
    - no machine_id yet (settings from before this check) and the keys decrypt: this is the PC they
      were made on, so keep everything and only record the id (a DPI already in use keeps its strategy).
    - otherwise (another PC / Windows user, or a fresh copy): delete the keys, reset the DPI and the
      autostart/presence switches, so the first-run questions come up again. bot.db is kept.
    """
    import secrets_store
    log = logging.getLogger('settings')
    settings = load()
    mid = this_machine_id()
    if mid is None:
        log.warning(LL('Machine ID could not be read; the new-PC check was skipped this time',
                       'Bilgisayar kimliği okunamadı; yeni bilgisayar kontrolü bu açılışta atlandı'))
        return settings, False
    if settings['machine_id'] == mid:
        return settings, False
    if not settings['machine_id'] and _keys_readable(secrets_store):
        settings['machine_id'] = mid
        if settings['dpi_enabled'] and not settings['dpi_strategy']:
            from dpi import DEFAULT_STRATEGY
            settings['dpi_strategy'] = DEFAULT_STRATEGY   # the strategy this PC has been running with
        settings['dpi_setup_done'] = True
        save(settings)
        log.info(LL('Settings tied to this PC (existing install)', 'Ayarlar bu bilgisayara bağlandı (mevcut kurulum)'))
        return settings, False
    if secrets_store.exists():
        os.remove(secrets_store.SECRETS_PATH)
    settings.update(machine_id=mid, dpi_enabled=False, dpi_strategy='', dpi_setup_done=False,
                    autostart_initialized=False, presence_mute_enabled=False)
    save(settings)
    log.warning(LL('New PC or Windows user: connection settings and the DPI setting were reset',
                    'Yeni bilgisayar ya da Windows kullanıcısı: bağlantı bilgileri ve DPI ayarı sıfırlandı'))
    return settings, True


# macOS: LaunchAgent autostart and IOPlatformUUID machine id instead of the registry (see macos.py).
if MAC:
    from macos import (autostart_command, autostart_enabled, repair_autostart,  # noqa: F811
                       set_autostart, this_machine_id)


def _keys_readable(secrets_store):
    try:
        return bool(secrets_store.load())
    except (OSError, ValueError):
        return False
