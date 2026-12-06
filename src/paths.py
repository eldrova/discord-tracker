"""One place that decides where data/, logs/ and dpi/ live (the "base" folder).

Layout since 2026-12-03:
    D:\\Projects\\discord-bot\\                 <- base: DiscordTakip.exe, _internal\\, data\\, logs\\,
                                               dpi\\ (dt-ciadpi.exe, dt-sing-box.exe, sing-box.json, strategies.txt)
    D:\\Projects\\discord-bot-legacy-scripts\\  <- source, .venv, bats, build.bat (builds into its own dist\\)

The base folder is portable: copy it anywhere (another PC too) and the exe finds everything next to itself.
The base is the first folder that holds dpi\\sing-box.json (else data\\), checked in:
- exe:    the exe's folder, then its parent. __file__ points inside _internal and autostart launches
          with CWD = System32, so neither can be trusted.
- source: this file's folder, its parent, then the sibling "discord-bot" folder, so the console bats in
          discord-bot-legacy-scripts share the exe's DB, settings, secrets and DPI files.
Never use a PyInstaller dist folder as the base: COLLECT deletes it on every rebuild, data\\ included.
"""
import os
import sys

FROZEN = getattr(sys, 'frozen', False)
BASE_FOLDER_NAME = 'discord-bot'


def _base_dir():
    here = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
    if FROZEN and sys.platform == 'darwin':
        # macOS: the executable sits in DiscordTakip.app/Contents/MacOS; data/, logs/ and dpi/ live next to the
        # .app, never inside it (a rebuild replaces the whole bundle).
        app = here
        while app != os.path.dirname(app) and not app.endswith('.app'):
            app = os.path.dirname(app)
        if app.endswith('.app'):
            here = os.path.dirname(app)
    candidates = [here, os.path.dirname(here)]
    if not FROZEN:
        candidates.append(os.path.join(os.path.dirname(here), BASE_FOLDER_NAME))
    for marker in (os.path.join('dpi', 'sing-box.json'), 'data'):
        for candidate in candidates:
            if os.path.exists(os.path.join(candidate, marker)):
                return candidate
    return here


BASE_DIR = _base_dir()
ENV_PATH = os.path.join(BASE_DIR, '.env')              # legacy, imported once if present (see app.load_config)
DATA_DIR = os.path.join(BASE_DIR, 'data')
DB_PATH = os.path.join(DATA_DIR, 'bot.db')
LOG_DIR = os.path.join(BASE_DIR, 'logs')
LOG_FILE = os.path.join(LOG_DIR, 'bot.log')
SETTINGS_PATH = os.path.join(DATA_DIR, 'settings.json')
SECRETS_PATH = os.path.join(DATA_DIR, 'secrets.bin')   # DPAPI-encrypted, see secrets_store.py
DPI_DIR = os.path.join(BASE_DIR, 'dpi')
SINGBOX_CONFIG = os.path.join(DPI_DIR, 'sing-box.json')
STRATEGIES_PATH = os.path.join(DPI_DIR, 'strategies.txt')
