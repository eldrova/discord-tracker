"""Tray / exe icon drawing (Pillow). Glyph: three voice bars; a status dot in the corner.

Drawn at 4x and downsampled for clean edges at tray sizes.
"""
from PIL import Image, ImageDraw

# Windows 11 semantic colours (dark taskbar / light taskbar)
STATUS_COLORS = {
    'connected':    ('#6CCB5F', '#0F7B0F'),
    'starting':     ('#FCE100', '#9D5D00'),
    'reconnecting': ('#FCE100', '#9D5D00'),
    'waiting':      ('#FCE100', '#9D5D00'),
    'error':        ('#FF99A4', '#C42B1C'),
    'stopped':      ('#9A9A9A', '#7A7A7A'),
}


def _bars(draw, s, color, box):
    """Three rounded vertical bars inside box (x0, y0, x1, y1), middle one tallest."""
    x0, y0, x1, y1 = box
    w = x1 - x0
    bar_w = w * 0.2
    gap = (w - 3 * bar_w) / 2
    heights = (0.55, 1.0, 0.72)
    cy = (y0 + y1) / 2
    for i, hf in enumerate(heights):
        bx = x0 + i * (bar_w + gap)
        h = (y1 - y0) * hf
        draw.rounded_rectangle((bx, cy - h / 2, bx + bar_w, cy + h / 2), radius=bar_w / 2, fill=color)


def tray_image(state, light_taskbar=False, size=64):
    s = size * 4
    img = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    glyph = '#1C1C1C' if light_taskbar else '#FFFFFF'
    _bars(d, s, glyph, (s * 0.12, s * 0.14, s * 0.70, s * 0.80))
    # status dot, with a ring in the taskbar colour so it reads on top of the bars
    dot = STATUS_COLORS.get(state, STATUS_COLORS['stopped'])[1 if light_taskbar else 0]
    ring = '#F3F3F3' if light_taskbar else '#1C1C1C'
    r = s * 0.20
    cx, cy = s * 0.76, s * 0.76
    d.ellipse((cx - r - s * 0.05, cy - r - s * 0.05, cx + r + s * 0.05, cy + r + s * 0.05), fill=ring)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=dot)
    return img.resize((size, size), Image.LANCZOS)


def app_icon_image(size=256):
    """Exe icon: white bars on a dark rounded square."""
    s = size * 4
    img = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((s * 0.04, s * 0.04, s * 0.96, s * 0.96), radius=s * 0.22, fill='#202020')
    _bars(d, s, '#FFFFFF', (s * 0.27, s * 0.24, s * 0.73, s * 0.76))
    return img.resize((size, size), Image.LANCZOS)


def write_ico(path):
    img = app_icon_image(256)
    img.save(path, format='ICO', sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
