"""Claude Manager UI drawing (Pillow): line icons, agent badges, cards, pills, bars, charts.

Termux:GUI 0.1.6 cannot set background colors on LinearLayout/TextView, so every "pretty"
part (cards, icons, image buttons, charts) is drawn here as a 1080 px wide PNG and shown in
an ImageView. Every public function returns an RGB Image.
"""
import functools
import math
import os

from PIL import Image, ImageDraw, ImageFont

VERSION = "2.0.3"                       # bump when the style changes (part of the image cache hash)
DESIGN_W = 1080                          # design width (px); the GUI scales for other screens
DIR = os.path.dirname(os.path.abspath(__file__))

# ---------- palette ----------
BG = (11, 13, 18)
NAVBG = (16, 19, 26)
SURF = (20, 24, 33)
SURF2 = (29, 34, 45)
BORDER = (38, 44, 58)
TEXT = (232, 234, 240)
MUTED = (154, 163, 178)
DIM = (104, 112, 128)
ORANGE = (217, 119, 87)               # Claude
VIOLET = (139, 92, 246)
BLUE = (59, 130, 246)
GREEN = (34, 197, 94)
AMBER = (245, 158, 11)
RED = (239, 68, 68)
CYAN = (6, 182, 212)
PINK = (236, 72, 153)
TEAL = (20, 184, 166)
WHITE = (255, 255, 255)

COLORS = {"orange": ORANGE, "violet": VIOLET, "blue": BLUE, "green": GREEN, "amber": AMBER,
         "red": RED, "cyan": CYAN, "pink": PINK, "teal": TEAL, "muted": MUTED, "dim": DIM,
         "text": TEXT, "white": WHITE}

M = 28            # outer left/right margin
G = 20            # gap between cards
R = 34            # card radius


def color(w):
    """Color name, '#rrggbb' or tuple -> RGB tuple."""
    if w is None:
        return TEXT
    if isinstance(w, (tuple, list)):
        return tuple(w[:3])
    if w.startswith("#"):
        return tuple(int(w[i:i + 2], 16) for i in (1, 3, 5))
    return COLORS.get(w, TEXT)


def mix(a, b, t):
    """t=0 -> a, t=1 -> b."""
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def tint(c, t=0.22, basis=SURF):
    """Color c faded onto the background (for pill/badge backgrounds)."""
    return mix(basis, c, t)


# ---------- fonts ----------
_FONT = [os.path.join(DIR, "fonts", "Roboto.ttf"), "/proc/1/root/system/fonts/Roboto-Regular.ttf"]
_DEJAVU = "/usr/share/fonts/truetype/dejavu/DejaVuSans{}.ttf"


@functools.lru_cache(maxsize=96)
def font(size, heavy=400):
    for p in _FONT:
        try:
            f = ImageFont.truetype(p, size)
        except OSError:
            continue
        try:
            f.set_variation_by_axes([heavy, 100, 0])       # variable Roboto: wght, wdth, ital
        except Exception:
            pass
        return f
    try:
        return ImageFont.truetype(_DEJAVU.format("-Bold" if heavy >= 600 else ""), size)
    except OSError:
        return ImageFont.load_default()


_EMOJI = None


def plain(text):
    """Strip emoji & symbols Roboto lacks (they would render as boxes)."""
    global _EMOJI
    if _EMOJI is None:
        import re
        _EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D\u20E3]+")
    return _EMOJI.sub("", str(text)).strip()


def fit(text, f, max_bytes, center=False):
    """Ellipsize text with … to fit max px (center=True: cut in the middle, good for paths)."""
    text = str(text)
    if max_bytes <= 0 or f.getlength(text) <= max_bytes:
        return text
    if center:
        left, right = text[:len(text) // 2], text[len(text) // 2:]
        while (left or right) and f.getlength(left + "…" + right) > max_bytes:
            if len(left) >= len(right):
                left = left[:-1]
            else:
                right = right[1:]
        return left + "…" + right
    while text and f.getlength(text + "…") > max_bytes:
        text = text[:-1]
    return text.rstrip() + "…"


# ---------- smooth shapes (supersampling) ----------
@functools.lru_cache(maxsize=256)
def _mask(w, h, r, ss=4):
    m = Image.new("L", (w * ss, h * ss), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, w * ss - 1, h * ss - 1], radius=r * ss, fill=255)
    return m.resize((w, h), Image.LANCZOS)


@functools.lru_cache(maxsize=64)
def _circle_mask(d, ss=4):
    m = Image.new("L", (d * ss, d * ss), 0)
    ImageDraw.Draw(m).ellipse([0, 0, d * ss - 1, d * ss - 1], fill=255)
    return m.resize((d, d), Image.LANCZOS)


@functools.lru_cache(maxsize=32)
def _gradient(w, h, angle=1):
    """Gradient mask 0..255; angle 0 = left->right, 1 = diagonal top-left->bottom-right."""
    n = 64
    m = Image.new("L", (n, n))
    if angle == 0:
        m.putdata([round(x / (n - 1) * 255) for y in range(n) for x in range(n)])
    else:
        m.putdata([round((x + y) / (2 * n - 2) * 255) for y in range(n) for x in range(n)])
    return m.resize((max(1, w), max(1, h)), Image.BILINEAR)


def rrect(im, box, r, fill, outline=None, breadth=2):
    x0, y0, x1, y1 = (round(v) for v in box)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return
    r = max(0, min(r, w // 2, h // 2))
    if outline is not None:
        im.paste(outline, (x0, y0, x1, y1), _mask(w, h, r))
        x0, y0, x1, y1 = x0 + breadth, y0 + breadth, x1 - breadth, y1 - breadth
        w, h, r = w - 2 * breadth, h - 2 * breadth, max(0, r - breadth)
    if isinstance(fill, Image.Image):
        im.paste(fill.resize((w, h)), (x0, y0), _mask(w, h, r))
    else:
        im.paste(fill, (x0, y0, x1, y1), _mask(w, h, r))


def gradient(w, h, c1, c2, angle=1):
    a = Image.new("RGB", (w, h), c1)
    b = Image.new("RGB", (w, h), c2)
    return Image.composite(b, a, _gradient(w, h, angle))


# ---------- line icons (24-unit grid, Lucide-like style) ----------
class Pen:
    def __init__(self, size, c, sw=2.0, ss=4):
        self.n = size * ss
        self.k = self.n / 24.0
        self.size = size
        self.img = Image.new("RGBA", (self.n, self.n), (0, 0, 0, 0))
        self.d = ImageDraw.Draw(self.img)
        self.c = tuple(c) + (255,) if len(c) == 3 else tuple(c)
        self.w = max(1, round(sw * self.k))

    def P(self, x, y):
        return (x * self.k, y * self.k)

    def _dot(self, x, y, r=None):
        r = self.w / 2 if r is None else r
        self.d.ellipse([x - r, y - r, x + r, y + r], fill=self.c)

    def line(self, *pts, close=False):
        q = [self.P(*p) for p in pts]
        if close:
            q.append(q[0])
        self.d.line(q, fill=self.c, width=self.w, joint="curve")
        if close:
            for x, y in q:
                self._dot(x, y)
        else:
            self._dot(*q[0])
            self._dot(*q[-1])

    def rounded(self, cx, cy, r, content=False):
        b = [(cx - r) * self.k, (cy - r) * self.k, (cx + r) * self.k, (cy + r) * self.k]
        if content:
            self.d.ellipse(b, fill=self.c)
        else:
            self.d.ellipse(b, outline=self.c, width=self.w)

    def draw_arc(self, cx, cy, r, a0, a1, ry=None, n=48):
        """Arc in degrees (0 = right, clockwise on screen)."""
        ry = r if ry is None else ry
        pts = [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * i / n)),
                cy + ry * math.sin(math.radians(a0 + (a1 - a0) * i / n))) for i in range(n + 1)]
        self.line(*pts)
        return pts

    def square(self, x0, y0, x1, y1, r=2, content=False):
        b = [x0 * self.k, y0 * self.k, x1 * self.k, y1 * self.k]
        r = max(0, min(r * self.k, (b[2] - b[0]) / 2 - 1, (b[3] - b[1]) / 2 - 1))
        if content:
            self.d.rounded_rectangle(b, radius=r, fill=self.c)
        else:
            self.d.rounded_rectangle(b, radius=r, outline=self.c, width=self.w)

    def poly(self, pts, content=True):
        if content:
            self.d.polygon([self.P(*p) for p in pts], fill=self.c)
            self.line(*pts, close=True)
        else:
            self.line(*pts, close=True)

    def round_off(self, cx, cy, r):
        b = [(cx - r) * self.k, (cy - r) * self.k, (cx + r) * self.k, (cy + r) * self.k]
        self.d.ellipse(b, fill=(0, 0, 0, 0))

    def done(self):
        return self.img.resize((self.size, self.size), Image.LANCZOS)


