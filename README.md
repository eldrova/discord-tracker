# Discord Tracker

A small tray app (Windows) / menu bar app (macOS) that watches **one Discord server** through **your own Discord
account** and tells you on **Telegram** who joins, leaves and moves between voice channels, who starts streaming or
turns their camera on, and who goes online, away, do-not-disturb or offline. Everything it sees is also stored in a
local SQLite database, so you can ask the Telegram bot for statistics later.

<p align="center">
  <img src="docs/screenshots/panel_dark.png" width="340" alt="Tray panel, dark theme">
  &nbsp;&nbsp;
  <img src="docs/screenshots/panel_light.png" width="340" alt="Tray panel, light theme">
</p>

> All names, channels and numbers in the screenshots are demo data.

> [!WARNING]
> **This is a self-bot.** It logs in with a normal user account's token, not with a bot account. Automating a user
> account is against [Discord's Terms of Service](https://discord.com/terms) and **the account can be banned**. Use
> it at your own risk; a secondary account is a good idea. Never share your token with anyone: whoever has it has
> full access to your account.

---

## Contents
- [Features](#features)
- [Download](#download)
- [Setup](#setup)
- [Where to get the values](#where-to-get-the-values)
- [Telegram commands](#telegram-commands)
- [DPI bypass (optional)](#dpi-bypass-optional)
- [Files and folders](#files-and-folders)
- [Good to know](#good-to-know)
- [Building from source](#building-from-source)
- [License](#license)

---

## Features

### Voice channel notifications
- **Join, leave, channel switch**, with the channel name and how many people are in it.
- **How long** someone stayed when they leave or switch ("⏰ Stayed 1 hour 5 minutes.").
- **Streaming** (Go Live) started / stopped, and **camera** on / off, each with its duration. A stream or camera that
  ends because the person disconnected is reported as such.
- **Silent channels**: any number of channels (for example the AFK room) whose activity is not announced. Moving into
  one is reported once as "went AFK"; people in them are not counted as "in voice".
- Bot accounts are ignored everywhere.

Example messages:
```text
➡️ alex joined.
🔊 Gaming 👥 3 online

↔️ sam switched channels.
🔊 Movie night 👥 2 online
⏰ Stayed 20 minutes.

🎥 alex started streaming.

⬅️ jordan went AFK.
🔊 Away room 👥 1 afk
⏰ Stayed 2 hours 10 minutes.
```

### Status notifications
- **Online, away (idle), do not disturb, offline**, with the device(s) the person is on (computer, phone, browser)
  and how long they were in their previous status:
  ```text
  🌙 alex is away.
  📱 phone · ⏰ Was online for 25 minutes.
  ```
- **Short absences are ignored**: going away or offline is held back for 5 minutes. If the person is back within
  that time, nothing is sent or recorded, as if they never left. Longer ones are sent together with the time they
  actually happened. The app's panel doesn't wait: it shows the change right away.
- **Status channel** (optional): only track members who can see one text channel you choose, instead of the whole
  server.
- Status messages can be switched off in Settings; statuses are still recorded.

### Muting
- **Mute while a user is in voice**: pick one user (for example yourself). While they are in a voice channel, no
  Telegram notifications are sent. Everything is still recorded.
- **`/mute 30m` / `2h` / `1d`** from Telegram, or the **Notifications** switch in the tray menu.
- Error alerts are never muted.

### History and statistics
- Every voice session, stream, camera session and status period is stored with its start and end time in a local
  SQLite database (`data/bot.db`), plus hourly buckets and a raw event log.
- After a restart, sessions of people who are still in voice continue instead of starting over; anything the bot could
  not see while it was off is marked as estimated.
- `/stats today|yesterday|week|month|all` shows who spent the most time in voice, streaming and on camera, and the
  busiest hours.

### Alerts
The Telegram chat also gets a message when something is wrong:
- the Discord token is invalid, or the bot crashed (it retries by itself);
- the server can't be found;
- the Discord connection has been down for more than 5 minutes, and again when it's back;
- the bot was off for a while ("🔄 Bot started again. It was off: …");
- the DPI helpers keep crashing;
- any other error that ends up in the log.

### The app
- **Tray / menu bar panel** with:
  - connection state, latency and uptime;
  - who is online, grouped by status, with Discord's own status icons (live, without the 5-minute wait);
  - who is in which voice channel, for how long, with camera and **LIVE** markers and their own timers.
- **Settings window**: every value is entered here. Saved values are shown masked and only ever replaced, never
  displayed.
- **Encrypted storage**: the values are encrypted with Windows DPAPI (tied to your Windows user) or kept in the
  macOS Keychain.
- **Two languages, chosen separately**: English and Turkish for the app (panel, settings, log) and for Telegram
  (notifications, alerts, commands). By default both follow your system language.
- **Time zone**: by default every time follows your computer's time zone. Settings can switch it to another city
  (about 40 to choose from, half-hour zones such as India included); the change applies at once and also moves the
  "busiest hours" in the statistics.
- **Light and dark theme**, following the system, with the system accent colour.
- **Start at login** is on by default and can be switched off from the menu or in Settings.
- **Single instance**: a second copy refuses to start.
- **Portable**: the whole folder can be moved. On a different computer or user it notices it, clears the stored values
  and the DPI setting, and asks again; history and logs are kept.

<p align="center">
  <img src="docs/screenshots/settings_dark.png" width="400" alt="Settings window">
</p>

<p align="center">
  <img src="docs/screenshots/timezone.png" width="400" alt="Time zone setting">
</p>

---

## Download

Get the latest zip from [**Releases**](../../releases/latest):

| System | File |
|---|---|
| Windows 10 / 11 (64-bit) | `DiscordTracker-windows-x64.zip` |
| macOS on Apple Silicon (M1 or newer) | `DiscordTracker-macos-arm64.zip` |

Intel Macs are not supported by the release build.

---

## Setup

### Windows
1. Extract the zip to a folder you own, for example `Documents\Discord Tracker`. Keep everything in the folder
   together; it also stores your data there.
2. Run `Discord Tracker.exe`. The app is not code-signed, so Windows SmartScreen may warn you: click **More info →
   Run anyway**.
3. The icon appears in the tray (check the `^` overflow area and drag it out to keep it visible). Click it to open
   the panel; right-click for the menu.

Antivirus programs sometimes flag DPI bypass tools because of what they do. The two helper programs in `dpi\` come
from the open-source projects listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

### macOS
1. Unzip and move the `Discord Tracker` folder where you want to keep it (for example your home folder). The app and
   its `dpi` folder must stay side by side.
2. The app is not signed or notarized by Apple, so macOS blocks it at first. Open **Terminal** and run this once
   (adjust the path to where you put the folder):
   ```bash
   xattr -cr ~/"Discord Tracker"
   ```
3. Open `Discord Tracker.app`. It has no Dock icon; it lives in the menu bar:

   <img src="docs/screenshots/mac_icon.png" height="33" alt="Menu bar icon">

   Clicking the icon opens the menu; choose **Open panel** for the panel.
4. The first time it saves or reads your settings, macOS asks to allow Keychain access. Choose **Always Allow**.

### First start (both systems)
1. You are asked whether you want to use DPI. Say **No** unless Discord is blocked where you live (see
   [DPI bypass](#dpi-bypass-optional)).
2. The Settings window opens. Fill in the values and press **Save**. The bot connects; the dot in the icon turns
   green.

The icon dot means: 🟢 connected, 🟡 starting or reconnecting, 🔴 error (open the panel or the log to see why).

---

## Where to get the values

| Setting | Required | How to get it |
|---|---|---|
| **Discord token** | yes | Your own account's self-bot token. Search the web for *"how to get your Discord self-bot token"*; there are many up-to-date guides. You can also ask an AI assistant (ChatGPT, Claude, Gemini, ...) for the steps; ask only for the steps and never paste your token into the chat. Keep it secret. Changing your password invalidates it. |
| **Telegram bot token** | yes | Open Telegram, talk to [@BotFather](https://t.me/BotFather), send `/newbot` and follow the steps. It gives you the token. |
| **Telegram chat ID** | yes | Where the messages go. For a private chat with your bot: send your bot any message, then get your user ID from a bot such as [@userinfobot](https://t.me/userinfobot); your private chat ID is that number. For a group, add the bot to the group and search the web for *"get Telegram group chat ID"*. |
| **Server ID** | yes | In Discord: **User Settings → Advanced → Developer Mode** on. Then right-click the server icon → **Copy Server ID**. |
| **Silent channels** | no | Right-click a voice channel → **Copy Channel ID**. Add as many as you like with **+ Add channel**. |
| **Status channel ID** | no | Right-click a text channel → **Copy Channel ID**. Only members who can see that channel are tracked for statuses. Empty = whole server. |
| **Mute while in voice → User** | no | A username, display name or user ID (right-click the user → **Copy User ID**). |

Use one Telegram bot token per running copy: two copies polling the same bot (for example on a PC and a Mac at the
same time) get in each other's way. Create a second bot for the second machine.

---

## Telegram commands

| Command | Turkish alias | What it does |
|---|---|---|
| `/who` | `/kim` | Who is in voice right now, and for how long |
| `/stats [today\|yesterday\|week\|month\|all]` | `/istatistik` | Longest in voice / streaming / on camera, busiest hours |
| `/mute 30m` · `2h` · `1d` | `/sessiz` | Turn notifications off for a while (recording continues) |
| `/mute off` | `/sessiz kapat` | Turn notifications back on |
| `/status` | `/durum` | Bot, Discord, DPI and database status |
| `/help` | `/yardim` | Command list |

The bot only answers in the chat set as **Telegram chat ID**.

---

## DPI bypass (optional)

In some countries (for example Turkey) Discord is blocked by deep packet inspection. With **Use DPI** switched on,
only this app's Discord connection goes through a local bypass; the rest of your computer is not affected and
nothing system-wide (DNS, proxy settings) is changed.

- On first use it **searches for a setting that works on your internet line**, trying the strategies in
  `dpi/strategies.txt` one by one until one reaches Discord. That usually takes seconds, sometimes a few minutes.
  **Settings → DPI → Find** searches again (for example after changing ISP).
- It runs two small helper programs, `dt-ciadpi` ([ByeDPI](https://github.com/hufrea/byedpi)) and `dt-sing-box`
  ([sing-box](https://github.com/SagerNet/sing-box)), on local ports 8858/8859. A watchdog restarts them if they
  exit. They are named with a `dt-` prefix so other tools that kill `ciadpi` / `sing-box` by name (such as DPIscord's
  launcher on Windows) leave them alone.
- The strategy list and the setup are adapted from [DPIscord](https://github.com/alimali54/DPIscord). Thanks!

<p align="center">
  <img src="docs/screenshots/dpi_ask.png" width="420" alt="First-run DPI question">
  &nbsp;
  <img src="docs/screenshots/dpi_search.png" width="420" alt="Searching for a DPI setting">
</p>

---

## Files and folders

Everything stays inside the app folder:

```text
Discord Tracker/
├── Discord Tracker.exe / Discord Tracker.app
├── data/
│   ├── settings.json    switches, languages, DPI strategy
│   ├── secrets.bin      your tokens and IDs, encrypted (macOS: only a marker, the values are in the Keychain)
│   └── bot.db           history (SQLite)
├── logs/bot.log         log file (Open logs in the menu)
└── dpi/                 DPI helpers, their config and the strategy list
```

To uninstall:
1. Switch off **Start at login** (or **Start with Windows**).
2. Quit the app.
3. Delete the folder.
4. On macOS, also delete the `Discord Tracker` item in **Keychain Access**.

---

## Good to know
- **Time zone:** times in notifications, statistics and the log follow the **Time zone** setting (your computer's
  zone unless you change it). The database itself always stores them in one fixed zone, so changing the setting
  never mixes up history.
- **Privacy:** the app records other members' voice activity and statuses, which any member of the server can see in
  Discord anyway. The database never leaves your computer. Be fair with what you do with it.
- **One server** per running copy.
- The tray panel and the Telegram chat show the same data; the bot keeps working with the panel closed.
- Logs never contain your token.

---

## Building from source

Python **3.9** is required (the pinned `discord.py 1.7.3` / `aiohttp 3.7` don't support newer versions). On macOS
use a Python whose Tk is 8.6 or newer (not Apple's `/usr/bin/python3`).

```bash
python3.9 -m venv .venv
.venv/bin/pip install -r requirements.txt          # Windows: .venv\Scripts\pip install -r requirements.txt
.venv/bin/python src/tray.py                       # the tray / menu bar app
```

- `src/bot.py` and `src/bot_dpi.py` run the same core in a console, without the tray (values from Settings are
  used).
- `src/tray.py --demo dark|light [--settings] [--dpi ask|search] --lang en|tr` shows the windows with demo data.
- Release zips: `scripts\build_windows.bat` and `scripts/build_mac.sh`. Both need the DPI helpers in `dpi/`
  (`dt-ciadpi(.exe)`, `dt-sing-box(.exe)`); copy them from a release zip.

---

## License

The code in this repository is [MIT](LICENSE) licensed. The DPI helper programs and the strategy list shipped in the
release zips have their own terms; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
