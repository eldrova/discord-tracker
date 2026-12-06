"""macOS counterparts of the Windows-only pieces (imported only when sys.platform == 'darwin').

Windows                         macOS (here)
- registry theme / accent       `defaults read -g` (AppleInterfaceStyle, AppleAccentColor)
- SPI_GETWORKAREA               NSScreen.visibleFrame (below the menu bar, above the Dock)
- MessageBoxW                   osascript "display alert"
- os.startfile                  `open`
- GetUserDefaultUILanguage      AppleLanguages (first entry)
- HKCU Run key                  ~/Library/LaunchAgents/<label>.plist (RunAtLoad)
- MachineGuid + user SID        IOPlatformUUID + uid
- named mutex                   fcntl.flock on data/.instance.lock
- DPAPI                         login Keychain (keyring), see secrets_store
"""
import fcntl
import hashlib
import os
import plistlib
import subprocess
import sys

from paths import DATA_DIR, FROZEN

LAUNCH_AGENT_LABEL = 'com.discordtakip.tray'   # internal id (old name), kept for existing autostart entries
LAUNCH_AGENT_PATH = os.path.expanduser(f'~/Library/LaunchAgents/{LAUNCH_AGENT_LABEL}.plist')


def _defaults_global(key):
    try:
        out = subprocess.run(['defaults', 'read', '-g', key], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


# --- look ------------------------------------------------------------------------------
def apps_light_theme():
    return _defaults_global('AppleInterfaceStyle') != 'Dark'


# System accent colours (light, dark); AppleAccentColor is missing for the default (blue / multicolour).
_ACCENTS = {
    '-1': ('#8E8E93', '#98989D'),   # graphite
    '0': ('#FF3B30', '#FF453A'),    # red
    '1': ('#FF9500', '#FF9F0A'),    # orange
    '2': ('#FFCC00', '#FFD60A'),    # yellow
    '3': ('#28CD41', '#32D74B'),    # green
    '4': ('#007AFF', '#0A84FF'),    # blue
    '5': ('#AF52DE', '#BF5AF2'),    # purple
    '6': ('#FF2D55', '#FF375F'),    # pink
}


def accent_color(light):
    pair = _ACCENTS.get(_defaults_global('AppleAccentColor') or '4', _ACCENTS['4'])
    return pair[0] if light else pair[1]


def work_area():
    """(left, top, right, bottom) of the main screen minus menu bar and Dock, in Tk's top-left coordinates."""
    try:
        from AppKit import NSScreen
        screen = NSScreen.mainScreen()
        full, vis = screen.frame(), screen.visibleFrame()
        height = full.size.height
        left = int(vis.origin.x)
        top = int(height - (vis.origin.y + vis.size.height))
        return left, top, left + int(vis.size.width), int(height - vis.origin.y)
    except Exception:
        return 0, 25, 1440, 900


def activate():
    """Bring this (Dock-less) app to the front so its window gets focus."""
    try:
        from AppKit import NSApplication
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    except Exception:
        pass


def message_box(text, title, error=False):
    script = ['-e', 'on run argv',
              '-e', 'display alert (item 1 of argv) message (item 2 of argv)' + (' as critical' if error else ''),
              '-e', 'end run']
    try:
        subprocess.run(['osascript', *script, title, text], capture_output=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        pass


def open_path(path):
    subprocess.Popen(['open', path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --- language ------------------------------------------------------------------------------
def ui_language_is_turkish():
    """First entry of the macOS preferred languages, e.g. ("en-TR", "tr-TR") -> English."""
    raw = _defaults_global('AppleLanguages') or ''
    first = raw.strip('()\n ').split(',')[0].strip().strip('"').lower()
    return first.startswith('tr')


# --- autostart: LaunchAgent --------------------------------------------------------------------
def autostart_command():
    """Only the built app registers itself; running from source has nothing stable to point at."""
    return os.path.abspath(sys.executable) if FROZEN else None


def _agent_program():
    try:
        with open(LAUNCH_AGENT_PATH, 'rb') as f:
            args = plistlib.load(f).get('ProgramArguments') or []
        return args[0] if args else None
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None


def autostart_enabled():
    return _agent_program() is not None


def set_autostart(enabled):
    """Write or remove the LaunchAgent. launchd reads it at the next login (nothing is started now)."""
    if enabled:
        command = autostart_command()
        if command is None:
            from i18n import L
            raise RuntimeError(L('Start at login can only be set in the app version.',
                                 'Girişte başlatma sadece uygulama sürümünde ayarlanabilir.'))
        os.makedirs(os.path.dirname(LAUNCH_AGENT_PATH), exist_ok=True)
        plist = {'Label': LAUNCH_AGENT_LABEL, 'ProgramArguments': [command], 'RunAtLoad': True,
                 'ProcessType': 'Interactive', 'LimitLoadToSessionType': 'Aqua'}
        tmp = LAUNCH_AGENT_PATH + '.tmp'
        with open(tmp, 'wb') as f:
            plistlib.dump(plist, f)
        os.replace(tmp, LAUNCH_AGENT_PATH)
    else:
        try:
            os.remove(LAUNCH_AGENT_PATH)
        except FileNotFoundError:
            pass


def repair_autostart():
    """If autostart is on but points at another app path (the app was moved), rewrite it. True if changed."""
    command = autostart_command()
    current = _agent_program()
    if command is None or current is None or current == command:
        return False
    set_autostart(True)
    return True


# --- same Mac? ------------------------------------------------------------------------------
def this_machine_id():
    """Short hash of this Mac (IOPlatformUUID) + user (uid); None if the UUID can't be read."""
    try:
        out = subprocess.run(['ioreg', '-rd1', '-c', 'IOPlatformExpertDevice'], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    uuid = next((line.split('=')[-1].strip().strip('"') for line in out.splitlines()
                 if 'IOPlatformUUID' in line), '')
    if not uuid:
        return None
    return hashlib.sha256(f'{uuid}|{os.getuid()}'.encode('utf-8')).hexdigest()[:16]


# --- single instance ------------------------------------------------------------------------------
_lock_file = None


def acquire_single_instance():
    """True if this is the only running copy. The lock goes away with the process, however it ends."""
    global _lock_file
    if _lock_file is not None:
        return True
    os.makedirs(DATA_DIR, exist_ok=True)
    f = open(os.path.join(DATA_DIR, '.instance.lock'), 'w')
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _lock_file = f
    return True
