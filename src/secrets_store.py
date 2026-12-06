"""Connection settings (tokens and IDs), encrypted with Windows DPAPI in data/secrets.bin.

DPAPI ties the file to this Windows user on this PC: another user or another machine
can't decrypt it (moving PCs means entering the values again). Values are never
logged; the tray settings window only learns which keys are set, never their values
unless it is saving new ones.

macOS: the values live in the user's login Keychain (service "Discord Tracker", "DiscordTakip"
before 2026-12-06: read and moved once); data/secrets.bin only holds a
marker, so exists() and deleting the file keep working the same way. An unsigned app may be asked once per
rebuild to allow Keychain access.
"""
import ctypes
import json
import os
import sys

from paths import SECRETS_PATH

MAC = sys.platform == 'darwin'
if not MAC:
    from ctypes import wintypes

KEYS = ('DISCORD_TOKEN', 'TELEGRAM_TOKEN', 'TELEGRAM_CHAT_ID', 'DISCORD_GUILD_ID', 'BANNED_CHANNEL_ID',
        'PRESENCE_MUTE_USER', 'STATUS_CHANNEL_ID')
# BANNED_CHANNEL_ID holds one or more channel IDs separated by commas.
# STATUS_CHANNEL_ID: statuses are tracked only for members who can see this text channel ('' / 0 = whole server).

_ENTROPY = b'DiscordTakip/secrets/v1'   # never change: existing secrets.bin files are encrypted with it
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


if not MAC:
    class _Blob(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _crypt(fn_name, data):
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    fn = getattr(crypt32, fn_name)
    fn.restype = wintypes.BOOL
    blob_in, _keep = _blob(data)
    entropy, _keep2 = _blob(_ENTROPY)
    out = _Blob()
    if fn_name == 'CryptProtectData':
        ok = fn(ctypes.byref(blob_in), 'DiscordTakip', ctypes.byref(entropy), None, None,
                _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    else:
        ok = fn(ctypes.byref(blob_in), None, ctypes.byref(entropy), None, None,
                _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise OSError(ctypes.get_last_error(), f'{fn_name} başarısız')
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


_KEYCHAIN_SERVICE = 'Discord Tracker'
_KEYCHAIN_OLD_SERVICE = 'DiscordTakip'   # name before 2026-12-06: read once, moved to the new name
_KEYCHAIN_ACCOUNT = 'secrets'
_KEYCHAIN_MARKER = b'keychain:v1\n'


def _keychain():
    """The macOS backend itself: keyring's automatic choice needs entry-point metadata a frozen app may lack."""
    from keyring.backends.macOS import Keyring
    return Keyring()


def protect(data: bytes) -> bytes:
    if MAC:
        try:
            _keychain().set_password(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT, data.decode('utf-8'))
        except Exception as e:                  # locked / denied Keychain
            raise OSError(0, f'Keychain: {e}')
        return _KEYCHAIN_MARKER
    return _crypt('CryptProtectData', data)


def unprotect(data: bytes) -> bytes:
    if MAC:
        if data != _KEYCHAIN_MARKER:
            raise OSError(0, 'secrets.bin is not a Keychain marker (made on Windows?)')
        try:
            kc = _keychain()
            value = kc.get_password(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT)
            if value is None:                   # saved by an older version under the old service name
                value = kc.get_password(_KEYCHAIN_OLD_SERVICE, _KEYCHAIN_ACCOUNT)
                if value is not None:
                    kc.set_password(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT, value)
                    try:
                        kc.delete_password(_KEYCHAIN_OLD_SERVICE, _KEYCHAIN_ACCOUNT)
                    except Exception:
                        pass                    # the copy under the new name is what counts
        except Exception as e:                  # keyring errors: locked / denied Keychain
            raise OSError(0, f'Keychain: {e}')
        if value is None:
            raise OSError(0, 'Keychain item not found')
        return value.encode('utf-8')
    return _crypt('CryptUnprotectData', data)


def exists():
    return os.path.exists(SECRETS_PATH)


def load():
    """{key: value} of the stored settings; {} if there is no store. Raises OSError if it can't be decrypted."""
    if not exists():
        return {}
    with open(SECRETS_PATH, 'rb') as f:
        data = json.loads(unprotect(f.read()).decode('utf-8'))
    return {k: str(v) for k, v in data.items() if k in KEYS and str(v).strip()}


def saved_keys():
    """Which keys have a value (for the masked display); never the values themselves."""
    try:
        return set(load())
    except (OSError, ValueError):
        return set()


def save(values):
    clean = {k: str(values[k]).strip() for k in KEYS if str(values.get(k, '')).strip()}
    os.makedirs(os.path.dirname(SECRETS_PATH), exist_ok=True)
    tmp = SECRETS_PATH + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(protect(json.dumps(clean).encode('utf-8')))
    os.replace(tmp, SECRETS_PATH)
