"""Discord Tracker: tray app around the bot (pystray + a small tkinter flyout panel).

Threads: Tk on the main thread (hidden root, drains a queue), pystray on its own
thread, the bot core in BotSupervisor's thread. Only the tray icon shows; the
panel is a borderless topmost window above the tray and never gets a taskbar
button.

Demo mode for visual checks without Discord: tray.py --demo dark|light [--many] [--screenshot out.png]
"""
import argparse
import ctypes
import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont

from PIL import Image, ImageDraw, ImageTk

MAC = sys.platform == 'darwin'
if MAC:
    import macos
else:
    import winreg
    from ctypes import wintypes

import i18n
import timeutil
from i18n import LL, L



def app_name():
    return 'Discord Tracker'          # one name in every language (owner, 2026-12-06)


# --- Windows helpers -------------------------------------------------------------
def set_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _reg_dword(path, name, default):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return default


_PERSONALIZE = r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'


def apps_light_theme():
    return bool(_reg_dword(_PERSONALIZE, 'AppsUseLightTheme', 1))


def taskbar_light_theme():
    return bool(_reg_dword(_PERSONALIZE, 'SystemUsesLightTheme', 0))


def accent_color(light):
    """Windows accent as used by Win11 controls: 'Dark 1' on light theme, 'Light 2' on dark theme."""
    palette = _reg_dword(r'Software\Microsoft\Windows\CurrentVersion\Explorer\Accent', 'AccentPalette', None)
    if isinstance(palette, bytes) and len(palette) >= 32:
        i = 4 if light else 1
        r, g, b = palette[i * 4], palette[i * 4 + 1], palette[i * 4 + 2]
        return f'#{r:02X}{g:02X}{b:02X}'
    return '#005FB8' if light else '#4CC2FF'


def work_area():
    rect = wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)   # SPI_GETWORKAREA
    return rect.left, rect.top, rect.right, rect.bottom


def style_popup(hwnd, border_hex):
    """Win11 rounded corners, hairline border and drop shadow on a borderless window."""
    dwm = ctypes.windll.dwmapi
    corner = ctypes.c_int(2)                                    # DWMWCP_ROUND
    dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), 4)
    r, g, b = int(border_hex[1:3], 16), int(border_hex[3:5], 16), int(border_hex[5:7], 16)
    color = ctypes.c_uint(r | (g << 8) | (b << 16))             # COLORREF
    dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(color), 4)
    user32 = ctypes.windll.user32
    get_cls = user32.GetClassLongPtrW
    set_cls = user32.SetClassLongPtrW
    get_cls.restype = set_cls.restype = ctypes.c_size_t
    get_cls.argtypes = [wintypes.HWND, ctypes.c_int]
    set_cls.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_size_t]
    style = get_cls(hwnd, -26)                                  # GCL_STYLE
    set_cls(hwnd, -26, style | 0x00020000)                      # CS_DROPSHADOW


def message_box(text, error=False):
    ctypes.windll.user32.MessageBoxW(None, text, app_name(), 0x10 if error else 0x40)


def open_path(path):
    os.startfile(path)


def autostart_label():
    return L('Start at login', 'Girişte başlat') if MAC else L('Start with Windows', 'Windows ile başlat')


# --- macOS: same names, Mac implementations (see macos.py) ------------------------------
if MAC:
    def set_dpi_awareness():
        pass

    apps_light_theme = macos.apps_light_theme
    taskbar_light_theme = macos.apps_light_theme       # the menu bar follows light / dark mode
    accent_color = macos.accent_color
    work_area = macos.work_area
    open_path = macos.open_path

    def message_box(text, error=False):
        macos.message_box(text, app_name(), error)


def _ui_scale(root):
    """Windows: 1.0 at 96 dpi. macOS works in points (Tk reports 72 dpi there), so always 1.0."""
    return 1.0 if MAC else root.winfo_fpixels('1i') / 96.0


class _MacFamily(str):
    """A font family picked on macOS; bold=True where Windows would use a Semibold family."""
    bold = False


class _MacFont(tkfont.Font):
    """Tk on macOS draws point sizes at 72 dpi while the sizes here are Windows (96 dpi) points: scale by 4/3."""

    def __init__(self, root=None, font=None, name=None, exists=False, **options):
        if options.get('size', 0) > 0:
            options['size'] = round(options['size'] * 4 / 3)
        family = options.get('family')
        if getattr(family, 'bold', False):
            options['weight'] = 'bold'
        if family is not None:
            options['family'] = str(family)
        super().__init__(root, font, name, exists, **options)


Font = _MacFont if MAC else tkfont.Font


# --- theme -----------------------------------------------------------------------
THEMES = {
    'dark': dict(bg='#242424', text='#FFFFFF', text2='#C5C5C5', text3='#9B9B9B', divider='#383838',
                 hover='#2E2E2E', press='#2A2A2A', border='#3F3F3F', knob_on='#000000',
                 off_line='#C5C5C5', critical='#FF99A4', success='#6CCB5F', caution='#FCE100', neutral='#9B9B9B'),
    'light': dict(bg='#F3F3F3', text='#1A1A1A', text2='#5D5D5D', text3='#8B8B8B', divider='#E1E1E1',
                  hover='#EAEAEA', press='#E3E3E3', border='#D4D4D4', knob_on='#FFFFFF',
                  off_line='#5D5D5D', critical='#C42B1C', success='#0F7B0F', caution='#9D5D00', neutral='#8B8B8B'),
}

STATE_DOT = {'connected': 'success', 'starting': 'caution', 'reconnecting': 'caution', 'waiting': 'caution',
             'error': 'critical', 'stopped': 'neutral'}
def state_text(state):
    return {'starting': L('Starting…', 'Başlatılıyor…'), 'reconnecting': L('Reconnecting…', 'Yeniden bağlanıyor…'),
            'waiting': L('Waiting', 'Bekliyor'), 'error': L('Error', 'Hata'), 'stopped': L('Stopped', 'Durduruldu'),
            'connected': L('Connected', 'Bağlı')}.get(state, state)


def _pick_font(root, *families):
    available = set(tkfont.families(root))
    for f in families:
        if f in available:
            return f
    if MAC:
        if families and families[-1] == '':      # icon font: none on macOS, callers fall back to text glyphs
            return ''
        family = _MacFamily('.AppleSystemUIFont')
        family.bold = any('Semib' in f for f in families)
        return family
    return 'Segoe UI'


# --- anti-aliased bitmaps (Tk canvas has no AA) -------------------------------------
def _toggle_bitmap(on, theme, accent, scale):
    w, h, ss = round(40 * scale), round(20 * scale), 4
    img = Image.new('RGBA', (w * ss, h * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    W, H = w * ss, h * ss
    if on:
        d.rounded_rectangle((0, 0, W - 1, H - 1), radius=H / 2, fill=accent)
        r = 6 * scale * ss
        cx, cy = W - H / 2, H / 2
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=theme['knob_on'])
    else:
        lw = max(ss, round(1 * scale * ss))
        d.rounded_rectangle((0, 0, W - 1, H - 1), radius=H / 2, outline=theme['off_line'], width=lw)
        r = 6 * scale * ss
        cx, cy = H / 2, H / 2
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=theme['off_line'])
    return ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS))


def _dot_bitmap(color, scale, size=8):
    s, ss = round(size * scale), 4
    img = Image.new('RGBA', (s * ss, s * ss), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((0, 0, s * ss - 1, s * ss - 1), fill=color)
    return ImageTk.PhotoImage(img.resize((s, s), Image.LANCZOS))


# Discord's status indicator shapes (the client's svg-mask-status-* masks on a unit square) and colours.
DISCORD_STATUS = {
    'online': '#23A55A',     # full circle
    'idle': '#F0B232',       # circle minus a circle at (0.25, 0.25) r 0.375: crescent moon
    'dnd': '#F23F43',        # circle minus a rounded bar x 0.125..0.875, y 0.375..0.625
    'offline': '#80848E',    # ring: circle minus a circle r 0.25
}


def _status_bitmap(status, scale, size=10):
    s, ss = round(size * scale), 8
    S = s * ss
    mask = Image.new('L', (S, S), 0)
    d = ImageDraw.Draw(mask)
    d.ellipse((0, 0, S - 1, S - 1), fill=255)
    if status == 'idle':
        c, r = 0.25 * S, 0.375 * S
        d.ellipse((c - r, c - r, c + r, c + r), fill=0)
    elif status == 'dnd':
        d.rounded_rectangle((0.125 * S, 0.375 * S, 0.875 * S, 0.625 * S), radius=0.125 * S, fill=0)
    elif status == 'offline':
        d.ellipse((0.25 * S, 0.25 * S, 0.75 * S, 0.75 * S), fill=0)
    img = Image.new('RGBA', (S, S), DISCORD_STATUS[status])
    img.putalpha(mask)
    return ImageTk.PhotoImage(img.resize((s, s), Image.LANCZOS))


def _live_bitmap(scale):
    """Discord's red LIVE pill (status-danger #DA373C, white bold caps, fully rounded)."""
    from PIL import ImageFont
    ss = 4
    h = round(16 * scale)
    font = None
    for name in ('segoeuib.ttf', '/System/Library/Fonts/Supplemental/Arial Bold.ttf'):   # Windows, macOS
        try:
            font = ImageFont.truetype(name, round(11 * scale * ss))
            break
        except OSError:
            pass
    font = font or ImageFont.load_default()
    box = font.getbbox('LIVE')
    tw, th = box[2] - box[0], box[3] - box[1]
    H, pad = h * ss, round(6 * scale * ss)
    W = tw + 2 * pad
    img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, W - 1, H - 1), radius=H / 2, fill='#DA373C')
    d.text(((W - tw) / 2 - box[0], (H - th) / 2 - box[1]), 'LIVE', font=font, fill='#FFFFFF')
    return ImageTk.PhotoImage(img.resize((round(W / ss), h), Image.LANCZOS))


def _camera_bitmap(color, scale, size=16):
    """Discord's video icon (24-unit viewBox: rounded body 2..18 x 5..19, lens wedge out to x 22)."""
    s, ss = round(size * scale), 8
    k = s * ss / 24
    img = Image.new('RGBA', (s * ss, s * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2 * k, 5 * k, 18 * k, 19 * k), radius=2 * k, fill=color)
    d.polygon([(p[0] * k, p[1] * k) for p in ((17, 9.4), (20.55, 8.1), (21.5, 8.15), (22, 9), (22, 15),
                                              (21.5, 15.85), (20.55, 15.9), (17, 14.6))], fill=color)
    return ImageTk.PhotoImage(img.resize((s, s), Image.LANCZOS))


