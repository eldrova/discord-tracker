"""Console entry point with the DPI bypass scoped to this bot only (see dpi.py).

Starts its own ciadpi + sing-box on 8858/8859 (DPIscord's 8848/8849 are left alone)
and points discord.py at that proxy. Telegram and the rest of the system keep
connecting directly. The tray app (tray.py, the "Discord Tracker" app) runs the same core.
"""
from app import main

if __name__ == '__main__':
    main(use_dpi=True)