def _astroid(p, cx, cy, r, n=72):
    """4-point star with concave sides (sparkle)."""
    pts = [(cx + r * math.cos(t) ** 3, cy + r * math.sin(t) ** 3)
           for t in (2 * math.pi * i / n for i in range(n))]
    p.d.polygon([p.P(*q) for q in pts], fill=p.c)


def _bezier(a, c, b, n=16):
    return [((1 - t) ** 2 * a[0] + 2 * (1 - t) * t * c[0] + t * t * b[0],
             (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * c[1] + t * t * b[1])
            for t in (i / n for i in range(n + 1))]


def _i_dashboard(p):
    p.square(3, 3, 10.5, 12, 2); p.square(13.5, 3, 21, 8.5, 2)
    p.square(13.5, 11.5, 21, 21, 2); p.square(3, 15, 10.5, 21, 2)


def _i_terminal(p):
    p.square(2.5, 4, 21.5, 20, 3); p.line((7, 9.5), (10, 12), (7, 14.5)); p.line((12.5, 15), (17, 15))


def _i_bot(p):
    p.square(4, 8, 20, 20, 3.4); p.line((12, 8), (12, 4.8)); p.rounded(12, 3.6, 1.4, True)
    p.rounded(9, 13.8, 1.45, True); p.rounded(15, 13.8, 1.45, True)
    p.line((2, 13), (2, 16)); p.line((22, 13), (22, 16))


def _i_spark(p):
    for i in range(8):
        a = math.radians(i * 45 + 22.5)
        L = 9.4 if i % 2 == 0 else 7.2
        p.line((12 + 2.4 * math.cos(a), 12 + 2.4 * math.sin(a)), (12 + L * math.cos(a), 12 + L * math.sin(a)))


def _i_log(p):
    p.line((14, 2.5), (6.5, 2.5), (4.5, 4.5), (4.5, 19.5), (6.5, 21.5), (17.5, 21.5), (19.5, 19.5), (19.5, 8), (14, 2.5))
    p.line((14, 2.5), (14, 8), (19.5, 8)); p.line((8.5, 13), (15.5, 13)); p.line((8.5, 17), (13, 17))


def _i_cpu(p):
    p.square(5.5, 5.5, 18.5, 18.5, 2.4); p.square(9.4, 9.4, 14.6, 14.6, 1, True)
    for v in (9, 12, 15):
        p.line((v, 2), (v, 5.5)); p.line((v, 18.5), (v, 22)); p.line((2, v), (5.5, v)); p.line((18.5, v), (22, v))


def _i_plus(p):
    p.line((12, 5), (12, 19)); p.line((5, 12), (19, 12))


def _i_refresh(p):
    p.draw_arc(12, 12, 8.5, -15, 270); p.line((9, 0.8), (12, 3.5), (9, 6.2))


def _i_power(p):
    p.draw_arc(12, 13, 8.5, 305, 595); p.line((12, 2.5), (12, 11))


def _i_sparkles(p):
    _astroid(p, 10, 13.5, 8.5); _astroid(p, 18.5, 5.2, 3.8)


def _i_download(p):
    p.line((12, 3), (12, 15)); p.line((7.5, 10.5), (12, 15), (16.5, 10.5))
    p.line((3.5, 15.5), (3.5, 19), (5, 20.5), (19, 20.5), (20.5, 19), (20.5, 15.5))


def _i_eye(p):
    top = [(2 + 20 * t, 12 - 7.6 * math.sin(math.pi * t)) for t in (i / 32 for i in range(33))]
    bottom = [(22 - 20 * t, 12 + 7.6 * math.sin(math.pi * t)) for t in (i / 32 for i in range(1, 32))]
    p.line(*(top + bottom), close=True); p.rounded(12, 12, 3.2)


def _i_info(p):
    p.rounded(12, 12, 9.5); p.line((12, 11), (12, 16.5)); p.rounded(12, 7.6, 1.3, True)


def _i_pause(p):
    p.square(6, 4.5, 10, 19.5, 1.5, True); p.square(14, 4.5, 18, 19.5, 1.5, True)


def _i_play(p):
    p.poly([(7.5, 4.5), (19, 12), (7.5, 19.5)])


def _i_stop(p):
    p.rounded(12, 12, 9.5); p.square(8.7, 8.7, 15.3, 15.3, 1.4, True)


def _i_kill(p):
    pts = [(12 + 9.8 * math.cos(math.radians(22.5 + 45 * i)), 12 + 9.8 * math.sin(math.radians(22.5 + 45 * i)))
           for i in range(8)]
    p.line(*pts, close=True); p.line((9, 9), (15, 15)); p.line((15, 9), (9, 15))


def _i_gauge(p):
    p.draw_arc(12, 15, 9, 180, 360); p.line((12, 15), (16.5, 9.5)); p.rounded(12, 15, 1.7, True)
    p.line((3, 15), (3, 19)); p.line((21, 15), (21, 19))


def _i_tag(p):
    p.line((3, 3), (11.5, 3), (21, 12.5), (12.5, 21), (3, 11.5), close=True); p.rounded(7.6, 7.6, 1.5, True)


def _i_folder(p):
    p.line((3, 7), (3, 18.5), (4.6, 20), (19.4, 20), (21, 18.5), (21, 9.6), (19.4, 8), (12, 8),
            (10, 5), (4.6, 5), (3, 6.6), close=True)


def _i_database(p):
    p.draw_arc(12, 5.5, 8, 0, 360, ry=2.8)
    p.line((4, 5.5), (4, 18.5)); p.line((20, 5.5), (20, 18.5))
    p.draw_arc(12, 12, 8, 0, 180, ry=2.8); p.draw_arc(12, 18.5, 8, 0, 180, ry=2.8)


def _i_shield(p):
    right = [(12, 2.5), (20, 5.6), (20, 11)] + _bezier((20, 11), (20, 18), (12, 21.5))[1:]
    left = _bezier((12, 21.5), (4, 18), (4, 11))[1:] + [(4, 5.6)]
    p.line(*(right + left), close=True); p.line((8.8, 12), (11.2, 14.4), (15.4, 9.8))


def _i_plug(p):
    p.line((9, 2.5), (9, 7)); p.line((15, 2.5), (15, 7))
    p.line((5.5, 7), (18.5, 7), (18.5, 11), (17, 14), (14, 15.8), (10, 15.8), (7, 14), (5.5, 11), close=True)
    p.line((12, 15.8), (12, 21.5))


def _i_package(p):
    p.line((12, 2.5), (20.5, 7), (20.5, 17), (12, 21.5), (3.5, 17), (3.5, 7), close=True)
    p.line((3.5, 7), (12, 11.5), (20.5, 7)); p.line((12, 11.5), (12, 21.5))


def _i_book(p):
    p.line((4, 19.5), (4, 4.5), (5.5, 3), (20, 3), (20, 21), (5.5, 21), (4, 19.5), (5.5, 18), (20, 18))
    p.line((9, 8), (15.5, 8))


def _i_zap(p):
    p.poly([(13.5, 2), (4.5, 13.8), (11.2, 13.8), (10.2, 22), (19.5, 10.2), (12.8, 10.2)])


def _i_key(p):
    p.rounded(7.6, 15.6, 4.6); p.line((10.9, 12.3), (20.5, 2.7)); p.line((17, 6.2), (20, 9.2)); p.line((14.2, 9), (16.6, 11.4))


def _i_chart(p):
    p.square(4, 12.5, 8, 20.5, 1.2, True); p.square(10, 7.5, 14, 20.5, 1.2, True); p.square(16, 3.5, 20, 20.5, 1.2, True)


def _i_battery(p):
    p.square(2, 6.8, 19, 17.2, 2.8); p.square(20.2, 10, 22.2, 14, 0.9, True); p.square(4.7, 9.5, 12.5, 14.5, 1.1, True)


def _i_thermo(p):
    p.line((9.6, 14), (9.6, 5), (10.4, 3.2), (12, 2.5), (13.6, 3.2), (14.4, 5), (14.4, 14))
    p.draw_arc(12, 17.4, 4.2, -55, 235); p.rounded(12, 17.4, 1.9, True); p.line((12, 15.6), (12, 8.5))


def _i_wifi(p):
    for r in (3.6, 7.6, 11.6):
        p.draw_arc(12, 20, r, 225, 315)
    p.rounded(12, 20, 1.4, True)


def _i_monitor(p):
    p.square(2, 3.5, 22, 16.5, 2.4); p.line((8, 21), (16, 21)); p.line((12, 16.5), (12, 21))


def _i_activity(p):
    p.line((2, 12), (6, 12), (9, 4.5), (15, 19.5), (18, 12), (22, 12))


def _i_phone(p):
    p.square(6, 2, 18, 22, 2.8); p.line((11, 18.4), (13, 18.4))


def _i_external(p):
    p.line((14, 3), (21, 3), (21, 10)); p.line((21, 3), (11, 13))
    p.line((18, 13.5), (18, 19), (16.5, 20.5), (5, 20.5), (3.5, 19), (3.5, 7.5), (5, 6), (10.5, 6))


def _i_trash(p):
    p.line((3, 6), (21, 6)); p.line((5.5, 6), (6.4, 20), (8, 21.5), (16, 21.5), (17.6, 20), (18.5, 6))
    p.line((9, 6), (9, 3.6), (15, 3.6), (15, 6)); p.line((10, 10.5), (10, 17)); p.line((14, 10.5), (14, 17))


def _i_moon(p):
    p.rounded(12, 12, 9.5, True); p.round_off(17, 7.5, 8)


def _i_radio(p):
    p.rounded(12, 12, 2.2, True)
    for r in (6, 10):
        p.draw_arc(12, 12, r, -40, 40); p.draw_arc(12, 12, r, 140, 220)


def _i_layers(p):
    p.line((12, 2.5), (21.5, 7.5), (12, 12.5), (2.5, 7.5), close=True)
    p.line((2.5, 12), (12, 17), (21.5, 12)); p.line((2.5, 16.5), (12, 21.5), (21.5, 16.5))


def _i_search(p):
    p.rounded(10.5, 10.5, 7); p.line((15.6, 15.6), (21, 21))


def _i_arrow_down(p):
    p.line((12, 3), (12, 16)); p.line((6.5, 10.5), (12, 16), (17.5, 10.5)); p.line((5, 21), (19, 21))


def _i_gear(p):
    pts = []
    for i in range(160):
        a = 2 * math.pi * i / 160
        f = (a * 8 / (2 * math.pi)) % 1
        d = min(f, 1 - f)                       # distance from the tooth center (0..0.5)
        r = 10 if d < 0.16 else 7.6 if d > 0.3 else 10 - (d - 0.16) / 0.14 * 2.4
        pts.append((12 + r * math.cos(a), 12 + r * math.sin(a)))
    p.line(*pts, close=True); p.rounded(12, 12, 3.1)


def _i_check(p):
    p.line((4.5, 12.5), (9.5, 17.5), (19.5, 6.5))


def _i_alert(p):
    p.line((12, 3), (22, 20.5), (2, 20.5), close=True); p.line((12, 9.5), (12, 14)); p.rounded(12, 17.2, 1.25, True)


def _i_x(p):
    p.line((6, 6), (18, 18)); p.line((18, 6), (6, 18))


def _i_globe(p):
    p.rounded(12, 12, 9.5); p.draw_arc(12, 12, 4.2, 0, 360, ry=9.5); p.line((2.5, 12), (21.5, 12))


def _i_clock(p):
    p.rounded(12, 12, 9.5); p.line((12, 6.8), (12, 12), (15.6, 14.2))


def _i_cloud(p):
    pts = _bezier((7, 19), (1.5, 19), (2.5, 13.5)) + _bezier((2.5, 13.5), (3.5, 9.5), (7.5, 10))[1:] + \
        _bezier((7.5, 10), (9, 4), (14.5, 4.5))[1:] + _bezier((14.5, 4.5), (19.5, 5.5), (19, 10.5))[1:] + \
        _bezier((19, 10.5), (23, 11.5), (22, 16))[1:] + _bezier((22, 16), (21, 19), (17.5, 19))[1:]
    p.line(*pts, close=True)


def _i_rocket(p):
    """Antigravity: rising rocket."""
    body = _bezier((12, 2.2), (16.2, 5.5), (16, 10.5)) + [(16, 15.5), (8, 15.5)] + \
        _bezier((8, 10.5), (7.8, 5.5), (12, 2.2))
    p.line(*body, close=True)
    p.rounded(12, 9.2, 1.7)
    p.line((8, 11.8), (5, 15), (5, 18.2), (8, 16.2)); p.line((16, 11.8), (19, 15), (19, 18.2), (16, 16.2))
    p.line((10.4, 18.2), (12, 21.8), (13.6, 18.2))


def _i_cursor(p):
    p.poly([(5, 3.5), (19, 11.5), (12.6, 13.2), (9.6, 20)])


def _i_link(p):
    p.square(2.5, 8.5, 13, 15.5, 3.5); p.square(11, 8.5, 21.5, 15.5, 3.5)


def _i_inbox(p):
    p.line((2.5, 13), (7.5, 13), (9.5, 16), (14.5, 16), (16.5, 13), (21.5, 13))
    p.line((2.5, 13), (5.5, 5), (18.5, 5), (21.5, 13), (21.5, 19), (20, 20.5), (4, 20.5), (2.5, 19), (2.5, 13))


def _i_chevron(p):
    p.line((9, 5.5), (15.5, 12), (9, 18.5))


def _i_hub(p):
    p.rounded(12, 12, 3); p.rounded(4.5, 5.5, 2.2); p.rounded(19.5, 5.5, 2.2); p.rounded(4.5, 18.5, 2.2); p.rounded(19.5, 18.5, 2.2)
    p.line((6.2, 7), (9.8, 10.2)); p.line((17.8, 7), (14.2, 10.2)); p.line((6.2, 17), (9.8, 13.8)); p.line((17.8, 17), (14.2, 13.8))


def _i_message(p):
    p.line((4.5, 4), (19.5, 4), (21.5, 6), (21.5, 15), (19.5, 17), (9, 17), (4, 21), (4, 17), (2.5, 15), (2.5, 6), (4.5, 4))
    p.line((7.5, 9), (16.5, 9)); p.line((7.5, 12.5), (13, 12.5))


def _i_brain(p):
    p.draw_arc(9, 9, 5, 120, 300); p.draw_arc(15, 9, 5, 240, 420); p.draw_arc(9, 15, 5, 60, 240); p.draw_arc(15, 15, 5, -60, 120)
    p.line((12, 4.4), (12, 19.6))


ICON = {
    "dashboard": _i_dashboard, "terminal": _i_terminal, "bot": _i_bot, "spark": _i_spark, "log": _i_log,
    "cpu": _i_cpu, "plus": _i_plus, "refresh": _i_refresh, "power": _i_power, "sparkles": _i_sparkles,
    "download": _i_download, "eye": _i_eye, "info": _i_info, "pause": _i_pause, "play": _i_play,
    "stop": _i_stop, "kill": _i_kill, "gauge": _i_gauge, "tag": _i_tag, "folder": _i_folder,
    "database": _i_database, "shield": _i_shield, "plug": _i_plug, "package": _i_package, "book": _i_book,
    "zap": _i_zap, "key": _i_key, "chart": _i_chart, "battery": _i_battery, "thermo": _i_thermo,
    "wifi": _i_wifi, "monitor": _i_monitor, "activity": _i_activity, "phone": _i_phone,
    "external": _i_external, "trash": _i_trash, "moon": _i_moon, "radio": _i_radio, "layers": _i_layers,
    "search": _i_search, "arrow_down": _i_arrow_down, "gear": _i_gear, "check": _i_check, "alert": _i_alert,
    "x": _i_x, "globe": _i_globe, "clock": _i_clock, "cloud": _i_cloud, "rocket": _i_rocket,
    "cursor": _i_cursor, "link": _i_link, "inbox": _i_inbox, "chevron": _i_chevron, "hub": _i_hub,
    "message": _i_message, "brain": _i_brain,
}


@functools.lru_cache(maxsize=512)
def icon(name, size, c=TEXT, thick=2.0):
    """RGBA icon of size px."""
    p = Pen(size, c, thick)
    ICON.get(name, _i_info)(p)
    return p.done()


# ---------- agent badges (generic logos, not brand logos) ----------
AGENT_STYLE = {
    "claude": ("spark", ORANGE, (190, 84, 52)),
    "antigravity": ("rocket", (66, 133, 244), (147, 51, 234)),
    "gemini": ("astroid", (66, 133, 244), (161, 66, 244)),
    "codex": ("terminal", (64, 68, 80), (28, 30, 36)),
    "aider": ("mono:A", (16, 185, 129), (4, 120, 87)),
    "opencode": ("mono:{}", (82, 90, 110), (40, 44, 54)),
    "qwen": ("mono:Q", (99, 102, 241), (139, 92, 246)),
    "cursor": ("cursor", (60, 64, 74), (20, 22, 28)),
    "copilot": ("mono:Co", (219, 39, 119), (124, 58, 237)),
    "goose": ("mono:G", (20, 184, 166), (13, 116, 144)),
    "amp": ("mono:A", (245, 158, 11), (217, 70, 30)),
    "crush": ("mono:Cr", (236, 72, 153), (190, 24, 93)),
    "kiro": ("mono:K", (139, 92, 246), (91, 33, 182)),
    "droid": ("mono:D", (34, 197, 94), (21, 128, 61)),
    "cline": ("mono:Cl", (14, 165, 233), (3, 105, 161)),
    "ollama": ("mono:O", (148, 163, 184), (71, 85, 105)),
    "llama": ("mono:L", (251, 146, 60), (194, 65, 12)),
    "app_claude": ("spark", ORANGE, (190, 84, 52)),
    "app_chatgpt": ("hub", (16, 163, 127), (6, 95, 70)),
    "app_gemini": ("astroid", (66, 133, 244), (161, 66, 244)),
    "app_copilot": ("mono:Co", (219, 39, 119), (124, 58, 237)),
    "app_perplexity": ("mono:P", (32, 128, 141), (19, 78, 74)),
    "app_deepseek": ("mono:D", (77, 107, 254), (49, 46, 129)),
    "app_grok": ("mono:G", (60, 60, 60), (10, 10, 10)),
    "app_other": ("phone", (100, 116, 139), (51, 65, 85)),
    "other": ("bot", (100, 116, 139), (51, 65, 85)),
}


@functools.lru_cache(maxsize=128)
def badge(style, size):
    """Rounded gradient square + white glyph. style = AGENT_STYLE key."""
    glyph, c1, c2 = AGENT_STYLE.get(style, AGENT_STYLE["other"])
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    g = gradient(size, size, c1, c2)
    im.paste(g, (0, 0), _mask(size, size, round(size * 0.28)))
    # thin gloss on the top half
    sparkle = Image.new("RGBA", (size, size), (255, 255, 255, 0))
    ImageDraw.Draw(sparkle).ellipse([-size * 0.3, -size * 0.9, size * 1.3, size * 0.45], fill=(255, 255, 255, 22))
    m = Image.new("L", (size, size), 0)
    m.paste(_mask(size, size, round(size * 0.28)), (0, 0))
    sparkle.putalpha(Image.composite(sparkle.getchannel("A"), Image.new("L", (size, size), 0), m))
    im = Image.alpha_composite(im, sparkle)
    gs = round(size * 0.6)
    if glyph.startswith("mono:"):
        text = glyph[5:]
        f = font(round(size * (0.46 if len(text) == 1 else 0.36)), 800)
        ImageDraw.Draw(im).text((size / 2, size / 2 + size * 0.02), text, font=f, fill=WHITE, anchor="mm")
    elif glyph == "astroid":
        p = Pen(gs, WHITE)
        _astroid(p, 12, 12, 10.5)
        gl = p.done()
        im.alpha_composite(gl, ((size - gs) // 2, (size - gs) // 2))
    else:
        gl = icon(glyph, gs, WHITE, 2.3)
        im.alpha_composite(gl, ((size - gs) // 2, (size - gs) // 2))
    return im


def widget_icon(size=192, badge="gui"):
    """Termux:Widget shortcut icon in the cc-toolbox shortcut icon style:
    rounded gradient square (Claude orange -> violet) with gloss, a layered white dashboard window
    (Claude spark + three status rows), a 4-point sparkle and a kind badge at the bottom right
    (gui = window, web = globe). Many launchers put legacy shortcut icons on a white circle at
    ~57 % scale, so shapes are bold and high-contrast to stay readable when small."""
    from PIL import ImageFilter
    K = 4
    S = size * K
    u = S / 192.0

    def b(*v):
        return [round(x * u) for x in v]

    def layer():
        return Image.new("RGBA", (S, S), (0, 0, 0, 0))

    def soft(img, r):
        return img.filter(ImageFilter.GaussianBlur(r * u))

    # 1) background: 3-stop diagonal gradient + gloss + inner shadow
    m = _gradient(S, S, 1)
    bg = Image.composite(Image.new("RGBA", (S, S), (118, 70, 222, 255)), Image.new("RGBA", (S, S), (238, 138, 94, 255)), m)
    center = m.point(lambda v: (255 - abs(2 * v - 255)) * 150 // 255)      # middle band (rose)
    bg = Image.composite(Image.new("RGBA", (S, S), (216, 100, 128, 255)), bg, center)
    gloss = layer()
    dk = ImageDraw.Draw(gloss)
    dk.ellipse(b(-40, -70, 110, 80), fill=(255, 255, 255, 40))
    dk.ellipse(b(120, -50, 240, 60), fill=(255, 255, 255, 30))
    bg.alpha_composite(soft(gloss, 10))
    dark = layer()
    ImageDraw.Draw(dark).ellipse(b(90, 110, 260, 280), fill=(40, 10, 70, 70))
    bg.alpha_composite(soft(dark, 18))

    im = layer()
    im.alpha_composite(bg)
    d = ImageDraw.Draw(im)

    # 2) ghost window behind (depth, family motif)
    ghost = layer()
    ImageDraw.Draw(ghost).rounded_rectangle(b(56, 32, 160, 112), radius=round(10 * u), fill=(255, 255, 255, 80))
    im.alpha_composite(ghost)

    # 3) drop shadow + main window
    bay = layer()
    ImageDraw.Draw(bay).rounded_rectangle(b(36, 58, 148, 140), radius=round(11 * u), fill=(40, 12, 60, 110))
    im.alpha_composite(soft(bay, 5))
    win = (32, 48, 146, 134)
    d.rounded_rectangle(b(*win), radius=round(11 * u), fill=(253, 251, 249, 255))
    bar = layer()
    ImageDraw.Draw(bar).rounded_rectangle(b(*win), radius=round(11 * u), fill=(239, 234, 232, 255))
    cut = Image.new("L", (S, S), 0)
    ImageDraw.Draw(cut).rectangle(b(0, 0, 192, 66), fill=255)
    im.paste(bar, (0, 0), Image.composite(bar.split()[3], Image.new("L", (S, S), 0), cut))
    d.rectangle(b(32, 66, 146, 67), fill=(226, 219, 222, 255))
    for i, c in enumerate(((255, 95, 87), (254, 188, 46), (40, 201, 64))):
        cx = 43 + i * 9.5
        d.ellipse(b(cx - 3.2, 57 - 3.2, cx + 3.2, 57 + 3.2), fill=c + (255,))

    # 4) content: Claude spark (left) + three session rows (right)
    cx, cy = 59, 100
    for k in range(8):
        t = math.pi / 8 + k * math.pi / 4
        r1, r2 = 4.5, (17 if k % 2 == 0 else 13)
        a = (cx + r1 * math.cos(t), cy + r1 * math.sin(t))
        z = (cx + r2 * math.cos(t), cy + r2 * math.sin(t))
        w = 5.2 * u
        d.line([tuple(x * u for x in a), tuple(x * u for x in z)], fill=(217, 119, 87, 255), width=round(w))
        for p in (a, z):
            d.ellipse([p[0] * u - w / 2, p[1] * u - w / 2, p[0] * u + w / 2, p[1] * u + w / 2], fill=(217, 119, 87, 255))
    d.ellipse(b(cx - 5.5, cy - 5.5, cx + 5.5, cy + 5.5), fill=(217, 119, 87, 255))
    rows = (((34, 197, 94), 136, (70, 58, 98)), ((245, 158, 11), 124, (150, 140, 168)), ((139, 92, 246), 130, (150, 140, 168)))
    for i, (dot, tip, bar_color) in enumerate(rows):
        y = 84 + i * 16
        d.ellipse(b(86 - 4, y - 4, 86 + 4, y + 4), fill=dot + (255,))
        d.rounded_rectangle(b(95, y - 3.6, tip, y + 3.6), radius=round(3.6 * u), fill=bar_color + (255,))

    # 5) 4-point sparkles (big + small)
    for (kx, ky, kr, al) in ((147, 44, 21, 255), (170, 74, 7.5, 230)):
        pts = [((kx + kr * math.cos(t) ** 3) * u, (ky + kr * math.sin(t) ** 3) * u)
               for t in (2 * math.pi * i / 96 for i in range(96))]
        d.polygon(pts, fill=(255, 255, 255, al))

    # 6) kind badge (bottom right): dark ring, deep violet fill, white glyph
    lx, ly, lr = 152, 152, 28
    d.ellipse(b(lx - lr, ly - lr, lx + lr, ly + lr), fill=(22, 14, 34, 255))
    content = Image.composite(Image.new("RGBA", (S, S), (58, 30, 118, 255)), Image.new("RGBA", (S, S), (98, 56, 178, 255)), _gradient(S, S, 1))
    mk = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mk).ellipse(b(lx - lr + 4.5, ly - lr + 4.5, lx + lr - 4.5, ly + lr - 4.5), fill=255)
    im.paste(content, (0, 0), mk)
    sw = round(3.6 * u)
    if badge == "web":
        d.ellipse(b(lx - 11, ly - 11, lx + 11, ly + 11), outline=(255, 255, 255, 255), width=sw)
        d.ellipse(b(lx - 5, ly - 11, lx + 5, ly + 11), outline=(255, 255, 255, 255), width=sw)
        d.line(b(lx - 11, ly, lx + 11, ly), fill=(255, 255, 255, 255), width=sw)
    else:
        d.rounded_rectangle(b(lx - 12.5, ly - 10, lx + 12.5, ly + 10), radius=round(4.5 * u), outline=(255, 255, 255, 255), width=sw)
        d.line(b(lx - 12, ly - 3.2, lx + 12, ly - 3.2), fill=(255, 255, 255, 255), width=sw)

    # 7) final shape: rounded square (20 % radius, same as the icon family)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, S - 1, S - 1), radius=round(40 * u), fill=255)
    out = layer()
    out.paste(im, (0, 0), mask)
    return out.resize((size, size), Image.LANCZOS)


def logo(size=192):
    """Claude Manager app icon: orange->violet gradient, terminal + sparkle."""
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    im.paste(gradient(size, size, (232, 132, 96), (124, 58, 237)), (0, 0), _mask(size, size, round(size * 0.27)))
    overlay = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    d.ellipse([size * 0.45, -size * 0.35, size * 1.35, size * 0.55], fill=(255, 255, 255, 26))
    d.ellipse([-size * 0.5, size * 0.62, size * 0.55, size * 1.6], fill=(0, 0, 0, 30))
    m = _mask(size, size, round(size * 0.27))
    overlay.putalpha(Image.composite(overlay.getchannel("A"), Image.new("L", (size, size), 0), m))
    im = Image.alpha_composite(im, overlay)
    s = round(size * 0.62)
    p = Pen(s, WHITE, 2.4)
    p.square(2.5, 4.5, 21.5, 19.5, 3.2)
    p.line((6.8, 9.6), (9.8, 12.2), (6.8, 14.8)); p.line((12, 15), (16, 15))
    im.alpha_composite(p.done(), ((size - s) // 2, round((size - s) * 0.56)))
    b = round(size * 0.34)
    p = Pen(b, WHITE)
    _astroid(p, 12, 12, 10.5)
    im.alpha_composite(p.done(), (round(size * 0.6), round(size * 0.05)))
    return im


# ---------- canvas ----------
class Canvas:
    def __init__(self, w, h, background=BG):
        self.w, self.h = w, h
        self.im = Image.new("RGB", (w, h), background)
        self.d = ImageDraw.Draw(self.im)

    def card(self, box, content=SURF, line=BORDER, r=R):
        rrect(self.im, box, r, content, line, 2)

    def text(self, xy, s, size, heavy=400, c=TEXT, anchor="la", max_bytes=None, center=False):
        f = font(size, heavy)
        s = plain(s)
        if max_bytes is not None:
            s = fit(s, f, max_bytes, center)
        self.d.text(xy, s, font=f, fill=color(c), anchor=anchor)
        return f.getlength(s)

    def icon(self, name, x, y, size, c, thick=2.0):
        """Paste an icon; (x, y) = top-left corner."""
        gl = icon(name, size, color(c), thick)
        self.im.paste(gl, (round(x), round(y)), gl)

    def icon_badge(self, name, x, y, size, c, basis=SURF, t=0.2):
        """Tinted rounded square + colored icon (duotone style)."""
        c = color(c)
        rrect(self.im, (x, y, x + size, y + size), round(size * 0.3), tint(c, t, basis))
        s = round(size * 0.56)
        self.icon(name, x + (size - s) / 2, y + (size - s) / 2, s, c, 2.2)

    def agent_badge(self, style, x, y, size):
        b = badge(style, size)
        self.im.paste(b, (round(x), round(y)), b)

    def pill(self, x, y, s, c, size=24, dense=False, right=False, basis=SURF, dot=False):
        """Text pill; y = vertical center. right=True: x = right edge. Returns the width."""
        c = color(c)
        s = plain(s) or "?"
        f = font(size, 700 if not dot else 600)
        tw = f.getlength(s)
        height = round(size * 1.75)
        pad = round(size * 0.75)
        breadth = tw + 2 * pad + (round(size * 0.9) if dot else 0)
        x0 = x - breadth if right else x
        rrect(self.im, (x0, y - height / 2, x0 + breadth, y + height / 2), height // 2,
              c if dense else tint(c, 0.2, basis))
        tx = x0 + pad
        if dot:
            r = size * 0.27
            self.d.ellipse([tx - r + r, y - r, tx + r + r, y + r], fill=WHITE if dense else c)
            tx += round(size * 0.9)
        self.d.text((tx, y), s, font=f, fill=WHITE if dense else c, anchor="lm")
        return breadth

    def bar(self, box, frac, c, track=SURF2):
        x0, y0, x1, y1 = box
        r = (y1 - y0) // 2
        rrect(self.im, box, r, track)
        frac = max(0.0, min(1.0, frac or 0))
        if frac > 0:
            xe = x0 + max(y1 - y0, (x1 - x0) * frac)
            c = color(c)
            rrect(self.im, (x0, y0, xe, y1), r, gradient(round(xe - x0), y1 - y0, mix(c, WHITE, 0.18), c, 0))

    def hline(self, x0, x1, y, c=BORDER, breadth=2):
        self.d.line([(x0, y), (x1, y)], fill=c, width=breadth)


def _split(W, pos):
    """Width of image i of n + card left/right inset, so every card has the same width
    (outer margin M, gap between cards G)."""
    i, n = pos
    cw = (W - 2 * M - G * (n - 1)) / n

    def edge(j):
        return 0 if j == 0 else round(M + j * (cw + G) - G / 2)
    x0, x1 = edge(i), (W if i == n - 1 else edge(i + 1))
    return x1 - x0, (M if i == 0 else G // 2), (M if i == n - 1 else G // 2)


# ---------- components ----------
def header(title, sub, chips=(), W=DESIGN_W, h=212):
    """Top banner: orange->violet gradient, glass logo, title, subtitle, status chip on the right."""
    k = Canvas(W, h)
    x0, y0, x1, y1 = M, 16, W - M, h - 12
    bw, bh = x1 - x0, y1 - y0
    k.im.paste(gradient(bw, bh, (222, 124, 90), (112, 64, 220)), (x0, y0), _mask(bw, bh, 40))
    overlay = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    d.ellipse([bw * 0.62, -bh * 0.9, bw * 1.15, bh * 0.75], fill=(255, 255, 255, 20))
    d.ellipse([bw * 0.78, bh * 0.35, bw * 1.05, bh * 1.5], fill=(255, 255, 255, 14))
    d.ellipse([-bw * 0.1, bh * 0.55, bw * 0.35, bh * 2.2], fill=(0, 0, 0, 22))
    cy = bh // 2
    ls = 112
    d.rounded_rectangle([26, cy - ls // 2, 26 + ls, cy + ls // 2], radius=32, fill=(255, 255, 255, 40),
                        outline=(255, 255, 255, 70), width=2)
    overlay.putalpha(Image.composite(overlay.getchannel("A"), Image.new("L", (bw, bh), 0), _mask(bw, bh, 40)))
    # status chip (translucent dark background)
    cf = font(24, 700)
    cx = bw - 26
    ys = [cy] if len(chips) == 1 else [cy - 26, cy + 26]
    chip_width = 0
    for (s, c), yy in zip(list(chips)[:2], ys):
        tw = cf.getlength(s)
        wpill = tw + 26 + 34
        d.rounded_rectangle([cx - wpill, yy - 21, cx, yy + 21], radius=21, fill=(10, 8, 24, 92))
        chip_width = max(chip_width, wpill)
    base = k.im.crop((x0, y0, x1, y1)).convert("RGBA")
    base = Image.alpha_composite(base, overlay)
    k.im.paste(base.convert("RGB"), (x0, y0))
    dd = ImageDraw.Draw(k.im)
    for (s, c), yy in zip(list(chips)[:2], ys):
        tw = cf.getlength(s)
        wpill = tw + 26 + 34
        xa = x0 + cx - wpill
        dd.ellipse([xa + 16, y0 + yy - 7, xa + 30, y0 + yy + 7], fill=color(c))
        dd.text((xa + 38, y0 + yy), s, font=cf, fill=WHITE, anchor="lm")
    # logo glyph in a glass square
    s = 70
    p = Pen(s, WHITE, 2.4)
    p.square(2.5, 4.5, 21.5, 19.5, 3.2); p.line((6.8, 9.6), (9.8, 12.2), (6.8, 14.8)); p.line((12, 15), (16, 15))
    gl = p.done()
    k.im.paste(gl, (x0 + 26 + (ls - s) // 2, y0 + cy - s // 2 + 2), gl)
    p = Pen(30, WHITE)
    _astroid(p, 12, 12, 10.5)
    gl = p.done()
    k.im.paste(gl, (x0 + 26 + ls - 34, y0 + cy - ls // 2 + 6), gl)
    tx = x0 + 26 + ls + 26
    max_bytes = bw - (tx - x0) - chip_width - 40
    k.text((tx, y0 + cy - 22), title, 46, 750, WHITE, "lm", max_bytes)
    k.text((tx, y0 + cy + 26), sub, 26, 500, (255, 236, 228), "lm", max_bytes)
    return k.im


def nav(icon_name, label, active, w, h=150):
    k = Canvas(w, h, NAVBG)
    k.hline(0, w, 0, BORDER, 2)
    cx = w / 2
    if active:
        rrect(k.im, (cx - 58, 22, cx + 58, 86), 32, tint(ORANGE, 0.24, NAVBG))
        k.icon(icon_name, cx - 22, 32, 44, ORANGE, 2.3)
        k.text((cx, 116), label, 25, 700, TEXT, "mm")
    else:
        k.icon(icon_name, cx - 22, 32, 44, MUTED, 2.0)
        k.text((cx, 116), label, 25, 500, MUTED, "mm")
    return k.im


def tile(icon_name, label, c="orange", pos=(0, 4), sub=None, h=200, status=None, inactive=False, style=None, W=DESIGN_W):
    """Image button: icon badge + label (+ sub). status = dot color in the corner (optional)."""
    w, il, ir = _split(W, pos)
    k = Canvas(w, h)
    box = (il, 8, w - ir, h - 8)
    k.card(box, SURF, BORDER, 30)
    c = color(c) if not inactive else DIM
    bs = 74 if h >= 190 else 62
    cx = (box[0] + box[2]) / 2
    yb = 8 + (26 if sub else 30) if h >= 190 else 8 + 22
    if style:
        k.agent_badge(style, cx - bs / 2, yb, bs)
    else:
        k.icon_badge(icon_name, cx - bs / 2, yb, bs, c, SURF, 0.2)
    max_bytes = box[2] - box[0] - 20
    yl = yb + bs + (26 if h >= 190 else 22)
    k.text((cx, yl), label, 26 if h >= 190 else 24, 600, TEXT if not inactive else DIM, "mm", max_bytes)
    if sub:
        k.text((cx, yl + 32), sub, 21, 500, MUTED, "mm", max_bytes)
    if status:
        r = 8
        k.d.ellipse([box[2] - 30 - r, box[1] + 26 - r, box[2] - 30 + r, box[1] + 26 + r], fill=color(status))
    return k.im


def wide_buttons(icon_name, label, sub, c="orange", h=132, W=DESIGN_W):
    """Full-width button (e.g. 'Start session')."""
    k = Canvas(W, h)
    c = color(c)
    box = (M, 8, W - M, h - 8)
    bw, bh = box[2] - box[0], box[3] - box[1]
    k.im.paste(gradient(bw, bh, mix(c, WHITE, 0.1), mix(c, (40, 20, 80), 0.35), 0), box[:2], _mask(bw, bh, 30))
    s = 56
    k.icon(icon_name, box[0] + 34, box[1] + (bh - s) / 2, s, WHITE, 2.4)
    k.text((box[0] + 34 + s + 26, box[1] + bh / 2 - (16 if sub else 0)), label, 34, 700, WHITE, "lm")
    if sub:
        k.text((box[0] + 34 + s + 26, box[1] + bh / 2 + 24), sub, 24, 500, (255, 235, 225), "lm", bw - 200)
    k.icon("chevron", box[2] - 70, box[1] + (bh - 40) / 2, 40, WHITE, 2.4)
    return k.im


def kpi(icon_name, c, label, value, sub="", frac=None, value_c=None, pos=(0, 2), h=256, W=DESIGN_W):
    w, il, ir = _split(W, pos)
    k = Canvas(w, h)
    box = (il, 10, w - ir, h - 10)
    k.card(box)
    x = box[0] + 26
    max_bytes = box[2] - x - 22
    k.icon_badge(icon_name, x, box[1] + 24, 60, c)
    k.text((x + 60 + 18, box[1] + 24 + 30), label, 27, 600, MUTED, "lm", max_bytes - 78)
    k.text((x, box[1] + 106), value, 54, 750, value_c or TEXT, "la", max_bytes)
    if sub:
        k.text((x, box[1] + 170), sub, 24, 500, MUTED, "la", max_bytes)
    if frac is not None:
        k.bar((x, box[3] - 30, box[2] - 26, box[3] - 18), frac, c)
    return k.im


def section(title, icon_name="info", c="orange", right=None, h=96, W=DESIGN_W):
    k = Canvas(W, h)
    cy = h - 38
    k.icon(icon_name, M + 4, cy - 17, 34, c, 2.3)
    breadth = k.text((M + 52, cy), title, 33, 700, TEXT, "lm")
    if right:
        k.text((W - M - 4, cy), right, 25, 500, MUTED, "rm", W - 2 * M - breadth - 90)
    return k.im


def space(h=24, W=DESIGN_W):
    return Canvas(W, h).im


def accent_line(W=DESIGN_W, h=10):
    k = Canvas(W, h)
    k.im.paste(gradient(W - 2 * M, 4, ORANGE, VIOLET, 0), (M, 3), _mask(W - 2 * M, 4, 2))
    return k.im


def _sparkline(k, box, value, c):
    x0, y0, x1, y1 = box
    if not value:
        return
    vals = list(value)[-30:]
    peak = max(25, max(vals))
    n = max(2, len(vals))
    pts = [(x0 + (x1 - x0) * i / (n - 1), y1 - (y1 - y0) * v / peak) for i, v in enumerate(vals)]
    if len(pts) == 1:
        pts.append((x1, pts[0][1]))
    c = color(c)
    overlay = Image.new("RGBA", (k.w, k.h), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    d.polygon(pts + [(pts[-1][0], y1), (pts[0][0], y1)], fill=c + (46,))
    d.line(pts, fill=c + (255,), width=4, joint="curve")
    x, y = pts[-1]
    d.ellipse([x - 6, y - 6, x + 6, y + 6], fill=c + (255,))
    base = k.im.convert("RGBA")
    k.im.paste(Image.alpha_composite(base, overlay).convert("RGB"))
    k.d = ImageDraw.Draw(k.im)


STATUS_COLORS = {"busy": AMBER, "idle": GREEN, "paused": BLUE, "?": DIM}
LABEL_STATUS = {"busy": "BUSY", "idle": "READY", "paused": "PAUSED", "?": "—"}


def session_card(s, h=276, W=DESIGN_W):
    """s: name, status, kind, ram, cpu, age, cwd, pid, tmux, history, agent, model."""
    k = Canvas(W, h)
    box = (M, 10, W - M, h - 10)
    k.card(box)
    st = s.get("status", "?")
    c = STATUS_COLORS.get(st, DIM)
    rrect(k.im, (box[0] + 18, box[1] + 30, box[0] + 26, box[3] - 30), 4, c)
    x = box[0] + 50
    kind = s.get("kind", "local")
    lw = k.pill(box[2] - 28, box[1] + 50, kind.upper(), VIOLET if kind == "remote" else BLUE, 22, right=True)
    k.text((x, box[1] + 50), s.get("name") or "(unnamed)", 36, 700, TEXT, "lm", box[2] - x - lw - 50)
    xx = x
    yy = box[1] + 112
    xx += k.pill(xx, yy, LABEL_STATUS.get(st, st.upper()), c, 21, dot=True) + 12
    for chip_text in (f"RAM {s.get('ram', '?')}", f"CPU {s.get('cpu', 0)}%", s.get("age", "")):
        if chip_text:
            xx += k.pill(xx, yy, chip_text, MUTED, 21) + 12
    k.icon("folder", x, box[1] + 152, 28, MUTED)
    k.text((x + 40, box[1] + 166), s.get("cwd", ""), 25, 500, MUTED, "lm", box[2] - x - 330, center=True)
    footer = f"PID {s.get('pid')}"
    if s.get("agent"):
        footer = f"{s['agent']} · " + footer
    if s.get("tmux"):
        footer += f" · tmux {s['tmux']}"
    elif s.get("tty"):
        footer += f" · {s['tty']}"
    k.text((x, box[1] + 212), footer, 22, 500, DIM, "lm", box[2] - x - 330)
    sb = (box[2] - 28 - 250, box[1] + 150, box[2] - 28, box[1] + 228)
    rrect(k.im, (sb[0] - 12, sb[1] - 12, sb[2] + 12, sb[3] + 12), 18, SURF2)
    _sparkline(k, sb, s.get("history") or [0], c)
    k.text((sb[0] - 2, sb[1] - 2), "CPU", 18, 700, DIM, "la")
    return k.im


AGENT_STATUS = {"running": ("RUNNING", GREEN), "installed": ("INSTALLED", BLUE),
               "trace": ("DATA ONLY", AMBER), "no": ("MISSING", DIM)}


def agent_card(a, W=DESIGN_W):
    """a: style, name, vendor, status, rows [[label, value, color]], processes [text...], notes."""
    rows = a.get("rows", [])
    process = a.get("process", [])
    h = 20 + 150 + 58 * len(rows) + (46 + 44 * len(process) if process else 0) + (44 if a.get("notes") else 0) + 24
    k = Canvas(W, h)
    box = (M, 10, W - M, h - 10)
    k.card(box)
    x = box[0] + 28
    k.agent_badge(a.get("style", "other"), x, box[1] + 28, 100)
    st_text, c = AGENT_STATUS.get(a.get("status"), AGENT_STATUS["no"])
    lw = k.pill(box[2] - 28, box[1] + 60, st_text, c, 22, right=True, dot=True)
    k.text((x + 124, box[1] + 60), a.get("name", "?"), 38, 750, TEXT, "lm", box[2] - x - 124 - lw - 40)
    k.text((x + 124, box[1] + 106), a.get("vendor", ""), 25, 500, MUTED, "lm", box[2] - x - 160)
    y = box[1] + 156
    for lab, value, wc in rows:
        k.hline(x, box[2] - 28, y - 4)
        k.text((x, y + 26), lab, 25, 500, MUTED, "lm")
        k.text((box[2] - 28, y + 26), value, 25, 600, color(wc) if wc else TEXT, "rm", box[2] - x - 220,
               center=lab in ("Location", "Data", "Log"))
        y += 58
    if process:
        k.hline(x, box[2] - 28, y - 4)
        k.text((x, y + 22), "PROCESSES", 20, 700, DIM, "lm")
        y += 46
        for p in process:
            k.d.ellipse([x + 2, y + 14, x + 16, y + 28], fill=GREEN)
            k.text((x + 30, y + 21), p, 23, 500, TEXT, "lm", box[2] - x - 60)
            y += 44
    if a.get("notes"):
        k.text((x, y + 20), a["notes"], 22, 500, AMBER, "lm", box[2] - x - 28)
    return k.im


def kv_card(title, icon_name, c, rows, right=None, notes=None, W=DESIGN_W):
    """Title card + label/value rows. rows: [[label, value, color|None]]."""
    h = 20 + 108 + 60 * len(rows) + (46 if notes else 0) + 14
    k = Canvas(W, h)
    box = (M, 10, W - M, h - 10)
    k.card(box)
    x = box[0] + 28
    k.icon_badge(icon_name, x, box[1] + 24, 60, c)
    lw = 0
    if right:
        kt, kc = right if isinstance(right, (list, tuple)) else (right, "muted")
        lw = k.pill(box[2] - 28, box[1] + 54, kt, kc, 22, right=True)
    k.text((x + 80, box[1] + 54), title, 32, 700, TEXT, "lm", box[2] - x - 80 - lw - 40)
    y = box[1] + 108
    for lab, value, wc in rows:
        k.hline(x, box[2] - 28, y)
        k.text((x, y + 30), lab, 25, 500, MUTED, "lm", 360)
        lab_w = min(360, font(25, 500).getlength(lab)) + 40
        k.text((box[2] - 28, y + 30), value, 25, 600, color(wc) if wc else TEXT, "rm",
               box[2] - 28 - x - lab_w, center="/" in str(value))
        y += 60
    if notes:
        k.text((x, y + 26), notes, 22, 500, DIM, "lm", box[2] - x - 28)
    return k.im


def bar_card(title, icon_name, c, bars, right=None, W=DESIGN_W):
    """bars: [[label, right_text, frac, color]]."""
    h = 20 + 108 + 86 * len(bars) + 10
    k = Canvas(W, h)
    box = (M, 10, W - M, h - 10)
    k.card(box)
    x = box[0] + 28
    k.icon_badge(icon_name, x, box[1] + 24, 60, c)
    lw = k.pill(box[2] - 28, box[1] + 54, right, "muted", 22, right=True) if right else 0
    k.text((x + 80, box[1] + 54), title, 32, 700, TEXT, "lm", box[2] - x - 80 - lw - 40)
    y = box[1] + 112
    for lab, kt, frac, wc in bars:
        lw2 = k.text((box[2] - 28, y + 18), kt, 24, 600, MUTED, "rm")
        k.text((x, y + 18), lab, 25, 600, TEXT, "lm", box[2] - x - 28 - lw2 - 30)
        k.bar((x, y + 44, box[2] - 28, y + 58), frac, wc)
        y += 86
    return k.im


def chart(title, icon_name, c, value, label_x, total, sub="", W=DESIGN_W, h=430):
    """Bar chart (e.g. tokens per hour)."""
    k = Canvas(W, h)
    box = (M, 10, W - M, h - 10)
    k.card(box)
    x = box[0] + 28
    k.icon_badge(icon_name, x, box[1] + 24, 60, c)
    k.text((x + 80, box[1] + 40), title, 30, 700, TEXT, "lm", box[2] - x - 360)
    k.text((x + 80, box[1] + 74), sub, 22, 500, MUTED, "lm", box[2] - x - 360)
    k.text((box[2] - 28, box[1] + 54), total, 40, 750, color(c), "rm")
    px0, py0, px1, py1 = x, box[1] + 120, box[2] - 28, box[3] - 54
    peak = max(value) if value and max(value) > 0 else 1
    for f in (0.5, 1.0):
        yy = py1 - (py1 - py0) * f
        k.hline(px0, px1, round(yy), (30, 35, 46), 2)
    n = max(1, len(value))
    breadth = (px1 - px0) / n
    c = color(c)
    for i, v in enumerate(value):
        if v <= 0:
            rrect(k.im, (px0 + i * breadth + 3, py1 - 6, px0 + (i + 1) * breadth - 3, py1), 3, SURF2)
            continue
        height = max(8, (py1 - py0) * v / peak)
        bx0, bx1 = px0 + i * breadth + 3, px0 + (i + 1) * breadth - 3
        rrect(k.im, (bx0, py1 - height, bx1, py1), 6,
              gradient(max(1, round(bx1 - bx0)), max(1, round(height)), mix(c, WHITE, 0.25), mix(c, SURF, 0.35), 1))
    for i, lab in enumerate(label_x):
        if lab:
            k.text((px0 + i * breadth + breadth / 2, py1 + 28), lab, 20, 600, DIM, "mm")
    return k.im


LEVELS = {"danger": ("alert", RED), "caution": ("alert", AMBER), "info": ("info", BLUE), "ok": ("check", GREEN)}


def warning(items, W=DESIGN_W):
    """items: [[level, text]]."""
    h = 20 + 30 + 66 * len(items) + 18
    k = Canvas(W, h)
    box = (M, 10, W - M, h - 10)
    worst = "danger" if any(t == "danger" for t, _ in items) else "caution" if any(t == "caution" for t, _ in items) else "info"
    k.card(box, tint(LEVELS[worst][1], 0.09, SURF), tint(LEVELS[worst][1], 0.45, SURF))
    y = box[1] + 30
    for t, s in items:
        ik, c = LEVELS.get(t, LEVELS["info"])
        k.icon(ik, box[0] + 28, y + 3, 34, c, 2.3)
        k.text((box[0] + 80, y + 20), s, 26, 600, TEXT, "lm", box[2] - box[0] - 110)
        y += 66
    return k.im


def empty(icon_name, title, sub="", h=280, W=DESIGN_W):
    k = Canvas(W, h)
    box = (M, 10, W - M, h - 10)
    k.card(box, SURF, BORDER)
    k.icon_badge(icon_name, W / 2 - 44, box[1] + 36, 88, MUTED)
    k.text((W / 2, box[1] + 162), title, 30, 700, TEXT, "mm", W - 2 * M - 60)
    if sub:
        k.text((W / 2, box[1] + 206), sub, 24, 500, MUTED, "mm", W - 2 * M - 60)
    return k.im


def power_card(d, W=DESIGN_W, h=330):
    """d: percent, status, temp, current, voltage, health, cycles, wakelock, mode."""
    k = Canvas(W, h)
    box = (M, 10, W - M, h - 10)
    k.card(box)
    percent = d.get("percent", 0) or 0
    c = GREEN if percent > 50 else AMBER if percent > 20 else RED
    if d.get("charging"):
        c = CYAN
    cx, cy, r = box[0] + 40 + 115, (box[1] + box[3]) / 2, 115
    ss = 4
    overlay = Image.new("RGBA", (r * 2 * ss + 8 * ss, r * 2 * ss + 8 * ss), (0, 0, 0, 0))
    dd = ImageDraw.Draw(overlay)
    bb = [4 * ss, 4 * ss, (2 * r + 4) * ss, (2 * r + 4) * ss]
    dd.arc(bb, 135, 405, fill=SURF2 + (255,), width=22 * ss)
    if percent > 0:
        dd.arc(bb, 135, 135 + 270 * percent / 100, fill=c + (255,), width=22 * ss)
    overlay = overlay.resize((2 * r + 8, 2 * r + 8), Image.LANCZOS)
    k.im.paste(overlay, (round(cx - r - 4), round(cy - r - 4)), overlay)
    k.text((cx, cy - 8), f"{percent}%", 58, 800, TEXT, "mm")
    k.text((cx, cy + 44), d.get("status_text", ""), 22, 600, c, "mm", 200)
    x = box[0] + 330
    y = box[1] + 30
    for lab, value, wc in d.get("rows", []):
        k.text((x, y + 24), lab, 24, 500, MUTED, "lm")
        k.text((box[2] - 28, y + 24), value, 25, 650, color(wc) if wc else TEXT, "rm", box[2] - x - 210)
        y += 46
    return k.im


def project_card(p, W=DESIGN_W, h=150):
    """p: path, sub."""
    k = Canvas(W, h)
    box = (M, 8, W - M, h - 8)
    k.card(box, SURF, BORDER, 28)
    x = box[0] + 24
    k.icon_badge("folder", x, box[1] + (box[3] - box[1] - 64) / 2, 64, "blue")
    k.text((x + 86, box[1] + 46), p.get("path", "?"), 28, 650, TEXT, "lm", box[2] - x - 160, center=True)
    k.text((x + 86, box[1] + 90), p.get("sub", ""), 23, 500, MUTED, "lm", box[2] - x - 160)
    k.icon("chevron", box[2] - 60, (box[1] + box[3]) / 2 - 18, 36, MUTED)
    return k.im


# ---------- renderer registry (called by the backend: RENDER[kind](**param)) ----------
RENDER = {
    "header": header, "nav": nav, "tile": tile, "wide_buttons": wide_buttons, "kpi": kpi, "section": section,
    "space": space, "accent_line": accent_line, "session_card": session_card, "agent_card": agent_card,
    "kv_card": kv_card, "bar_card": bar_card, "chart": chart, "warning": warning,
    "empty": empty, "power_card": power_card, "project_card": project_card,
    "logo": lambda size=192: logo(size),
    "widget_icon": lambda size=192, badge="gui": widget_icon(size, badge),
}


def render(kind, param):
    im = RENDER[kind](**param)
    if im.mode == "RGBA" and kind != "logo":
        im = im.convert("RGB")
    return im


if __name__ == "__main__":                       # preview: python3 ccm_draw.py <folder>
    import sys
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    k = Canvas(DESIGN_W, 120 * ((len(ICON) + 8) // 9) + 40)
    for i, n in enumerate(sorted(ICON)):
        x, y = 20 + (i % 9) * 116, 20 + (i // 9) * 120
        k.icon_badge(n, x, y, 84, "orange", BG)
        k.text((x + 42, y + 100), n[:11], 16, 500, MUTED, "mm")
    k.im.save(os.path.join(out, "icon.png"))
    logo(192).save(os.path.join(out, "logo.png"))
    print("ok")