# --- panel -----------------------------------------------------------------------
class Panel:
    WIDTH = 340
    PAD = 16
    MAX_PEOPLE = 12

    def __init__(self, root, actions, theme_override=None):
        self.root = root
        self.actions = actions                    # dict: dpi, notify, logs, restart, quit
        self.theme_override = theme_override
        self.scale = _ui_scale(root)
        self.win = None
        self.visible = False
        self.hidden_at = 0.0
        self.status = {}
        self._voice_sig = None
        family = _pick_font(root, 'Segoe UI Variable Text', 'Segoe UI')
        title_family = _pick_font(root, 'Segoe UI Variable Display Semib', 'Segoe UI Semibold', 'Segoe UI')
        self.f_title = Font(root, family=title_family, size=11)
        self.f_body = Font(root, family=family, size=10)
        self.f_small = Font(root, family=family, size=9)
        self.f_caption = Font(root, family=_pick_font(root, 'Segoe UI Variable Small Semibol',
                                                             'Segoe UI Semibold', 'Segoe UI'), size=9)

    def px(self, v):
        return int(round(v * self.scale))

    # ---- show / hide ---------------------------------------------------------------
    def toggle(self):
        if self.visible:
            self.hide()
        elif time.time() - self.hidden_at > 0.4:   # the click on the tray icon itself closed it
            self.show()

    def show(self):
        light = (self.theme_override == 'light') if self.theme_override else apps_light_theme()
        self.t = dict(THEMES['light' if light else 'dark'])
        self.accent = accent_color(light)
        self._imgs = {
            'on': _toggle_bitmap(True, self.t, self.accent, self.scale),
            'off': _toggle_bitmap(False, self.t, self.accent, self.scale),
            **{k: _dot_bitmap(self.t[v], self.scale) for k, v in STATE_DOT.items()},
            **{'st_' + k: _status_bitmap(k, self.scale) for k in DISCORD_STATUS},
            'live': _live_bitmap(self.scale),
            'camera': _camera_bitmap(self.t['text2'], self.scale),
        }
        self.win = tk.Toplevel(self.root)
        self.win.overrideredirect(True)
        self.win.attributes('-topmost', True)
        self.win.configure(bg=self.t['bg'])
        self._build()
        self._voice_sig = None
        self._render()
        self._place()
        self.win.update_idletasks()
        try:
            style_popup(ctypes.windll.user32.GetParent(self.win.winfo_id()), self.t['border'])
        except Exception:
            pass
        self.win.bind('<Escape>', lambda e: self.hide())
        self.win.bind('<FocusOut>', self._on_focus_out)
        if MAC:
            macos.activate()
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()
        self.visible = True

    def hide(self):
        if self.win is not None:
            self.win.destroy()
        self.win = None
        self.visible = False
        self.hidden_at = time.time()

    def _on_focus_out(self, _event):
        self.root.after(120, self._check_focus)

    def _check_focus(self):
        if self.visible and self.win is not None and self.win.focus_get() is None:
            self.hide()

    def _place(self):
        self.win.update_idletasks()
        left, top, right, bottom = work_area()
        w = self.px(self.WIDTH)
        h = self.win.winfo_reqheight()
        margin = self.px(12)
        if MAC:                                          # the icon is in the menu bar: open just below it
            self.win.geometry(f'{w}x{h}+{right - w - margin}+{top + self.px(6)}')
            return
        self.win.geometry(f'{w}x{h}+{right - w - margin}+{bottom - h - margin}')

    # ---- building blocks -------------------------------------------------------------
    def _label(self, parent, text='', font=None, fg=None, **kw):
        kw.setdefault('padx', 0)
        kw.setdefault('pady', 0)
        kw.setdefault('bg', self.t['bg'])
        return tk.Label(parent, text=text, font=font or self.f_body, fg=fg or self.t['text'], anchor='w', bd=0, **kw)

    def _divider(self, parent, pady=8):
        tk.Frame(parent, bg=self.t['divider'], height=1).pack(fill='x', pady=(self.px(pady), self.px(pady)))

    def _hoverable(self, widgets, on_click):
        def enter(_e):
            for w in widgets:
                w.configure(bg=self.t['hover'])

        def leave(_e):
            for w in widgets:
                w.configure(bg=self.t['bg'])
        for w in widgets:
            w.bind('<Enter>', enter)
            w.bind('<Leave>', leave)
            w.bind('<Button-1>', lambda e: on_click())
            w.configure(cursor='hand2')

    def _build(self):
        t, P = self.t, self.px(self.PAD)
        body = tk.Frame(self.win, bg=t['bg'])
        body.pack(fill='both', expand=True, pady=(P, self.px(8)))

        head = tk.Frame(body, bg=t['bg'])
        head.pack(fill='x', padx=P)
        self.w_dot = tk.Label(head, image=self._imgs['stopped'], bg=t['bg'], bd=0)
        self.w_dot.pack(side='left', padx=(0, self.px(8)))
        self._label(head, app_name(), font=self.f_title).pack(side='left')
        gear_font = _pick_font(self.root, 'Segoe Fluent Icons', 'Segoe MDL2 Assets', '')
        gear = self._label(head, '\uE713' if gear_font else '⚙', fg=t['text2'], padx=self.px(6), pady=self.px(4),
                           font=Font(self.root, family=gear_font, size=11) if gear_font else
                           Font(self.root, family=_pick_font(self.root, 'Segoe UI'), size=14) if MAC else self.f_body)
        gear.pack(side='right')
        self._hoverable([gear], lambda: self._action('settings'))
        self.w_uptime = self._label(head, '', font=self.f_small, fg=t['text3'])
        self.w_uptime.pack(side='right', padx=(0, self.px(4)))
        self.w_sub = self._label(body, '', font=self.f_small, fg=t['text2'])
        self.w_sub.pack(fill='x', padx=(P + self.px(16), P), pady=(self.px(2), 0))

        self._divider(body, pady=10)        # DPI and notification switches live in Ayarlar

        online = tk.Frame(body, bg=t['bg'])
        online.pack(fill='x', padx=P)
        self.w_online_head = self._label(online, '', font=self.f_caption, fg=t['text2'])
        self.w_online_head.pack(side='left')
        self.w_online_sub = self._label(online, '', font=self.f_small, fg=t['text3'])
        self.w_online_sub.pack(side='right')
        self.w_online = tk.Frame(body, bg=t['bg'])
        self.w_online.pack(fill='x', padx=P)
        self._online_sig = None
        self._divider(body, pady=10)
        self.w_voice_head = self._label(body, '', font=self.f_caption, fg=t['text2'])
        self.w_voice_head.pack(fill='x', padx=P, pady=(0, self.px(4)))
        self.w_voice = tk.Frame(body, bg=t['bg'])
        self.w_voice.pack(fill='x', padx=P)

        self._divider(body, pady=10)
        foot = tk.Frame(body, bg=t['bg'])
        foot.pack(fill='x', padx=self.px(self.PAD - 10))
        for text, key, side in ((L('Logs', 'Loglar'), 'logs', 'left'), (L('Restart', 'Yeniden başlat'), 'restart', 'left'),
                                (L('Quit', 'Çıkış'), 'quit', 'right')):
            b = self._label(foot, text, font=self.f_small, fg=t['text'], padx=self.px(10), pady=self.px(5))
            b.pack(side=side)
            self._hoverable([b], (lambda k=key: self._action(k)))

    def _action(self, key):
        if key in ('quit', 'restart', 'settings'):
            self.hide()
        self.actions[key]()

    # ---- rendering -------------------------------------------------------------------
    def update_status(self, status):
        self.status = dict(status)
        if self.visible:
            self._render()

    def _render(self):
        if self.win is None:
            return
        from timeutil import format_short
        st, t = self.status, self.t
        state = st.get('state', 'stopped')
        self.w_dot.configure(image=self._imgs.get(state, self._imgs['stopped']))
        up = st.get('uptime_sec')
        self.w_uptime.configure(text=format_short(up) if up else '')
        if state == 'connected':
            sub = L('Connected', 'Bağlı') + (f" · {st['latency_ms']} ms" if st.get('latency_ms') is not None else '')
            if not st.get('guild_ok', True):
                sub += ' · ' + L('server not found', 'sunucu bulunamadı')
            color = t['text2'] if st.get('guild_ok', True) else t['critical']
        else:
            sub = st.get('detail') or state_text(state)
            color = t['critical'] if state == 'error' else t['text2']
        self.w_sub.configure(text=sub, fg=color)

        online = st.get('online') if state == 'connected' else None
        if online:
            self.w_online_head.configure(text=f"{L('Online', 'Çevrimiçi')} · {online['total']}")
            parts = [f'{n} {label}' for n, label in ((online['idle'], L('away', 'dışarıda')),
                                                     (online['dnd'], L('do not disturb', 'meşgul'))) if n]
            self.w_online_sub.configure(text='  ·  '.join(parts))
        else:
            self.w_online_head.configure(text=L('Online', 'Çevrimiçi'))
            self.w_online_sub.configure(text='')
        self._render_online(online)

        self._render_voice(st, state)
        self._place()

    def _render_online(self, online):
        """One line per status: Discord's icon, then the names comma-separated (wraps when long)."""
        people = (online or {}).get('people') or []
        sig = tuple((p['name'], p['status']) for p in people)
        if sig == self._online_sig:
            return
        self._online_sig = sig
        for child in self.w_online.winfo_children():
            child.destroy()
        icon_w = self.px(18)
        first = True
        for status in ('online', 'dnd', 'idle'):
            names = [p['name'] for p in people if p['status'] == status]
            if not names:
                continue
            row = tk.Frame(self.w_online, bg=self.t['bg'])
            row.pack(fill='x', pady=(self.px(4) if first else self.px(2), 0))
            first = False
            text = self._label(row, ', '.join(names), justify='left',
                               wraplength=self.px(self.WIDTH) - 2 * self.px(self.PAD) - icon_w)
            icon = tk.Label(row, image=self._imgs['st_' + status], bg=self.t['bg'], bd=0)
            img = self._imgs['st_' + status]
            icon.pack(side='left', anchor='n', padx=(0, icon_w - img.width()),
                      pady=(self._icon_top(img), 0))      # on the first text line's visual centre
            text.pack(side='left', fill='x', expand=True)

    def _render_voice(self, st, state):
        from timeutil import format_short
        t = self.t
        voice = st.get('voice') or []
        people_total = sum(len(c['people']) for c in voice)
        sig = (state == 'connected', tuple((c['name'], c['afk'], tuple((p['name'], p['streaming'], p['camera'],
                                                                       p.get('status'))
                                                                      for p in c['people'])) for c in voice))
        in_voice = L('In voice', 'Seste')
        self.w_voice_head.configure(text=f'{in_voice} · {people_total}' if state == 'connected' else in_voice)
        if sig != self._voice_sig:
            self._voice_sig = sig
            for child in self.w_voice.winfo_children():
                child.destroy()
            self._dur_labels = []
            if state != 'connected':
                self._label(self.w_voice, L('Waiting for the Discord connection.', 'Discord bağlantısı bekleniyor.'), font=self.f_small, fg=t['text3']).pack(fill='x')
            elif not voice:
                self._label(self.w_voice, L('Nobody is in voice right now.', 'Şu an seste kimse yok.'), font=self.f_small, fg=t['text3']).pack(fill='x')
            shown = 0
            for c in voice:
                if shown >= self.MAX_PEOPLE:
                    break
                name = c['name'] + ('  ·  AFK' if c['afk'] else '')
                self._label(self.w_voice, name, font=self.f_small, fg=t['text3']).pack(fill='x', pady=(self.px(4), self.px(2)))
                for p in c['people']:
                    if shown >= self.MAX_PEOPLE:
                        break
                    shown += 1
                    row = tk.Frame(self.w_voice, bg=t['bg'])
                    row.pack(fill='x', pady=self.px(1))
                    dur = self._label(row, '', font=self.f_body, fg=t['text2'])
                    dur.pack(side='right')
                    icons = [k for k, on in (('camera', p['camera']), ('live', p['streaming'])) if on]
                    gap = self.px(6)
                    reserve = self.f_small.measure('59 ' + L('min', 'dk'))      # room for each icon's running time (longer ones may clip)
                    max_name = self.px(self.WIDTH - 2 * self.PAD - 90) - sum(
                        self._imgs[k].width() + 2 * gap + reserve for k in icons)
                    # status icon in the same column and on the same centre as the online list above
                    icon_w = self.px(18)
                    cell = tk.Frame(row, bg=t['bg'])
                    cell.pack(side='left')
                    img = self._imgs.get('st_' + str(p.get('status')))
                    if img is not None:
                        tk.Label(cell, image=img, bg=t['bg'], bd=0).pack(
                            side='left', anchor='n', padx=(0, icon_w - img.width()), pady=(self._icon_top(img), 0))
                    else:                                 # not tracked (e.g. outside the status channel): keep the column
                        tk.Frame(cell, bg=t['bg'], width=icon_w, height=1).pack(side='left', anchor='n')
                    self._label(cell, self._ellipsize(p['name'], self.f_body, max_name - icon_w)).pack(side='left')
                    extra = {}
                    for k in icons:                       # like Discord's voice list: camera, then LIVE
                        tk.Label(row, image=self._imgs[k], bg=t['bg'], bd=0).pack(
                            side='left', padx=(gap, 0), pady=(self._icon_drop(self._imgs[k]), 0))
                        extra[k] = self._label(row, '', font=self.f_small, fg=t['text2'])
                        extra[k].pack(side='left', padx=(self.px(4), 0))
                    self._dur_labels.append((dur, c['name'], p['name'], extra))
            if people_total > shown and state == 'connected':
                self._label(self.w_voice, L(f'+{people_total - shown} more', f'+{people_total - shown} kişi daha'), font=self.f_small,
                            fg=t['text3']).pack(fill='x', pady=(self.px(4), 0))
        # durations change every second: update texts only
        lookup = {(c['name'], p['name']): p for c in voice for p in c['people']}
        for dur, cname, pname, extra in getattr(self, '_dur_labels', []):
            p = lookup.get((cname, pname))
            if p is None:
                continue
            v = p['voice_sec']
            dur.configure(text=('≥ ' if p['estimated'] else '') + format_short(v) if v is not None else '')
            for k, sec in (('camera', p['camera_sec']), ('live', p['stream_sec'])):
                if k in extra:
                    extra[k].configure(text=format_short(sec) if sec is not None else '')

    def _icon_top(self, img):
        """Top offset for a top-anchored icon so its centre sits on the middle of the digits/capitals of the
        first text line (the line box centre is higher because of the descender space)."""
        m = self.f_body.metrics()
        x_mid = m['ascent'] - self.f_body.measure('0') * 0.5     # ~ middle of the lowercase letters
        return max(0, round(x_mid - img.height() / 2))

    def _icon_drop(self, img):
        """Top padding that puts an icon's centre on the text's visual centre (cap height middle), not on the
        line box centre, which sits higher because of the descender space."""
        m = self.f_body.metrics()
        x_mid = m['ascent'] - self.f_body.measure('0') * 0.5     # ~ middle of the lowercase letters
        return max(0, round(x_mid - img.height() / 2) - max(0, (m['linespace'] - img.height()) // 2))

    @staticmethod
    def _ellipsize(text, font, max_px):
        if font.measure(text) <= max_px:
            return text
        while text and font.measure(text + '…') > max_px:
            text = text[:-1]
        return text + '…'


class _Forever:
    year = 9999


_FOREVER = _Forever()


# --- settings window ----------------------------------------------------------------
FIELDS = ('DISCORD_TOKEN', 'TELEGRAM_TOKEN', 'TELEGRAM_CHAT_ID', 'DISCORD_GUILD_ID')


def fields():
    """(key, label, hint, secret while typing) of the connection fields, in the current language."""
    return (
        ('DISCORD_TOKEN', 'Discord token', L('Account token taken from the browser', 'Tarayıcıdan alınan hesap tokenı'),
         True),
        ('TELEGRAM_TOKEN', 'Telegram bot token', L('The token @BotFather gave you', "@BotFather'ın verdiği token"), True),
        ('TELEGRAM_CHAT_ID', L('Telegram chat ID', 'Telegram sohbet ID'),
         L('The chat notifications go to', 'Bildirimlerin gideceği sohbet'), False),
        ('DISCORD_GUILD_ID', L('Server ID', 'Sunucu ID'), L('The Discord server to track', 'Takip edilecek Discord sunucusu'),
         False),
    )
MASK = '••••••••'


def dark_title_bar(hwnd, dark):
    value = ctypes.c_int(1 if dark else 0)
    ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), 4)   # DWMWA_USE_IMMERSIVE_DARK_MODE


