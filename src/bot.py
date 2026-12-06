"""Console entry point without DPI bypass (direct connection to Discord).

Discord is blocked in Turkey, so on this PC use bot_dpi.py / start_dpi.bat or the
tray app instead. All logic lives in app.py, tracker.py, storage.py,
tg_commands.py, alerts.py and dpi.py.
"""
from app import main

if __name__ == '__main__':
    main(use_dpi=False)