def _window_theme(theme_override):
    light = (theme_override == 'light') if theme_override else apps_light_theme()
    t = dict(THEMES['light' if light else 'dark'])
    t['field'] = '#FFFFFF' if light else '#2D2D2D'
    t['window'] = '#F3F3F3' if light else '#202020'
    t['card'] = '#FBFBFB' if light else '#2B2B2B'
    return light, t


# --- DPI setup dialog ------------------------------------------------------------------
class DpiSetupDialog:
    """First-run "DPI kullanmak istiyor musun?" question and the strategy search (dpi_finder), DPIscord-style.

    mode 'ask':    question first (first start on a PC). on_done({'use_dpi': bool, 'strategy': str}) always fires;
                   closing the window counts as "Hayır" (DPI can be switched on later in Ayarlar).
    mode 'search': straight to the search (Ayarlar > "Bul", or DPI switched on without a strategy).
                   on_done({'use_dpi': True, 'strategy': s}) when one is accepted, else on_done(None).
    Runs on the Tk thread; the search itself runs in a worker thread and is polled with after().
    finder_factory(on_progress, cancel) -> object with run(start_index) (tests/demo pass a fake).
    """
    WIDTH = 420

    def __init__(self, root, on_done, mode='ask', theme_override=None, finder_factory=None):
        self.root, self.on_done, self.mode = root, on_done, mode
        self.finder_factory = finder_factory or self._real_finder
        self.scale = _ui_scale(root)
        family = _pick_font(root, 'Segoe UI Variable Text', 'Segoe UI')
        self.f_title = Font(root, family=_pick_font(root, 'Segoe UI Variable Display Semib',
                                                           'Segoe UI Semibold', 'Segoe UI'), size=13)
        self.f_body = Font(root, family=family, size=10)
        self.f_small = Font(root, family=family, size=9)
        self.f_mono = Font(root, family=_pick_font(root, 'Cascadia Mono', 'Consolas', 'Menlo', 'Courier New'), size=9)
        light, self.t = _window_theme(theme_override)
        self.accent = accent_color(light)
        self.cancel = threading.Event()
        self.worker = None
        self.job = None               # current search: cancel event, progress, outcome (set by the worker)
        self.found_index = -1
        self.closed = False

        w = self.win = tk.Toplevel(root)
        w.withdraw()
        w.title(f'{app_name()} · DPI')
        if not MAC:
            w.attributes('-toolwindow', True)
        w.resizable(False, False)
        w.configure(bg=self.t['window'])
        w.protocol('WM_DELETE_WINDOW', self._close_button)
        w.bind('<Escape>', lambda e: self._close_button())
        self.body = None
        if mode == 'ask':
            self._stage_ask()
        else:
            self._start_search(0)
        try:
            dark_title_bar(ctypes.windll.user32.GetParent(w.winfo_id()), not light)
        except Exception:
            pass
        self._place()
        w.deiconify()
        w.attributes('-topmost', True)
        w.lift()
        w.focus_force()

    @staticmethod
    def _real_finder(on_progress, cancel):
        from dpi_finder import StrategyFinder
        return StrategyFinder(on_progress=on_progress, cancel=cancel)

    def px(self, v):
        return int(round(v * self.scale))

    # ---- layout helpers -------------------------------------------------------------
    def _lbl(self, parent, text, font=None, fg=None, **kw):
        kw.setdefault('wraplength', self.px(self.WIDTH - 48))
        return tk.Label(parent, text=text, font=font or self.f_body, fg=fg or self.t['text'], bg=parent['bg'],
                        anchor='w', justify='left', bd=0, **kw)

    def _button(self, parent, text, primary, command):
        t = self.t
        b = tk.Label(parent, text=text, font=self.f_body, bg=self.accent if primary else t['field'],
                     fg=t['knob_on'] if primary else t['text'], padx=self.px(18), pady=self.px(6), bd=0,
                     highlightthickness=0 if primary else 1, highlightbackground=t['border'], cursor='hand2')
        b.bind('<Button-1>', lambda e: command())
        return b

    def _new_stage(self, title, buttons):
        """Clear the window; title on top, buttons (text, primary, command) right-aligned at the bottom."""
        if self.body is not None:
            self.body.destroy()
        t, P = self.t, self.px(24)
        self.body = tk.Frame(self.win, bg=t['window'])
        self.body.pack(fill='both', expand=True, padx=P, pady=(self.px(20), P))
        self._lbl(self.body, title, font=self.f_title).pack(fill='x')
        content = tk.Frame(self.body, bg=t['window'])
        content.pack(fill='x', pady=(self.px(8), self.px(20)))
        row = tk.Frame(self.body, bg=t['window'])
        row.pack(fill='x', side='bottom')
        for i, (text, primary, command) in enumerate(reversed(buttons)):
            self._button(row, text, primary, command).pack(side='right', padx=(0, 0 if i == 0 else self.px(8)))
        return content

    def _strategy_box(self, parent, strategy):
        t = self.t
        box = tk.Frame(parent, bg=t['field'], highlightthickness=1, highlightbackground=t['border'])
        tk.Label(box, text=strategy, font=self.f_mono, fg=t['text'], bg=t['field'], anchor='w', justify='left',
                 wraplength=self.px(self.WIDTH - 72)).pack(fill='x', padx=self.px(10), pady=self.px(7))
        return box

    def _place(self):
        w = self.win
        w.update_idletasks()
        left, top, right, bottom = work_area()
        ww, wh = self.px(self.WIDTH), w.winfo_reqheight()
        w.geometry(f'{ww}x{wh}+{left + (right - left - ww) // 2}+{top + max(0, (bottom - top - wh) // 2 - self.px(40))}')

    # ---- stages ---------------------------------------------------------------------
    def _stage_ask(self):
        c = self._new_stage(L('Do you want to use DPI?', 'DPI kullanmak istiyor musun?'), [
            (L('No', 'Hayır'), False, lambda: self._finish({'use_dpi': False, 'strategy': ''})),
            (L('Yes, set it up', 'Evet, ayarla'), True, lambda: self._start_search(0))])
        self._lbl(c, L("Discord is blocked in some countries (Turkey, for example). DPI gets around the block for this "
                       "bot's Discord connection only; the rest of the computer is not affected.",
                       "Türkiye'de Discord engelli. DPI, engeli yalnızca bu botun Discord bağlantısı için aşar; "
                       "bilgisayarın geri kalanı etkilenmez.")).pack(fill='x')
        self._lbl(c, L("If you say yes, a setting that works on this internet line is searched for automatically. "
                       "This can take a few minutes. You can switch it on or off later in Settings.",
                       'Evet dersen bu internet hattında çalışan ayar otomatik aranır. Bu birkaç dakika sürebilir. '
                       "Sonradan Ayarlar'dan açıp kapatabilirsin."), font=self.f_small,
                  fg=self.t['text2']).pack(fill='x', pady=(self.px(8), 0))

    def _stage_search(self):
        t = self.t
        c = self._new_stage(L('Searching for a DPI setting', 'DPI ayarı aranıyor'),
                            [(L('Cancel', 'İptal'), False, self._cancel_search)])
        self._lbl(c, L("The settings in the list are tried one by one; the first one that reaches Discord is chosen.",
                       "Listedeki ayarlar sırayla denenir; Discord'a bağlanabilen ilk ayar seçilir."),
                  font=self.f_small, fg=t['text2']).pack(fill='x')
        top = tk.Frame(c, bg=t['window'])
        top.pack(fill='x', pady=(self.px(16), self.px(6)))
        self._lbl(top, L('Trying', 'Deneniyor'), font=self.f_small, fg=t['text2'], wraplength=0).pack(side='left')
        self.w_count = self._lbl(top, '', font=self.f_small, fg=t['text2'], wraplength=0)
        self.w_count.pack(side='right')
        self.bar = tk.Canvas(c, height=self.px(4), bg=t['divider'], highlightthickness=0, bd=0)
        self.bar.pack(fill='x')
        self.w_strategy = tk.Label(c, text='', font=self.f_mono, fg=t['text3'], bg=t['window'], anchor='w')
        self.w_strategy.pack(fill='x', pady=(self.px(8), 0))

    def _stage_found(self, strategy):
        t = self.t
        accept = L('Continue', 'Devam') if self.mode == 'ask' else L('Use', 'Kullan')
        c = self._new_stage(L('Found a working setting', 'Çalışan ayar bulundu'), [
            (L('Try the next one', 'Sonrakini dene'), False, lambda: self._start_search(self.found_index + 1)),
            (accept, True, lambda: self._finish({'use_dpi': True, 'strategy': strategy}))])
        self._lbl(c, L('Discord could be reached with this setting:', "Bu ayarla Discord'a bağlanılabildi:"), fg=t['text2']).pack(fill='x', pady=(0, self.px(8)))
        self._strategy_box(c, strategy).pack(fill='x')
        self._lbl(c, L("If the bot can't connect with it, search again or edit it in Settings > DPI.",
                       "Bot bu ayarla bağlanamazsa Ayarlar > DPI'dan yeniden arayabilir ya da elle değiştirebilirsin."),
                  font=self.f_small, fg=t['text3']).pack(fill='x', pady=(self.px(10), 0))

    def _stage_failed(self, text):
        skip = (L('Continue without DPI', "DPI'sız devam"), False,
                lambda: self._finish({'use_dpi': False, 'strategy': ''})) \
            if self.mode == 'ask' else (L('Close', 'Kapat'), False, lambda: self._finish(None))
        c = self._new_stage(L('No working setting found', 'Çalışan ayar bulunamadı'),
                            [skip, (L('Try again', 'Tekrar dene'), True, lambda: self._start_search(0))])
        self._lbl(c, text).pack(fill='x')

    # ---- search worker --------------------------------------------------------------
    def _start_search(self, start_index):
        """Each search has its own job dict, so a cancelled worker that is still finishing its last test
        can't report into the next search. A new search waits until the old worker has released the
        test ports (at most one test, ~6 s)."""
        self._stage_search()
        if self.win.winfo_ismapped():
            self._place()
        job = self.job = {'cancel': threading.Event(), 'progress': None, 'outcome': None, 'start': start_index}
        self.cancel = job['cancel']
        self._launch(job)

    def _launch(self, job):
        if self.closed or job is not self.job:
            return
        if self.worker is not None and self.worker.is_alive():
            self.win.after(200, lambda: self._launch(job))
            return

        def on_progress(i, n, s):
            job['progress'] = (i, n, s)

        finder = self.finder_factory(on_progress, job['cancel'])

        def work():
            try:
                found = finder.run(job['start'])
                if job['cancel'].is_set():
                    outcome = ('cancelled',)
                elif found is None:
                    outcome = ('none', len(getattr(finder, 'strategies', [])) - job['start'])
                else:
                    outcome = ('found', found[0], found[1])
            except SystemExit as e:
                outcome = ('error', str(e))
            except Exception as e:
                logging.getLogger('tray').exception(LL('DPI search failed', 'DPI araması hata verdi'))
                outcome = ('error', f'{type(e).__name__}: {e}')
            job['outcome'] = outcome
        self.worker = threading.Thread(target=work, name='dpi-finder', daemon=True)
        self.worker.start()
        self._poll(job)

    def _poll(self, job):
        if self.closed or job is not self.job:
            return
        if job['progress'] is not None:
            try:
                i, n, s = job['progress']
                self.w_count.configure(text=f'{i + 1} / {n}')
                self.w_strategy.configure(text=_ellipsize(s, self.f_mono, self.px(self.WIDTH - 48)))
                self.bar.delete('all')
                self.bar.create_rectangle(0, 0, int(self.bar.winfo_width() * (i + 1) / max(n, 1)), self.px(4),
                                          fill=self.accent, width=0)
            except tk.TclError:
                pass
        outcome = job['outcome']
        if outcome is None:
            self.win.after(120, lambda: self._poll(job))
            return
        self.job = None
        kind = outcome[0]
        if kind == 'found':
            self.found_index = outcome[1]
            logging.getLogger('tray').info(LL('DPI setting found: %s', 'DPI ayarı bulundu: %s'), outcome[2])
            self._stage_found(outcome[2])
        elif kind == 'none':
            n = max(outcome[1], 0)
            self._stage_failed(L(f"None of the {n} settings tried could reach Discord. "
                                 "Check the internet connection and try again"
                                 + (", or continue without DPI." if self.mode == 'ask' else '.'),
                                 f"Denenen {n} ayarın hiçbiriyle Discord'a bağlanılamadı. "
                                 "İnternet bağlantını kontrol edip tekrar dene"
                                 + (" ya da DPI'sız devam et." if self.mode == 'ask' else '.')))
        elif kind == 'error':
            self._stage_failed(L('The DPI test could not start', 'DPI denemesi başlatılamadı') + f': {outcome[1]}')
        else:
            return
        self._place()

    def _cancel_search(self):
        """Back to the question at once; the worker stops after its current test and cleans up on its own."""
        self.cancel.set()
        self.job = None
        if self.mode == 'ask':
            self._stage_ask()
            self._place()
        else:
            self._finish(None)

    def _close_button(self):
        self.cancel.set()
        self._finish({'use_dpi': False, 'strategy': ''} if self.mode == 'ask' else None)

    def _finish(self, result):
        if self.closed:
            return
        self.closed = True
        self.cancel.set()
        self.job = None
        self.win.destroy()
        self.on_done(result)


def _ellipsize(text, font, max_px):
    return Panel._ellipsize(text, font, max_px)


class ThinScrollbar(tk.Canvas):
    """Themed thin vertical scrollbar (tk.Scrollbar ignores colours on Windows and stays light in the dark theme):
    a rounded thumb that darkens / lightens on hover; drag it, or click the track to move a page."""

    def __init__(self, parent, command, t, scale, bg):
        super().__init__(parent, width=max(8, round(12 * scale)), bg=bg, highlightthickness=0, bd=0)
        self.command, self.t, self.scale = command, t, scale
        self.first, self.last = 0.0, 1.0
        self._drag = None
        self._hover = False
        self.bind('<Configure>', lambda e: self._draw())
        self.bind('<Button-1>', self._press)
        self.bind('<B1-Motion>', self._motion)
        self.bind('<ButtonRelease-1>', lambda e: setattr(self, '_drag', None))
        self.bind('<Enter>', lambda e: self._set_hover(True))
        self.bind('<Leave>', lambda e: self._set_hover(False))

    def set(self, first, last):
        self.first, self.last = float(first), float(last)
        self._draw()

    def _set_hover(self, on):
        self._hover = on
        self._draw()

    def _thumb(self):
        h = max(1, self.winfo_height())
        y0, y1 = self.first * h, self.last * h
        min_len = 24 * self.scale
        if y1 - y0 < min_len:                       # keep a grabbable thumb on long lists
            mid = (y0 + y1) / 2
            y0, y1 = max(0, mid - min_len / 2), min(h, mid + min_len / 2)
        return y0, y1

    def _draw(self):
        self.delete('all')
        if self.last - self.first >= 1.0:
            return
        w = self.winfo_width()
        thick = max(4, round((6 if self._hover or self._drag else 4) * self.scale))
        pad = 2 * self.scale + thick / 2
        y0, y1 = self._thumb()
        color = self.t['text3'] if self._hover or self._drag else self.t['border']
        self.create_line(w / 2, y0 + pad, w / 2, max(y0 + pad, y1 - pad), width=thick, fill=color, capstyle='round')

    def _press(self, e):
        y0, y1 = self._thumb()
        if y0 <= e.y <= y1:
            self._drag = (e.y, self.first)
        else:
            self.command('scroll', 1 if e.y > y1 else -1, 'pages')

    def _motion(self, e):
        if self._drag:
            y, first = self._drag
            self.command('moveto', first + (e.y - y) / max(1, self.winfo_height()))


class SettingsWindow:
    """Normal (title bar, close button) tool window: no taskbar button, doesn't vanish on focus loss.

    get_state() -> {'saved': set(keys), 'banned_count': int, 'dpi', 'notify', 'autostart', 'presence', 'status_notify': bool,
                    'autostart_ok': bool, 'dpi_strategy': str}
    on_save(changes, banned_rows, flags) -> error text or None.
      changes: only the fields the user typed; banned_rows: [('keep', saved_index) | ('new', value), ...]
      in display order; flags: {'dpi', 'notify', 'autostart', 'presence', 'status_notify': bool, 'dpi_strategy': str}.
    The DPI strategy is not a secret: it is shown and edited as plain text.
    Stored values are never loaded into the window: a saved field shows a fixed mask that doesn't reveal length.
    """
    WIDTH = 440

    def __init__(self, root, get_state, on_save, theme_override=None, finder_factory=None):
        self.root, self.get_state, self.on_save = root, get_state, on_save
        self.theme_override = theme_override
        self.win = None
        self.scale = _ui_scale(root)
        family = _pick_font(root, 'Segoe UI Variable Text', 'Segoe UI')
        self.f_title = Font(root, family=_pick_font(root, 'Segoe UI Variable Display Semib',
                                                           'Segoe UI Semibold', 'Segoe UI'), size=13)
        self.f_body = Font(root, family=family, size=10)
        self.f_small = Font(root, family=family, size=9)
        self.f_caption = Font(root, family=_pick_font(root, 'Segoe UI Variable Small Semibol',
                                                             'Segoe UI Semibold', 'Segoe UI'), size=10)
        icon_family = _pick_font(root, 'Segoe Fluent Icons', 'Segoe MDL2 Assets', '')
        self.f_icon = Font(root, family=icon_family, size=9) if icon_family else None
        self.f_mono = Font(root, family=_pick_font(root, 'Cascadia Mono', 'Consolas', 'Menlo', 'Courier New'), size=9)
        self.finder_factory = finder_factory

    def px(self, v):
        return int(round(v * self.scale))

    @property
    def visible(self):
        return self.win is not None

    def show(self):
        if self.win is not None:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
            return
        light = (self.theme_override == 'light') if self.theme_override else apps_light_theme()
        t = self.t = dict(THEMES['light' if light else 'dark'])
        t['field'] = '#FFFFFF' if light else '#2D2D2D'
        t['window'] = '#F3F3F3' if light else '#202020'
        t['card'] = '#FBFBFB' if light else '#2B2B2B'
        self.accent = accent_color(light)
        self.state = self.get_state()
        self.flags = {k: self.state.get(k, True) for k in ('dpi', 'notify', 'autostart', 'presence', 'status_notify')}
        self.flags['language'] = self.state.get('language', '')       # '' = follow Windows
        self.flags['telegram_language'] = self.state.get('telegram_language', '')   # '' = same as the app
        self.flags['timezone'] = self.state.get('timezone', '')       # '' = the computer's time zone
        self._lang_btns = {}
        self._zone_pop = None
        self._switches = {}
        self._imgs = {'on': _toggle_bitmap(True, t, self.accent, self.scale),
                      'off': _toggle_bitmap(False, t, self.accent, self.scale)}
        w = self.win = tk.Toplevel(self.root)
        w.withdraw()
        w.title(f"{app_name()} · {L('Settings', 'Ayarlar')}")
        if not MAC:
            w.attributes('-toolwindow', True)
        w.resizable(False, False)
        w.configure(bg=t['window'])
        w.protocol('WM_DELETE_WINDOW', self.close)
        w.bind('<Escape>', lambda e: self.close())
        self._build()
        try:
            dark_title_bar(ctypes.windll.user32.GetParent(w.winfo_id()), not light)
        except Exception:
            pass
        self._fit(center=True)
        w.deiconify()
        w.attributes('-topmost', True)
        w.lift()
        w.focus_force()

    def close(self):
        self._close_zone_list()
        if self.win is not None:
            self.win.unbind_all('<MouseWheel>')
            self.win.destroy()
        self.win = None

    # ---- layout: content scrolls when taller than the screen -----------------------------
    def _fit(self, center=False):
        w = self.win
        w.update_idletasks()
        left, top, right, bottom = work_area()
        content_h = self.inner.winfo_reqheight()
        chrome = self.foot.winfo_reqheight() + self.px(64)          # footer + title bar + margins
        max_h = bottom - top - chrome
        view_h = min(content_h, max_h)
        self.canvas.configure(height=view_h, scrollregion=(0, 0, 0, content_h))
        if content_h > max_h:
            self.scroll.pack(side='right', fill='y', before=self.canvas)
        else:
            self.scroll.pack_forget()
            self.canvas.yview_moveto(0)
        w.update_idletasks()
        ww, wh = self.px(self.WIDTH), w.winfo_reqheight()
        if center:
            x = left + (right - left - ww) // 2
            y = top + max(0, (bottom - top - wh - self.px(32)) // 2)
        else:
            x, y = w.winfo_x(), min(w.winfo_y(), max(top, bottom - wh - self.px(40)))
        w.geometry(f'{ww}x{wh}+{x}+{y}')

    # ---- widgets -----------------------------------------------------------------------
    def _lbl(self, parent, text, font=None, fg=None, bg=None, **kw):
        kw.setdefault('padx', 0)
        kw.setdefault('pady', 0)
        return tk.Label(parent, text=text, font=font or self.f_body, fg=fg or self.t['text'],
                        bg=bg or parent['bg'], anchor='w', justify='left', bd=0, **kw)

    def _card(self, parent):
        outer = tk.Frame(parent, bg=self.t['card'], highlightthickness=1, highlightbackground=self.t['divider'],
                         highlightcolor=self.t['divider'])
        outer.pack(fill='x', pady=(0, self.px(4)))
        return outer

    def _section(self, parent, title, first=False):
        self._lbl(parent, title, font=self.f_caption).pack(fill='x', pady=(0 if first else self.px(16), self.px(6)))
        return self._card(parent)

    def _entry(self, parent, saved, secret, empty_text):
        """Text box with placeholder. Saved values are shown only as a fixed mask. Returns (box, entry, state)."""
        t = self.t
        box = tk.Frame(parent, bg=t['field'], highlightthickness=1, highlightbackground=t['border'],
                       highlightcolor=t['border'])
        entry = tk.Entry(box, font=self.f_body, bg=t['field'], fg=t['text'], insertbackground=t['text'],
                         relief='flat', bd=0, highlightthickness=0)
        entry.pack(fill='x', padx=self.px(8), pady=self.px(6))
        placeholder = (MASK + '   ' + L('type a new value to change it', 'değiştirmek için yeni değer yaz')) if saved \
            else empty_text
        st = {'ph': False}

        def show_placeholder():
            if not entry.get():
                st['ph'] = True
                entry.configure(show='', fg=t['text3'])
                entry.insert(0, placeholder)

        def focus_in(_e):
            box.configure(highlightbackground=self.accent, highlightcolor=self.accent)
            if st['ph']:
                entry.delete(0, 'end')
                st['ph'] = False
                entry.configure(show='•' if secret else '', fg=t['text'])

        def focus_out(_e):
            box.configure(highlightbackground=t['border'], highlightcolor=t['border'])
            show_placeholder()
        entry.bind('<FocusIn>', focus_in)
        entry.bind('<FocusOut>', focus_out)
        entry.bind('<Return>', lambda e: self._save())
        show_placeholder()
        return box, entry, st

    @staticmethod
    def _value(entry_state):
        entry, st = entry_state
        return '' if st['ph'] else entry.get().strip()

    def _status(self, parent, saved):
        return self._lbl(parent, L('● Saved', '● Kayıtlı') if saved else L('Not set', 'Girilmedi'), font=self.f_small,
                         fg=self.t['success'] if saved else self.t['caution'])

    def _field(self, parent, key, label, hint, secret):
        t, P = self.t, self.px(16)
        saved = key in self.state['saved']
        row = tk.Frame(parent, bg=t['card'])
        row.pack(fill='x', padx=P, pady=(self.px(10), 0))
        top = tk.Frame(row, bg=t['card'])
        top.pack(fill='x')
        self._lbl(top, label).pack(side='left')
        self._status(top, saved).pack(side='right')
        box, entry, st = self._entry(row, saved, secret, L('Paste the value here', 'Değeri buraya yapıştır'))
        box.pack(fill='x', pady=(self.px(4), 0))
        if hint:
            self._lbl(row, hint, font=self.f_small, fg=t['text3'], wraplength=self.px(self.WIDTH - 100)).pack(fill='x', pady=(self.px(3), 0))
        self.entries[key] = (entry, st)

    def _icon_button(self, parent, glyph, fallback, command, fg=None):
        t = self.t
        b = tk.Label(parent, text=glyph if self.f_icon else fallback, font=self.f_icon or self.f_body,
                     fg=fg or t['text2'], bg=parent['bg'], padx=self.px(8), pady=self.px(6), cursor='hand2')
        b.bind('<Enter>', lambda e: b.configure(bg=t['hover']))
        b.bind('<Leave>', lambda e: b.configure(bg=parent['bg']))
        b.bind('<Button-1>', lambda e: command())
        return b

    def _banned_row(self, saved_index=None):
        t = self.t
        row = tk.Frame(self.w_banned, bg=t['card'])
        row.pack(fill='x', pady=(self.px(6), 0))
        box, entry, st = self._entry(row, saved_index is not None, False, L('Channel ID', 'Kanal ID'))
        rec = {'row': row, 'saved': saved_index, 'entry': (entry, st)}
        self._icon_button(row, '', '×', lambda: self._remove_banned(rec)).pack(side='right', padx=(self.px(4), 0))
        box.pack(side='left', fill='x', expand=True)
        self.banned.append(rec)
        return entry

    def _remove_banned(self, rec):
        rec['row'].destroy()
        self.banned.remove(rec)
        self._refresh_banned_hint()
        self._fit()

    def _add_banned(self):
        entry = self._banned_row()
        self._refresh_banned_hint()
        self._fit()
        self.canvas.yview_moveto(1.0) if self.scroll.winfo_ismapped() else None
        entry.focus_set()

    def _refresh_banned_hint(self):
        n = len(self.banned)
        self.w_banned_status.configure(text=L(f'{n} channel' + ('s' if n != 1 else ''), f'{n} kanal') if n
                                       else L('None', 'Yok'),
                                       fg=self.t['text2'] if n else self.t['text3'])

    def _toggle(self, parent, key, title, sub, enabled=True, on_change=None):
        t, P = self.t, self.px(16)
        row = tk.Frame(parent, bg=t['card'])
        row.pack(fill='x', padx=P, pady=self.px(9))
        txt = tk.Frame(row, bg=t['card'])
        txt.pack(side='left', fill='x', expand=True)
        self._lbl(txt, title, fg=t['text'] if enabled else t['text3']).pack(fill='x')
        self._lbl(txt, sub, font=self.f_small, fg=t['text2'] if enabled else t['text3'],
                  wraplength=self.px(self.WIDTH - 150)).pack(fill='x')
        sw = tk.Label(row, image=self._imgs['on' if self.flags[key] else 'off'], bg=t['card'], bd=0)
        sw.pack(side='right')
        self._switches[key] = sw
        if enabled:
            def flip(_e=None):
                self.flags[key] = not self.flags[key]
                sw.configure(image=self._imgs['on' if self.flags[key] else 'off'])
                if on_change:
                    on_change()
            for wdg in (row, txt, sw, *txt.winfo_children()):
                wdg.bind('<Button-1>', flip)
                wdg.configure(cursor='hand2')

    def _button(self, parent, text, primary, command):
        t = self.t
        b = tk.Label(parent, text=text, font=self.f_body, bg=self.accent if primary else t['field'],
                     fg=t['knob_on'] if primary else t['text'], padx=self.px(18), pady=self.px(6), bd=0,
                     highlightthickness=0 if primary else 1, highlightbackground=t['border'], cursor='hand2')
        b.bind('<Button-1>', lambda e: command())
        return b

    def _build(self):
        t, w, P = self.t, self.win, self.px(20)
        # footer first so it stays visible; the rest scrolls if the screen is short
        self.foot = tk.Frame(w, bg=t['window'])
        self.foot.pack(side='bottom', fill='x', padx=P, pady=(self.px(10), P))
        self.w_error = self._lbl(self.foot, '', font=self.f_small, fg=t['critical'], wraplength=self.px(self.WIDTH - 40))
        buttons = tk.Frame(self.foot, bg=t['window'])
        buttons.pack(side='bottom', fill='x')
        self._button(buttons, L('Cancel', 'İptal'), False, self.close).pack(side='right')
        self._button(buttons, L('Save', 'Kaydet'), True, self._save).pack(side='right', padx=(0, self.px(8)))

        holder = tk.Frame(w, bg=t['window'])
        holder.pack(side='top', fill='both', expand=True)
        self.canvas = tk.Canvas(holder, bg=t['window'], highlightthickness=0, bd=0)
        self.scroll = ThinScrollbar(holder, self.canvas.yview, t, self.scale, t['window'])
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.canvas.pack(side='left', fill='both', expand=True)
        body = self.inner = tk.Frame(self.canvas, bg=t['window'])
        win_id = self.canvas.create_window(0, 0, window=body, anchor='nw')
        self.canvas.bind('<Configure>', lambda e: self.canvas.itemconfigure(win_id, width=e.width))
        w.bind_all('<MouseWheel>', lambda e: self.canvas.yview_scroll(-e.delta if MAC else int(-e.delta / 120),
                                                                      'units')
                   if self.scroll.winfo_ismapped() and not self._in_zone_list(e.widget) else None)
        pad = tk.Frame(body, bg=t['window'])
        pad.pack(fill='both', expand=True, padx=P, pady=(self.px(16), 0))
        body = pad

        self._lbl(body, L('Settings', 'Ayarlar'), font=self.f_title).pack(fill='x')
        self._lbl(body, L("Stored in this Mac's Keychain, under your user account.",
                          "Bilgiler bu Mac'in Anahtar Zinciri'nde, kullanıcı hesabına bağlı saklanır.") if MAC else
                  L('Stored encrypted on this computer, tied to your Windows account.',
                    'Bilgiler bu bilgisayarda, Windows hesabına bağlı olarak şifreli saklanır.'),
                  font=self.f_small, fg=t['text2'], wraplength=self.px(self.WIDTH - 40)).pack(
            fill='x', pady=(self.px(2), self.px(14)))

        card = self._section(body, L('Connection', 'Bağlantı bilgileri'), first=True)
        self.entries = {}
        for key, label, hint, secret in fields():
            self._field(card, key, label, hint, secret)
        tk.Frame(card, bg=t['card'], height=self.px(12)).pack(fill='x')

        # bildirimsiz channels: one row per ID, "+" adds a row
        card = self._section(body, L('Silent channels', 'Bildirimsiz kanallar'))
        inner = tk.Frame(card, bg=t['card'])
        inner.pack(fill='x', padx=self.px(16), pady=(self.px(10), self.px(10)))
        top = tk.Frame(inner, bg=t['card'])
        top.pack(fill='x')
        self._lbl(top, L('Channel IDs', 'Kanal ID listesi')).pack(side='left')
        self.w_banned_status = self._lbl(top, '', font=self.f_small, fg=t['text2'])
        self.w_banned_status.pack(side='right')
        self._lbl(inner, L('Activity in these channels is not notified; moving here counts as "went AFK".',
                           "Bu kanallardaki hareketler bildirilmez; buraya geçen kişi \"uykuda\" sayılır."),
                  font=self.f_small, fg=t['text3'], wraplength=self.px(self.WIDTH - 100)).pack(fill='x', pady=(self.px(2), 0))
        self.w_banned = tk.Frame(inner, bg=t['card'])
        self.w_banned.pack(fill='x')
        self.banned = []
        for i in range(self.state['banned_count']):
            self._banned_row(saved_index=i)
        add = tk.Frame(inner, bg=t['card'])
        add.pack(fill='x', pady=(self.px(8), 0))
        add_btn = self._lbl(add, '＋  ' + L('Add channel', 'Kanal ekle'), fg=self.accent, padx=self.px(8), pady=self.px(5), cursor='hand2')
        add_btn.pack(side='left')
        add_btn.bind('<Enter>', lambda e: add_btn.configure(bg=t['hover']))
        add_btn.bind('<Leave>', lambda e: add_btn.configure(bg=t['card']))
        add_btn.bind('<Button-1>', lambda e: self._add_banned())
        self._refresh_banned_hint()

        # Discord status messages (always recorded)
        card = self._section(body, L('Status notifications', 'Durum bildirimleri'))
        self._toggle(card, 'status_notify', L('Notify status changes', 'Durum değişikliklerini bildir'),
                     L('Online, away, do not disturb, offline. Away and offline are notified once they last 5 minutes. '
                       'Always recorded; "Mute while in voice" applies to these too.',
                       "Çevrimiçi, dışarıda, meşgul, çevrimdışı. Dışarıda ve çevrimdışı 5 dakika sürerse bildirilir. "
                       "Kayıt her zaman devam eder; \"Seste olunca sustur\" bunlara da uygulanır."))
        tk.Frame(card, bg=t['divider'], height=1).pack(fill='x')
        self._field(card, 'STATUS_CHANNEL_ID', L('Channel ID', 'Kanal ID'),
                    L('Only members who can see this text channel are tracked. 0 = whole server',
                      'Sadece bu yazı kanalını görebilenler takip edilir. 0 = tüm sunucu'), False)
        tk.Frame(card, bg=t['card'], height=self.px(12)).pack(fill='x')

        # presence mute
        card = self._section(body, L('Mute while in voice', 'Seste olunca sustur'))
        self._toggle(card, 'presence', L("Don't notify while this user is in voice",
                                         'Kullanıcı sesteyken bildirim gönderme'),
                     L("Recording continues, only the Telegram messages stop. Silent channels don't count.",
                       "Kayıt devam eder, sadece Telegram'a mesaj gitmez. Bildirimsiz kanallar sayılmaz."))
        tk.Frame(card, bg=t['divider'], height=1).pack(fill='x')
        self._field(card, 'PRESENCE_MUTE_USER', L('User', 'Kullanıcı'),
                    L('Discord username, display name or user ID', 'Discord kullanıcı adı, görünen adı ya da kullanıcı ID'),
                    False)
        tk.Frame(card, bg=t['card'], height=self.px(12)).pack(fill='x')

        # DPI: switch + the ciadpi strategy (editable, or searched with "Bul")
        card = self._section(body, 'DPI')
        self._toggle(card, 'dpi', L('Use DPI', 'DPI kullan'),
                     L("Gets around the block for this bot's Discord connection only",
                       'Engeli yalnızca bu botun Discord bağlantısı için aşar'))
        tk.Frame(card, bg=t['divider'], height=1).pack(fill='x')
        row = tk.Frame(card, bg=t['card'])
        row.pack(fill='x', padx=self.px(16), pady=(self.px(10), self.px(12)))
        top = tk.Frame(row, bg=t['card'])
        top.pack(fill='x')
        self._lbl(top, L('DPI setting', 'DPI ayarı')).pack(side='left')
        find = self._lbl(top, L('Find', 'Bul'), fg=self.accent, padx=self.px(8), pady=self.px(2), cursor='hand2')
        find.pack(side='right')
        find.bind('<Enter>', lambda e: find.configure(bg=t['hover']))
        find.bind('<Leave>', lambda e: find.configure(bg=t['card']))
        find.bind('<Button-1>', lambda e: self._find_strategy())
        box, entry, st = self._entry(row, False, False, L('None yet, "Find" searches for one that works here',
                                                          'Henüz yok, "Bul" ile bu hatta çalışanı ara'))
        entry.configure(font=self.f_mono)
        self.strategy_entry = (entry, st)
        self._set_strategy(self.state.get('dpi_strategy') or '')
        box.pack(fill='x', pady=(self.px(4), 0))
        self._lbl(row, L('ciadpi parameters. If it stops working on this line, "Find" again or edit it by hand.',
                         'ciadpi parametreleri. Bu hatta çalışmazsa "Bul" ile yeniden ara ya da elle değiştir.'),
                  font=self.f_small, fg=t['text3'], wraplength=self.px(self.WIDTH - 100)).pack(fill='x', pady=(self.px(3), 0))

        card = self._section(body, L('General', 'Genel'))
        self._toggle(card, 'notify', L('Notifications', 'Bildirimler'),
                     L("When off, events are recorded but not sent to Telegram",
                       "Kapalıyken olaylar kaydedilir, Telegram'a gönderilmez"))
        tk.Frame(card, bg=t['divider'], height=1).pack(fill='x')
        ok = self.state['autostart_ok']
        self._toggle(card, 'autostart', autostart_label(),
                     L('Starts in the tray when you sign in', 'Oturum açılınca tepside başlar') if ok
                     else L('Only available in the exe version', 'Sadece exe sürümünde ayarlanabilir'), enabled=ok)
        tk.Frame(card, bg=t['divider'], height=1).pack(fill='x')
        self._language_row(card, 'language', L('App language', 'Uygulama dili'))
        tk.Frame(card, bg=t['divider'], height=1).pack(fill='x')
        self._language_row(card, 'telegram_language', L('Telegram language', 'Telegram dili'))
        tk.Frame(card, bg=t['divider'], height=1).pack(fill='x')
        self._timezone_row(card)
        tk.Frame(body, bg=t['window'], height=self.px(4)).pack(fill='x')

    def _chosen_language(self, key):
        if key == 'language':
            return i18n.resolve(self.flags['language'])
        return i18n.resolve_tg(self.flags['telegram_language'], self.flags['language'])  # '' follows the app

    def _paint_languages(self):
        t = self.t
        for (key, code), b in self._lang_btns.items():
            on = code == self._chosen_language(key)
            b.configure(bg=self.accent if on else t['field'], fg=t['knob_on'] if on else t['text'])

    def _language_row(self, parent, key, title):
        """A language choice (one option per language, the chosen one highlighted). Applied on Save.
        key 'language' (app) or 'telegram_language' (Telegram; until picked it follows the app language)."""
        t, P = self.t, self.px(16)
        row = tk.Frame(parent, bg=t['card'])
        row.pack(fill='x', padx=P, pady=self.px(10))
        self._lbl(row, title).pack(side='left')
        opts = tk.Frame(row, bg=t['card'])
        opts.pack(side='right')

        def pick(code):
            self.flags[key] = code
            self._paint_languages()
        for code, name in i18n.LANGS:
            b = tk.Label(opts, text=name, font=self.f_small, padx=self.px(12), pady=self.px(4), bd=0, cursor='hand2',
                         highlightthickness=1, highlightbackground=t['border'])
            b.pack(side='left', padx=(self.px(6), 0))
            b.bind('<Button-1>', lambda e, c=code: pick(c))
            self._lang_btns[(key, code)] = b
        self._paint_languages()

    # ---- time zone: a button with a drop-down list --------------------------------------------
    @staticmethod
    def _zone_text(choice):
        name = timeutil.resolve_zone(choice)
        city, off = timeutil.zone_city(name), timeutil.utc_offset_text(name)
        text = city if city == off else f"{city} · {off}"
        return L(f"Computer's ({text})", f"Bilgisayarınki ({text})") if not choice else text

    def _timezone_row(self, parent):
        """Time zone of every time shown (Telegram, log, panel). Stored data is not changed. Applied on Save."""
        t, P = self.t, self.px(16)
        row = tk.Frame(parent, bg=t['card'])
        row.pack(fill='x', padx=P, pady=self.px(10))
        self._lbl(row, L('Time zone', 'Saat dilimi')).pack(side='left')
        b = tk.Label(row, text=self._zone_text(self.flags['timezone']) + '  ▾', font=self.f_small, bg=t['field'],
                     fg=t['text'], padx=self.px(12), pady=self.px(4), bd=0, cursor='hand2', highlightthickness=1,
                     highlightbackground=t['border'])
        b.pack(side='right')
        b.bind('<Button-1>', lambda e: self._close_zone_list() if self._zone_pop else self._open_zone_list(b))
        self._zone_btn = b

    def _in_zone_list(self, widget):
        return self._zone_pop is not None and str(widget).startswith(str(self._zone_pop))

    def _close_zone_list(self):
        if self._zone_pop is not None:
            try:
                self._zone_pop.destroy()
            except tk.TclError:
                pass
        self._zone_pop = None

    def _open_zone_list(self, anchor):
        t = self.t
        zones = [z for z in timeutil.ZONES if timeutil._zone(z) is not None]
        zones.sort(key=lambda z: (timeutil.zone_offset_minutes(z), timeutil.zone_city(z)))
        options = [''] + zones
        pop = self._zone_pop = tk.Toplevel(self.win)
        pop.overrideredirect(True)
        pop.attributes('-topmost', True)
        pop.configure(bg=t['border'])
        frame = tk.Frame(pop, bg=t['field'])
        frame.pack(fill='both', expand=True, padx=1, pady=1)
        rows = min(12, len(options))
        lb = tk.Listbox(frame, height=rows, font=self.f_small, bg=t['field'], fg=t['text'], bd=0,
                        highlightthickness=0, activestyle='none', selectbackground=self.accent,
                        selectforeground=t['knob_on'], exportselection=False)
        sb = ThinScrollbar(frame, lb.yview, t, self.scale, t['field'])
        lb.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y')
        lb.pack(side='left', fill='both', expand=True, padx=(self.px(6), 0), pady=self.px(4))
        for z in options:
            lb.insert('end', ' ' + self._zone_text(z))
        current = options.index(self.flags['timezone']) if self.flags['timezone'] in options else 0
        lb.selection_set(current)
        lb.see(current)

        def pick(_e=None):
            sel = lb.curselection()
            if sel:
                self.flags['timezone'] = options[sel[0]]
                self._zone_btn.configure(text=self._zone_text(self.flags['timezone']) + '  ▾')
            self._close_zone_list()
        lb.bind('<ButtonRelease-1>', pick)
        lb.bind('<Return>', pick)
        lb.bind('<Escape>', lambda e: self._close_zone_list())
        lb.bind('<FocusOut>', lambda e: self.win.after(150, lambda: self._close_zone_list()
                                                       if self._zone_pop is pop and pop.focus_get() is None else None))
        pop.update_idletasks()
        width = max(anchor.winfo_width(), self.px(260))
        height = pop.winfo_reqheight()
        x = anchor.winfo_rootx() + anchor.winfo_width() - width
        y = anchor.winfo_rooty() + anchor.winfo_height() + self.px(2)
        left, top, right, bottom = work_area()
        if y + height > bottom:                                   # no room below: open upwards
            y = anchor.winfo_rooty() - height - self.px(2)
        pop.geometry(f'{width}x{height}+{max(left, x)}+{y}')
        lb.focus_set()

    def _set_strategy(self, value):
        entry, st = self.strategy_entry
        if not value:
            return
        entry.delete(0, 'end')
        st['ph'] = False
        entry.configure(fg=self.t['text'], show='')
        entry.insert(0, value)

    def _find_strategy(self):
        def done(result):
            if self.win is None or not result:
                return
            self._set_strategy(result['strategy'])
            self.flags['dpi'] = True
            self._switches['dpi'].configure(image=self._imgs['on'])
        DpiSetupDialog(self.root, done, mode='search', theme_override=self.theme_override,
                       finder_factory=self.finder_factory)

    def _save(self):
        changes = {k: v for k, v in ((k, self._value(es)) for k, es in self.entries.items()) if v}
        rows = []
        for rec in self.banned:
            value = self._value(rec['entry'])
            if value:
                rows.append(('new', value))
            elif rec['saved'] is not None:
                rows.append(('keep', rec['saved']))
        error = self.on_save(changes, rows, dict(self.flags, dpi_strategy=self._value(self.strategy_entry)))
        if error:
            self.w_error.configure(text=error)
            if not self.w_error.winfo_ismapped():
                self.w_error.pack(side='top', fill='x', pady=(0, self.px(8)))
            self._fit()
        else:
            self.close()


# --- app -------------------------------------------------------------------------
class TrayApp:
    def __init__(self):
        import pystray
        import settings as settings_mod
        from app import BotSupervisor
        from tray_icons import tray_image
        self.pystray, self.settings_mod, self.tray_image = pystray, settings_mod, tray_image
        self.settings, self.new_pc = settings_mod.prepare_for_this_pc()
        i18n.set_lang(self.settings.get('language', ''))
        i18n.set_tg_lang(self.settings.get('telegram_language', ''))
        timeutil.set_timezone(self.settings.get('timezone', ''))
        logging.getLogger('tray').info(LL('Time zone: %s (%s)', 'Saat dilimi: %s (%s)'), timeutil.zone_name(),
                                       timeutil.utc_offset_text())
        self.q = queue.Queue()
        self.root = tk.Tk()
        self.root.withdraw()
        # windowed exe: no stderr, so route Tk callback errors to the log (and from there to alerts)
        self.root.report_callback_exception = lambda *exc: logging.getLogger('tray').error(
            LL('Panel error', 'Panel hatası'), exc_info=exc)
        self.status = {'state': 'starting', 'use_dpi': self.settings['dpi_enabled']}
        self.panel = Panel(self.root, {
            'dpi': self.set_dpi, 'notify': self.set_notify, 'logs': self.open_logs,
            'restart': self.restart, 'quit': self.quit, 'settings': self.open_settings,
        })
        self.settings_win = SettingsWindow(self.root, self._settings_state, self.save_settings)
        self.dpi_dialog = None
        self.core_started = False
        self.supervisor = BotSupervisor(self.settings['dpi_enabled'],
                                        on_state=lambda s, d: self.q.put(('state', s, d)),
                                        on_mute=lambda until: self.q.put(('mute', until)))
        self._poll_now = threading.Event()
        self._quitting = False
        self.icon = pystray.Icon('DiscordTracker', tray_image('starting', taskbar_light_theme()), app_name(),
                                 menu=self._menu())

    def _menu(self):
        M, I = self.pystray.Menu, self.pystray.MenuItem
        return M(
            I(L('Open panel', 'Paneli aç'), lambda: self.q.put(('toggle_panel',)), default=True),
            I(L('Settings…', 'Ayarlar…'), lambda: self.q.put(('settings',))),
            M.SEPARATOR,
            I('DPI', lambda: self.set_dpi(not self.settings['dpi_enabled']),
              checked=lambda item: self.settings['dpi_enabled']),
            I(L('Notifications', 'Bildirimler'), lambda: self.set_notify(self.status.get('muted_until') is not None),
              checked=lambda item: self.status.get('muted_until') is None),
            I(autostart_label(), self.toggle_autostart, checked=lambda item: self.settings_mod.autostart_enabled(),
              enabled=self.settings_mod.autostart_command() is not None),
            M.SEPARATOR,
            I(L('Open logs', 'Logları aç'), self.open_logs),
            I(L('Restart', 'Yeniden başlat'), self.restart),
            I(L('Quit', 'Çıkış'), self.quit),
        )

    # ---- actions (any thread) ---------------------------------------------------------
    def set_dpi(self, enabled):
        if enabled and not self.settings['dpi_strategy']:
            self.q.put(('dpi_search',))                 # nothing to run with yet: search first
            return
        self.settings['dpi_enabled'] = bool(enabled)
        self.settings_mod.save(self.settings)
        self.status['use_dpi'] = bool(enabled)
        self.supervisor.use_dpi = bool(enabled)         # restart() is a no-op until the core has started
        self.supervisor.restart(use_dpi=bool(enabled))
        self.icon.update_menu()

    def set_notify(self, enabled):
        def work():
            try:
                self.supervisor.set_notifications(bool(enabled))
            except Exception:
                pass
            self._poll_now.set()
        threading.Thread(target=work, daemon=True).start()

    def toggle_autostart(self):
        try:
            self.settings_mod.set_autostart(not self.settings_mod.autostart_enabled())
        except Exception as e:
            message_box(L('Could not set', 'Ayarlanamadı') + f': {autostart_label()}\n{e}' if MAC else
                        L('Start with Windows could not be set', 'Windows ile başlatma ayarlanamadı') + f':\n{e}',
                        error=True)
        self.icon.update_menu()

    def open_logs(self):
        from paths import LOG_FILE
        try:
            open_path(LOG_FILE)
        except OSError:
            open_path(os.path.dirname(LOG_FILE))

    def restart(self):
        self.supervisor.restart()

    # ---- DPI setup (Tk thread) ---------------------------------------------------------------
    def open_dpi_search(self):
        """DPI switched on (panel/menu) while no strategy is known: search, then switch on."""
        if self.dpi_dialog is not None and not self.dpi_dialog.closed:
            self.dpi_dialog.win.lift()
            return
        if self.panel.visible:
            self.panel.hide()

        def done(result):
            self.dpi_dialog = None
            if result and result['strategy']:
                self.settings.update(dpi_strategy=result['strategy'], dpi_setup_done=True)
                self.set_dpi(True)
        self.dpi_dialog = DpiSetupDialog(self.root, done, mode='search')

    def _first_run_dpi(self):
        """First start on this PC: ask about DPI (and search) before the bot core starts."""
        def done(result):
            self.dpi_dialog = None
            use = bool(result and result['use_dpi'] and result['strategy'])
            self.settings.update(dpi_enabled=use, dpi_strategy=result['strategy'] if use else '',
                                 dpi_setup_done=True)
            self.settings_mod.save(self.settings)
            logging.getLogger('tray').info(LL('First setup: DPI %s%s', 'İlk kurulum: DPI %s%s'),
                                           LL('on', 'açık') if use else LL('off', 'kapalı'),
                                           f" ({self.settings['dpi_strategy']})" if use else '')
            self.status['use_dpi'] = use
            self.supervisor.use_dpi = use
            self.icon.update_menu()
            self._start_core()
        self.dpi_dialog = DpiSetupDialog(self.root, done, mode='ask')

    def _start_core(self):
        if self.core_started or self._quitting:
            return
        self.core_started = True
        self.supervisor.start()
        threading.Thread(target=self._poller, name='status-poller', daemon=True).start()
        try:
            from app import load_config
            load_config()
        except SystemExit:
            self.open_settings()                        # first run / missing values: ask for them right away

    # ---- settings window (Tk thread) --------------------------------------------------------
    def open_settings(self):
        if self.panel.visible:
            self.panel.hide()
        self.settings_win.show()

    def _settings_state(self):
        import secrets_store
        from app import split_ids
        try:
            banned = split_ids(secrets_store.load().get('BANNED_CHANNEL_ID', ''))
        except (OSError, ValueError):
            banned = []
        return {'saved': secrets_store.saved_keys(), 'banned_count': len(banned),
                'dpi': self.settings['dpi_enabled'], 'notify': self.status.get('muted_until') is None,
                'autostart': self.settings_mod.autostart_enabled(),
                'autostart_ok': self.settings_mod.autostart_command() is not None,
                'presence': self.settings['presence_mute_enabled'], 'dpi_strategy': self.settings['dpi_strategy'],
                'status_notify': self.settings.get('status_notify_enabled', True),
                'language': self.settings.get('language', ''),
                'telegram_language': self.settings.get('telegram_language', ''),
                'timezone': self.settings.get('timezone', '')}

    def save_settings(self, changes, banned_rows, flags):
        import secrets_store
        from app import parse_config, split_ids
        try:
            current = secrets_store.load()
        except (OSError, ValueError):
            current = {}                                  # unreadable store: everything must be re-entered
        changes = dict(changes)
        old_banned = split_ids(current.get('BANNED_CHANNEL_ID', ''))
        new_banned = [old_banned[v] if kind == 'keep' else v for kind, v in banned_rows
                      if kind == 'new' or v < len(old_banned)]
        if new_banned != old_banned:
            changes['BANNED_CHANNEL_ID'] = ','.join(new_banned)
        merged = dict(current, **changes)
        try:
            parse_config(merged)
        except ValueError as e:
            return str(e)
        if len(set(new_banned)) != len(new_banned):
            return L('The same channel ID was entered twice.', 'Aynı kanal ID iki kez girilmiş.')
        if flags['presence'] and not str(merged.get('PRESENCE_MUTE_USER') or '').strip():
            return L('Enter a username or ID for "Mute while in voice".',
                     'Sesteyken susturma için kullanıcı adı ya da ID gir.')
        strategy = ' '.join(str(flags.get('dpi_strategy', self.settings['dpi_strategy']) or '').split())
        if flags['dpi'] and not strategy:
            return L("The DPI setting can't be empty while DPI is on. \"Find\" searches for one that works here.",
                     'DPI açıkken DPI ayarı boş olamaz. "Bul" ile bu hatta çalışanı ara.')
        if changes:
            try:
                secrets_store.save(merged)
            except OSError as e:
                return L('Could not save', 'Kaydedilemedi') + f': {e.strerror or e}'
            logging.getLogger('tray').info(LL('Settings updated: %s', 'Ayarlar güncellendi: %s'), ', '.join(sorted(changes)))
        if flags['autostart'] != self.settings_mod.autostart_enabled():
            try:
                self.settings_mod.set_autostart(flags['autostart'])
            except Exception as e:
                if MAC:
                    return L('Could not set', 'Ayarlanamadı') + f': {autostart_label()}: {e}'
                return L('Start with Windows could not be set', 'Windows ile başlatma ayarlanamadı') + f': {e}'
        if flags['notify'] != (self.status.get('muted_until') is None):
            self.status['muted_until'] = None if flags['notify'] else _FOREVER
            self.set_notify(flags['notify'])
        # presence mute applies live, no restart needed
        if 'PRESENCE_MUTE_USER' in changes:
            self.supervisor._presence_name = merged['PRESENCE_MUTE_USER'].strip()
        if flags['presence'] != self.settings['presence_mute_enabled']:
            self.supervisor.set_presence_mute(flags['presence'])
        status_notify = bool(flags.get('status_notify', self.settings.get('status_notify_enabled', True)))
        if status_notify != self.settings.get('status_notify_enabled', True):
            self.supervisor.set_status_notify(status_notify)          # live, no restart
        dpi_changed = flags['dpi'] != self.settings['dpi_enabled'] or (
            flags['dpi'] and strategy != self.settings['dpi_strategy'])
        if strategy != self.settings['dpi_strategy']:
            logging.getLogger('tray').info(LL('DPI setting changed: %s', 'DPI ayarı değişti: %s'), strategy or LL('(empty)', '(boş)'))
        language = flags.get('language', self.settings.get('language', ''))
        tg_language = flags.get('telegram_language', self.settings.get('telegram_language', ''))
        zone = flags.get('timezone', self.settings.get('timezone', ''))
        zone_changed = timeutil.resolve_zone(zone) != timeutil.zone_name()
        lang_changed = i18n.resolve(language) != i18n.lang()
        tg_changed = i18n.resolve_tg(tg_language, language) != i18n.tg_lang()
        self.settings.update(dpi_enabled=flags['dpi'], presence_mute_enabled=flags['presence'],
                             status_notify_enabled=status_notify, dpi_strategy=strategy, dpi_setup_done=True,
                             language=language, telegram_language=tg_language, timezone=zone)
        self.settings_mod.save(self.settings)
        self.status.update(use_dpi=flags['dpi'], presence_enabled=flags['presence'])
        self.supervisor.use_dpi = flags['dpi']
        if set(changes) - {'PRESENCE_MUTE_USER'} or dpi_changed or self.status.get('state') == 'error':
            self.supervisor.restart(use_dpi=flags['dpi'])
        if lang_changed:
            i18n.set_lang(language)
            logging.getLogger('tray').info(LL('App language: %s', 'Uygulama dili: %s'), i18n.lang())
            self.icon.menu = self._menu()                    # pystray keeps the old texts otherwise
            self.icon.title = f"{app_name()} · {state_text(self.status.get('state', 'starting'))}"
        i18n.set_tg_lang(tg_language)
        if tg_changed:
            logging.getLogger('tray').info(LL('Telegram language: %s', 'Telegram dili: %s'), i18n.tg_lang())
            self.supervisor.refresh_language()               # Telegram command menu
        timeutil.set_timezone(zone)                          # no restart: every time is formatted when shown
        if zone_changed:
            logging.getLogger('tray').info(LL('Time zone: %s (%s)', 'Saat dilimi: %s (%s)'), timeutil.zone_name(),
                                           timeutil.utc_offset_text())
        self._poll_now.set()
        self.icon.update_menu()
        return None

    def quit(self):
        if self._quitting:
            return
        self._quitting = True

        def work():
            self.supervisor.stop()
            self.q.put(('quit',))
        threading.Thread(target=work, daemon=True).start()

    # ---- threads ---------------------------------------------------------------------
    def _poller(self):
        """Fetch status every second while the panel is open. While it is closed nothing is polled: the
        supervisor pushes state changes (on_state) and /sessiz changes (on_mute); _poll_now wakes this up."""
        while not self._quitting:
            self.q.put(('status', self.supervisor.status()))
            self._poll_now.wait(1.0 if self.panel.visible else None)
            self._poll_now.clear()

    def _pump(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == 'state':
                    self.status.update(state=item[1], detail=item[2])
                    self.icon.icon = self.tray_image(item[1], taskbar_light_theme())
                    self.icon.title = f"{app_name()} · {state_text(item[1])}"
                    self.panel.update_status(self.status)
                elif kind == 'status':
                    self.status.update(item[1])
                    self.panel.update_status(self.status)
                elif kind == 'mute':
                    if item[1] != self.status.get('muted_until'):
                        self.status['muted_until'] = item[1]
                        self.panel.update_status(self.status)
                        self.icon.update_menu()          # the "Bildirimler" check mark
                elif kind == 'toggle_panel':
                    self.panel.toggle()
                    if self.panel.visible:
                        self._poll_now.set()
                elif kind == 'settings':
                    self.open_settings()
                elif kind == 'dpi_search':
                    self.open_dpi_search()
                elif kind == 'quit':
                    self.icon.stop()
                    self.root.destroy()
                    return
        except queue.Empty:
            pass
        self.root.after(250 if self.panel.visible else 500, self._pump)

    def run(self):
        if self.settings_mod.autostart_command() is not None and not self.settings['autostart_initialized']:
            try:
                self.settings_mod.set_autostart(True)          # owner chose "on by default"
            except Exception:
                pass
            self.settings['autostart_initialized'] = True
            self.settings_mod.save(self.settings)
        try:
            self.settings_mod.repair_autostart()               # exe moved -> point the Run value at this copy
        except Exception:
            logging.getLogger('tray').warning(LL('Start-with-Windows entry could not be updated',
                                                 'Windows ile başlatma kaydı güncellenemedi'), exc_info=True)
        if MAC:
            self.icon.run_detached()
            self.root.createcommand('::tk::mac::Quit', self.quit)          # Cmd+Q / app menu Quit
        else:
            threading.Thread(target=self.icon.run, name='tray-icon', daemon=True).start()
        self.root.after(250, self._pump)
        if self.settings['dpi_setup_done']:
            self._start_core()
        else:
            self._first_run_dpi()                        # new PC: DPI question (and search) before the bot starts
        self.root.mainloop()


# --- demo (visual checks without Discord) ---------------------------------------------
def run_demo(theme, many, screenshot):
    from datetime import timedelta
    import timeutil
    root = tk.Tk()
    root.withdraw()
    noop = {k: (lambda *a: None) for k in ('dpi', 'notify', 'logs', 'restart', 'quit')}
    panel = Panel(root, noop, theme_override=theme)
    people = [
        {'name': 'alex', 'voice_sec': 3900, 'estimated': False, 'stream_sec': 1210, 'camera_sec': 300,
         'streaming': True, 'camera': True, 'status': 'online'},
        {'name': 'sam', 'voice_sec': 735, 'estimated': True, 'stream_sec': None, 'camera_sec': 190,
         'streaming': False, 'camera': True, 'status': 'idle'},
    ]
    voice = [{'name': 'Gaming', 'afk': False, 'people': people},
             {'name': 'Away room', 'afk': True, 'people': [
                 {'name': 'jordan', 'voice_sec': 7800, 'estimated': False, 'stream_sec': None, 'camera_sec': None,
                  'streaming': False, 'camera': False, 'status': 'dnd'}]}]
    if many:
        voice[0]['people'] = people + [
            {'name': f'a_very_long_user_name_{i}_xxxxxxxxxxxxxxxx', 'voice_sec': 60 * i, 'estimated': False,
             'stream_sec': None, 'camera_sec': None, 'streaming': False, 'camera': False} for i in range(1, 15)]
    panel.update_status({
        'state': 'connected', 'detail': '', 'use_dpi': True, 'latency_ms': 84, 'guild_ok': True,
        'uptime_sec': 8040, 'dpi_procs': {'ciadpi': True, 'sing-box': True},
        'muted_until': timeutil.now() + timedelta(minutes=30) if many else None, 'voice': voice,
        'presence_enabled': not many, 'presence_muted_by': None if many else 'alex',
        'online': {'total': 4, 'online': 2, 'idle': 1, 'dnd': 1, 'people': [
            {'name': 'alex', 'status': 'online'}, {'name': 'sam', 'status': 'online'},
            {'name': 'jordan', 'status': 'dnd'}, {'name': 'taylor', 'status': 'idle'}]
            + ([{'name': f'user{i}', 'status': 'online'} for i in range(9)] if many else [])}})
    panel.show()

    def shoot():
        if screenshot:
            from PIL import ImageGrab
            w = panel.win
            pad = panel.px(14)
            box = (w.winfo_rootx() - pad, w.winfo_rooty() - pad, w.winfo_rootx() + w.winfo_width() + pad,
                   w.winfo_rooty() + w.winfo_height() + pad)
            ImageGrab.grab(bbox=box, all_screens=True).save(screenshot)
            print('saved', screenshot, box)
        root.destroy()
    root.after(1200, shoot)
    root.mainloop()


def _grab_window(win, path):
    """Screenshot of a titled window (demo only)."""
    if MAC:
        import subprocess
        bar = 28                                               # title bar above winfo_rooty
        x, y = win.winfo_rootx(), win.winfo_rooty() - bar
        subprocess.run(['screencapture', '-x', '-R', f'{x},{y},{win.winfo_width()},{win.winfo_height() + bar}', path])
        print('saved', path)
        return
    from PIL import ImageGrab
    rect = wintypes.RECT()
    hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
    # DWMWA_EXTENDED_FRAME_BOUNDS: the visible frame, without the invisible resize borders GetWindowRect includes
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) != 0:
        ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
    ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom), all_screens=True).save(path)
    print('saved', path)


def run_settings_demo(theme, saved, screenshot):
    root = tk.Tk()
    root.withdraw()
    keys = (set(FIELDS) | {'PRESENCE_MUTE_USER'}) if saved else {'DISCORD_TOKEN', 'TELEGRAM_TOKEN'}
    state = {'saved': keys, 'banned_count': 3 if saved else 0, 'dpi': saved, 'notify': True, 'autostart': True,
             'autostart_ok': True, 'presence': saved, 'dpi_strategy': '-r 1+s' if saved else '', 'status_notify': True,
             'timezone': 'Europe/Berlin' if saved else ''}

    def on_save(changes, rows, flags):
        print('demo save:', sorted(changes), rows, flags)
        return None if saved else L('Missing settings: Telegram chat ID, Server ID',
                                    'Ayarlar eksik: Telegram sohbet ID, Sunucu ID')
    win = SettingsWindow(root, lambda: state, on_save, theme_override=theme)
    win.show()
    if not saved:
        root.after(300, win._save)                      # show the validation message too
        root.after(500, win._add_banned)                # and an empty new row

    def shoot():
        if screenshot:
            _grab_window(win.win, screenshot)
        root.destroy()
    root.after(1500, shoot)
    root.mainloop()


class _DemoFinder:
    """Stand-in for dpi_finder.StrategyFinder in demos: 78 strategies, fixed outcome."""

    def __init__(self, outcome, on_progress, cancel, stop_at=11):
        self.strategies = ['-r 1+s', '-a2 -o1 -s4 -s6',
                           '--proto udp --udp-fake 5 --auto none --proto tls,http --tlsrec 9+n --oob 9+ne '
                           '--oob-data \\x48 --auto none'] + [f'-d{i}+s -s{i * 2}+s -a1' for i in range(75)]
        self.outcome, self.on_progress, self.cancel, self.stop_at = outcome, on_progress, cancel, stop_at

    def run(self, start_index=0):
        for i in range(start_index, len(self.strategies)):
            if self.cancel.is_set():
                return None
            self.on_progress(i, len(self.strategies), self.strategies[i])
            if self.outcome == 'search' and i == self.stop_at:
                self.cancel.wait()
                return None
            if self.outcome == 'found' and i == 2:
                return i, self.strategies[i]
            if self.outcome != 'none':
                time.sleep(0.05)
        return None


def run_dpi_demo(theme, stage, screenshot):
    """--demo dark|light --dpi ask|search|found|none: the DPI dialog with a fake finder."""
    root = tk.Tk()
    root.withdraw()
    outcome = 'found' if stage == 'ask' else stage
    dialog = DpiSetupDialog(root, lambda r: print('demo dpi result:', r), mode='ask', theme_override=theme,
                            finder_factory=lambda on_progress, cancel: _DemoFinder(outcome, on_progress, cancel))
    if stage != 'ask':
        root.after(200, lambda: dialog._start_search(0))

    def shoot():
        if screenshot:
            _grab_window(dialog.win, screenshot)
        dialog.cancel.set()
        root.destroy()
    root.after(1800, shoot)
    root.mainloop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', choices=['dark', 'light'])
    parser.add_argument('--many', action='store_true')
    parser.add_argument('--settings', action='store_true', help='demo the settings window instead of the panel')
    parser.add_argument('--saved', action='store_true', help='settings demo: show fields as already saved')
    parser.add_argument('--dpi', choices=['ask', 'search', 'found', 'none'], help='demo the DPI dialog')
    parser.add_argument('--screenshot')
    parser.add_argument('--lang', choices=['en', 'tr'], help='demo: UI language (default: the saved choice)')
    args = parser.parse_args()
    set_dpi_awareness()
    import settings as settings_mod
    i18n.set_lang(args.lang or settings_mod.load().get('language', ''))
    i18n.set_tg_lang(settings_mod.load().get('telegram_language', ''))
    timeutil.set_timezone(settings_mod.load().get('timezone', ''))
    if args.demo and args.dpi:
        run_dpi_demo(args.demo, args.dpi, args.screenshot)
        return
    if args.demo and args.settings:
        run_settings_demo(args.demo, args.saved, args.screenshot)
        return
    if args.demo:
        run_demo(args.demo, args.many, args.screenshot)
        return
    from app import acquire_single_instance, setup_logging
    if not acquire_single_instance():
        message_box(L('Discord Tracker is already running (tray or console).',
                      'Discord Tracker zaten çalışıyor (tepsi ya da konsol).'))
        return
    setup_logging()
    threading.excepthook = lambda a: logging.getLogger('tray').error(
        LL('Thread error (%s)', 'İş parçacığı hatası (%s)'), a.thread.name if a.thread else '?',
        exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    TrayApp().run()


if __name__ == '__main__':
    main()
