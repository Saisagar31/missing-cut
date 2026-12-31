"""The 24 illustrative shots. Every scene draws in a 1280x720 space; t is seconds 0..4."""
import math
import random
from functools import lru_cache

from PIL import Image, ImageDraw

FPS, FRAMES, W, H = 30, 120, 1280, 720


# ---------- helpers ----------
def ease(t, a, b):
    u = min(1.0, max(0.0, (t - a) / (b - a)))
    return u * u * (3 - 2 * u)


def mix(a, b, u):
    return a + (b - a) * u


def tone(c, k):
    """k<1 darkens, k>1 lightens toward white."""
    return tuple(int(v * k) if k <= 1 else int(v + (255 - v) * (k - 1)) for v in c)


def wave(t, hz, phase=0.0):
    return math.sin(2 * math.pi * (hz * t + phase))


@lru_cache(maxsize=256)
def _radial(d):
    g = Image.radial_gradient("L").point(lambda v: max(0, 255 - v) ** 2 // 255)
    return g.resize((d, d), Image.BILINEAR)


class Canvas:
    def __init__(self, img, k):
        self.img, self.k = img, k
        self.d = ImageDraw.Draw(img)

    def _p(self, pts):
        return [(x * self.k, y * self.k) for x, y in pts]

    def rect(self, x0, y0, x1, y1, fill, r=0):
        if x1 < x0 or y1 < y0:
            return
        box = [x0 * self.k, y0 * self.k, x1 * self.k, y1 * self.k]
        if r:
            self.d.rounded_rectangle(box, r * self.k, fill=fill)
        else:
            self.d.rectangle(box, fill=fill)

    def ell(self, x, y, rx, ry, fill):
        k = self.k
        self.d.ellipse([(x - rx) * k, (y - ry) * k, (x + rx) * k, (y + ry) * k], fill=fill)

    def arc(self, x, y, rx, ry, a0, a1, fill, width):
        k = self.k
        self.d.arc([(x - rx) * k, (y - ry) * k, (x + rx) * k, (y + ry) * k],
                   a0, a1, fill=fill, width=max(1, round(width * k)))

    def poly(self, pts, fill):
        self.d.polygon(self._p(pts), fill=fill)

    def line(self, pts, fill, width):
        self.d.line(self._p(pts), fill=fill, width=max(1, round(width * self.k)), joint="curve")
        for x, y in (pts[0], pts[-1]):
            self.ell(x, y, width / 2, width / 2, fill)

    def curve(self, a, b, c, fill, width, n=24):
        pts = [tuple((1 - u) ** 2 * a[i] + 2 * u * (1 - u) * b[i] + u * u * c[i] for i in (0, 1))
               for u in (j / n for j in range(n + 1))]
        self.line(pts, fill, width)

    def veil(self, pts, color, alpha):
        """Translucent polygon (light beams, spill, shadow)."""
        if alpha <= 0:
            return
        p = self._p(pts)
        x0, y0 = int(max(0, min(x for x, _ in p))), int(max(0, min(y for _, y in p)))
        x1 = int(min(self.img.width, max(x for x, _ in p) + 1))
        y1 = int(min(self.img.height, max(y for _, y in p) + 1))
        if x1 <= x0 or y1 <= y0:
            return
        mask = Image.new("L", (x1 - x0, y1 - y0), 0)
        ImageDraw.Draw(mask).polygon([(x - x0, y - y0) for x, y in p], fill=int(255 * min(1, alpha)))
        self.img.paste(color, (x0, y0, x1, y1), mask)

    def glow(self, x, y, r, color, alpha=0.6):
        d = max(2, int(2 * r * self.k))
        if alpha <= 0:
            return
        step = int(min(1, alpha) * 32)
        mask = _radial(d).point(lambda v: v * step // 32)
        px, py = int(x * self.k - d / 2), int(y * self.k - d / 2)
        self.img.paste(color, (px, py, px + d, py + d), mask)

    def gradient(self, top, bottom, y0=0, y1=H):
        n = 64
        for i in range(n):
            a, b = y0 + (y1 - y0) * i / n, y0 + (y1 - y0) * (i + 1) / n
            self.rect(0, a, W, b + 1, tuple(int(mix(top[j], bottom[j], i / (n - 1))) for j in range(3)))


# ---------- the character rig ----------
SKIN = [(244, 194, 160), (214, 154, 112), (166, 108, 74), (122, 78, 56), (232, 172, 128)]
INK = (38, 26, 32)


def look(skin=0, hair=(40, 28, 30), style="short", top=(200, 90, 80), bottom=(52, 58, 84),
         shoes=(34, 30, 38), skirt=None, trim=(250, 238, 210), extra=None):
    return dict(skin=SKIN[skin % 5], hair=hair, style=style, top=top, bottom=bottom,
                shoes=shoes, skirt=skirt, trim=trim, extra=extra)


def _joint(a, b, l1, l2, bend):
    """Two-bone IK: returns (elbow, reachable end)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    d = math.hypot(dx, dy) or 1e-6
    ux, uy = dx / d, dy / d
    d = min(max(d, abs(l1 - l2) + 1e-3), l1 + l2 - 1e-3)
    along = (l1 * l1 - l2 * l2 + d * d) / (2 * d)
    off = math.sqrt(max(0, l1 * l1 - along * along)) * bend
    elbow = (a[0] + ux * along - uy * off, a[1] + uy * along + ux * off)
    return elbow, (a[0] + ux * d, a[1] + uy * d)


def person(c, x, ground, h, lk, *, hands=((-.17, .30), (.17, .30)), feet=((-.07, 0), (.07, 0)),
           lean=0.0, bob=0.0, tilt=0.0, view="front", face=1, mouth=0.3, bow=0.0, swirl=0.0,
           phase=0.0, sit=False, blink=False, arm_len=1.0):
    """hands are offsets from the chest in units of h (+x right, +y down); feet are (dx, lift).
    Returns the two hand positions so scenes can put things in them."""
    side = view == "side"
    hip = (x, ground - h * (.25 if sit else .42) + bob * h)
    chest = (x + lean * h, hip[1] - h * (.27 - .13 * bow))
    head = (chest[0] + lean * h * .25 + tilt * h, chest[1] - h * (.15 - .17 * bow))
    r = h * .105
    sw, hw = (h * .045, h * .035) if side else (h * .105, h * .075)
    skin, top = lk["skin"], lk["top"]

    if lk["style"] in ("long", "curly") and view != "back":
        c.ell(head[0] - (face * r * .35 if side else 0), head[1] + r * .5, r * 1.12, r * 1.45, lk["hair"])

    for s, (fx, lift) in zip((-1, 1), feet):
        root = (hip[0] + s * hw * .6, hip[1])
        foot = (x + fx * h, ground - lift * h - h * .02)
        if sit:
            knee = (root[0] + s * h * .17, hip[1] + h * .1)
            foot = (root[0] - s * h * .03, ground - h * .04)
        else:
            knee, foot = _joint(root, foot, h * .202, h * .202, -face if side else -s * .35)
        leg = tone(lk["bottom"], .85 if s < 0 else 1)
        c.line([root, knee, foot], leg, h * .068)
        c.ell(foot[0] + (face if side else s) * h * .018, foot[1] + h * .008, h * .048, h * .028, lk["shoes"])

    ends = []

    def arm(s, hand):
        root = (chest[0] + s * sw * .92, chest[1] - h * .02)
        goal = (chest[0] + hand[0] * h, chest[1] + hand[1] * h)
        seg = h * .17 * arm_len  # shortened to fake foreshortening when the arms reach toward us
        if side:
            elbow, end = _joint(root, goal, seg, seg, face)
        else:  # of the two solutions take the elbow that falls outward and down
            elbow, end = max((_joint(root, goal, seg, seg, b) for b in (-1, 1)),
                             key=lambda j: s * j[0][0] + j[0][1])
        sleeve = tone(top, .86 if s < 0 else 1.06)
        c.line([elbow, end], skin, h * .045)
        c.line([root, elbow], sleeve, h * .066)
        c.ell(end[0], end[1], h * .033, h * .033, skin)
        ends.append(end)

    if side:
        arm(-1, hands[0])

    c.poly([(chest[0] - sw, chest[1] - h * .03), (chest[0] + sw, chest[1] - h * .03),
            (hip[0] + hw, hip[1] + h * .02), (hip[0] - hw, hip[1] + h * .02)], top)
    c.ell(chest[0], chest[1] - h * .02, sw, h * .045, top)
    c.ell(hip[0], hip[1] + h * .012, hw, h * .035, lk["bottom"])
    if lk["extra"] == "apron":
        c.poly([(chest[0] - sw * .6, chest[1] + h * .05), (chest[0] + sw * .6, chest[1] + h * .05),
                (hip[0] + hw * 1.1, hip[1] + h * .12), (hip[0] - hw * 1.1, hip[1] + h * .12)], lk["trim"])

    if lk["skirt"]:
        flare = h * (.12 + .11 * swirl)
        hem = hip[1] + h * (.25 - .06 * swirl)
        n = 16
        edge = [(hip[0] - flare + 2 * flare * i / n + h * .025 * swirl * wave(phase, 1, i / 9),
                 hem + h * (.012 + .028 * swirl) * wave(phase, 1, i / 4)) for i in range(n + 1)]
        waist = [(hip[0] + hw, hip[1] - h * .03), (hip[0] - hw, hip[1] - h * .03)]
        c.poly(waist + edge, lk["skirt"])
        for i in range(2, n, 4):
            c.poly([waist[1], edge[i], edge[i + 2]], tone(lk["skirt"], .84))
        c.line(edge, lk["trim"], h * .022)
        c.line([waist[1], waist[0]], lk["trim"], h * .026)

    if lk["extra"] == "sash":
        a = (chest[0] - sw * .8, chest[1] - h * .03)
        c.line([a, (chest[0] + sw * .2, chest[1] + h * .12), (hip[0] + hw, hip[1])], lk["trim"], h * .035)
        tail = (a[0] - h * (.13 + .07 * swirl) * face, a[1] + h * (.3 - .08 * swirl + .04 * wave(phase, 1)))
        c.curve(a, (a[0] - h * .17 * face, a[1] + h * (.1 + .03 * wave(phase, 1, .3))), tail, lk["trim"], h * .032)

    if not side:
        arm(-1, hands[0])
    arm(1, hands[1])

    c.line([(chest[0], chest[1] - h * .03), (head[0], head[1] + r * .7)], tone(skin, .88), h * .045)
    hx, hy = head
    hair = lk["hair"]
    if view == "back":
        c.ell(hx, hy, r, r * 1.04, hair)
        for s in (-1, 1):
            c.ell(hx + s * r * .97, hy + r * .15, r * .14, r * .2, skin)
        if lk["style"] in ("long", "curly"):
            c.rect(hx - r, hy, hx + r, hy + r * 1.5, hair, r * .7)
    else:
        c.ell(hx, hy, r * .94, r, skin)
        # hair cap over the crown; a bow shows mostly crown
        c.d.chord([(hx - r * 1.02) * c.k, (hy - r * 1.1) * c.k, (hx + r * 1.02) * c.k, (hy + r * (.55 + bow)) * c.k],
                  180, 360, fill=hair)
        if side:
            c.ell(hx - face * r * .52, hy - r * .05, r * .5, r * .78, hair)
            c.ell(hx + face * r * .93, hy + r * .16, r * .14, r * .13, skin)
        else:
            c.ell(hx - r * .45, hy - r * .62, r * .55, r * .36, hair)
    st = lk["style"]
    if st == "bun":
        c.ell(hx - (face * r * .7 if side else 0), hy - r * 1.08, r * .46, r * .42, hair)
        c.arc(hx - (face * r * .7 if side else 0), hy - r * .98, r * .42, r * .3, 0, 180, lk["trim"], r * .13)
    elif st == "curly":
        for i in range(7):
            a = math.pi * (1 + i / 6)
            c.ell(hx + math.cos(a) * r * .9, hy - r * .15 + math.sin(a) * r * .9, r * .33, r * .33, hair)
    elif st == "cap":
        c.d.chord([(hx - r * 1.05) * c.k, (hy - r * 1.2) * c.k, (hx + r * 1.05) * c.k, (hy + r * .35) * c.k],
                  180, 360, fill=lk["trim"])
        c.line([(hx, hy - r * .45), (hx + face * r * 1.4, hy - r * .42)], lk["trim"], r * .2)

    if view != "back" and bow < .5:
        eyes = (face * r * .45,) if side else (-r * .36, r * .36)
        ey = hy + r * .1
        for ex in eyes:
            if blink:
                c.line([(hx + ex - r * .11, ey), (hx + ex + r * .11, ey)], INK, r * .07)
            else:
                c.ell(hx + ex, ey, r * .095, r * .13, INK)
                c.ell(hx + ex + r * .03, ey - r * .045, r * .032, r * .032, (255, 255, 255))
            c.arc(hx + ex, ey - r * .14, r * .17, r * .15, 215, 325, hair, r * .07)
            c.ell(hx + ex * 1.45, ey + r * .27, r * .14, r * .08, tone((226, 110, 105), 1.1) if skin[0] > 200 else tone(skin, .9))
        mx, my = hx + (face * r * .55 if side else 0), hy + r * .5
        if mouth > .45:
            c.ell(mx, my, r * (.1 + .12 * (not side)), r * .2 * mouth, (120, 40, 50))
        else:
            c.arc(mx, my - r * .1, r * (.14 if side else .27), r * .2, 25, 155, (130, 52, 56), r * .08)
        if lk["extra"] == "glasses":
            for ex in eyes:
                c.arc(hx + ex, ey, r * .25, r * .25, 0, 360, INK, r * .065)
            if not side:
                c.line([(hx - r * .11, ey), (hx + r * .11, ey)], INK, r * .06)
    if lk["extra"] == "glasses" and view != "back":  # the director's scarf
        c.line([(chest[0] - sw * .4, chest[1] - h * .04), (chest[0] + sw * .1, chest[1] + h * .03),
                (chest[0] + sw * .15, chest[1] + h * .17)], lk["trim"], h * .036)
    if lk["extra"] == "headset":
        c.arc(hx, hy, r * 1.12, r * 1.18, 190, 350, (20, 20, 26), r * .16)
        c.ell(hx - face * r * .2, hy + r * .1, r * .28, r * .36, (20, 20, 26))
        c.line([(hx - face * r * .2, hy + r * .3), (hx + face * r * .5, hy + r * .65)], (20, 20, 26), r * .09)
    return ends


def walking(t, hz=1.6, amp=.1, phase=0.0):
    """Feet for a walk cycle plus the matching body bob."""
    a, b = wave(t, hz / 2, phase), wave(t, hz / 2, phase + .25)
    return ((a * amp, max(0, b) * .06), (-a * amp, max(0, -b) * .06)), -abs(b) * .012


# ---------- shared sets ----------
MARIGOLD, CREAM, TEAL, CORAL = (242, 166, 59), (250, 238, 210), (32, 132, 128), (232, 108, 86)
MINT, LAMP, WOOD = (183, 239, 214), (255, 196, 112), (146, 96, 64)
RED, COBALT, IVORY, GOLD = (158, 40, 52), (56, 92, 188), (244, 236, 220), (240, 190, 70)


def string_lights(c, y, sag, n=14, t=0.0, x0=-20, x1=1300):
    mid = (x0 + x1) / 2
    c.curve((x0, y), (mid, y + sag * 2), (x1, y), (24, 40, 40), 3)
    for i in range(n):
        u = (i + .5) / n
        bx, by = mix(x0, x1, u), y + 4 * sag * u * (1 - u) + 10
        c.glow(bx, by, 44, LAMP, .42 + .1 * wave(t, .7, i * .31))
        c.ell(bx, by, 6.5, 9, (255, 228, 168))


def campus(c, ground=520):
    c.gradient((8, 34, 40), (34, 88, 84), 0, ground)
    for x, y in ((90, 70), (260, 130), (520, 60), (770, 110), (990, 50), (1190, 140)):
        c.ell(x, y, 2, 2, (190, 220, 210))
    for x0, w, hgt in ((-20, 250, 200), (260, 150, 130), (940, 170, 160), (1130, 180, 240)):
        c.rect(x0, ground - hgt, x0 + w, ground, (15, 50, 54))
        for wx in range(x0 + 22, x0 + w - 30, 44):
            for wy in range(ground - hgt + 24, ground - 40, 46):
                c.rect(wx, wy, wx + 16, wy + 22, (206, 156, 92) if (wx + wy) % 3 else (28, 70, 72), 4)
    c.gradient((44, 66, 64), (20, 36, 40), ground, H)


def fest_stage(c):
    """One stage for C04-C07 and C11: same backdrop, same floor, same lamps."""
    c.gradient((8, 32, 38), (26, 76, 74), 0, 500)
    for i, col in enumerate((TEAL, MARIGOLD, TEAL, CORAL, TEAL, MARIGOLD, TEAL)):
        x = 130 + i * 146
        c.rect(x, 90, x + 138, 500, tone(col, .42), 6)
        c.arc(x + 69, 210, 44, 44, 0, 360, tone(col, .72), 6)
    for x in (100, 1180):
        c.rect(x - 16, 60, x + 16, 500, tone(WOOD, .55), 8)
        c.glow(x, 110, 190, LAMP, .4)
    c.poly([(0, 500), (1280, 500), (1280, 720), (0, 720)], WOOD)
    for i in range(-8, 9):
        c.line([(640 + i * 90, 500), (640 + i * 190, 720)], tone(WOOD, .8), 3)
    c.rect(0, 500, 1280, 510, tone(WOOD, 1.25))


def curtains(c, gap, top=0, color=RED, sway=0.0):
    """Two pleated drapes leaving `gap` px open around the centre."""
    edge = 640 - gap / 2
    for s in (0, 1):
        def mx(x):
            return 1280 - x if s else x
        pts = [(mx(-40), top), (mx(edge), top), (mx(edge + 14 * sway), 420), (mx(edge - 8), H), (mx(-40), H)]
        c.poly(pts, color)
        w = (edge + 40) / 8
        for i in range(8):
            a = -40 + i * w
            c.veil([(mx(a), top), (mx(a + w * .45), top), (mx(a + w * .55 + 10 * sway), H), (mx(a - w * .05), H)],
                   (40, 6, 16) if i % 2 else (210, 80, 80), .28)
        c.line([(mx(edge - 2), top), (mx(edge + 12 * sway), 420), (mx(edge - 10), H)], GOLD, 7)


def theatre_stage(c):
    """One stage for T04, T05, T08, T09: red drapes, valance, boards."""
    c.gradient((40, 20, 34), (84, 46, 66), 0, 500)
    for i in range(12):
        x = 90 + i * 96
        c.rect(x, 60, x + 52, 500, (98, 52, 72), 20)
    c.gradient((150, 106, 74), (84, 56, 48), 500, H)
    for i in range(-8, 9):
        c.line([(640 + i * 90, 500), (640 + i * 200, 720)], (108, 72, 54), 3)
    curtains(c, 1010)
    c.rect(0, 0, 1280, 62, RED)
    for x in range(0, 1281, 128):
        c.ell(x + 64, 60, 70, 30, RED)
        c.arc(x + 64, 60, 70, 30, 0, 180, GOLD, 4)


def rehearsal_room(c):
    c.gradient((92, 62, 80), (128, 88, 88), 0, 500)
    c.gradient((164, 116, 80), (104, 70, 56), 500, H)
    for i in range(-8, 9):
        c.line([(640 + i * 100, 500), (640 + i * 190, 720)], (128, 88, 64), 3)
    c.rect(0, 492, 1280, 504, (70, 44, 54))


def work_light(c, x, y, aim_x, aim_y, spread=170, alpha=.16):
    c.veil([(x - 18, y + 14), (x + 18, y + 14), (aim_x + spread, aim_y), (aim_x - spread, aim_y)], (255, 222, 170), alpha)
    c.line([(x, 0), (x, y)], (30, 22, 30), 7)
    c.poly([(x - 30, y), (x + 30, y), (x + 22, y - 36), (x - 22, y - 36)], (30, 22, 30))
    c.ell(x, y + 4, 28, 12, (255, 236, 196))
    c.glow(x, y + 6, 80, (255, 222, 170), .7)


FEST_HAIR = [(42, 28, 30), (28, 22, 30), (78, 46, 34), (30, 24, 24), (60, 36, 40)]


def fest_dancer(i):
    return look(i, FEST_HAIR[i % 5], "bun", top=MARIGOLD, bottom=(96, 40, 62), skirt=TEAL, extra="sash",
                shoes=SKIN[i % 5])


def stage_dancer(i):
    return look(i + 1, FEST_HAIR[i % 5], "bun", top=COBALT, bottom=(30, 34, 74), skirt=IVORY, trim=GOLD,
                extra="sash", shoes=SKIN[(i + 1) % 5])


def dance_pose(t, phase=0.0):
    """Shared choreography: up, open, diagonal, turn. One beat per second."""
    poses = [((-.14, -.30), (.14, -.30)), ((-.36, -.02), (.36, -.02)),
             ((-.30, .16), (.22, -.32)), ((-.22, -.32), (.30, .16))]
    u = (t + phase) % 4
    i = int(u)
    k = ease(u - i, .35, .95)
    a, b = poses[i], poses[(i + 1) % 4]
    hands = tuple((mix(a[s][0], b[s][0], k), mix(a[s][1], b[s][1], k)) for s in (0, 1))
    step = wave(t, 1, phase)
    feet = ((-.07 + .06 * step, max(0, step) * .07), (.07 + .06 * step, max(0, -step) * .07))
    return dict(hands=hands, feet=feet, lean=.035 * step, bob=-abs(wave(t, 1, phase)) * .025,
                swirl=.35 + .65 * abs(wave(t, .5, phase)), phase=t * 1.3 + phase)


def confetti(c, t, start, n=110, seed=3):
    rng = random.Random(seed)
    for _ in range(n):
        x, delay, speed, size = rng.uniform(0, W), rng.uniform(0, 1.4), rng.uniform(190, 330), rng.uniform(6, 12)
        col, ph = rng.choice((MARIGOLD, CORAL, MINT, CREAM, GOLD)), rng.random()
        u = t - start - delay * .6
        if u < 0:
            continue
        y = (-20 + speed * u + delay * 160) % 760
        px, flip = x + 26 * wave(t, .8, ph), abs(wave(t, 1.7, ph)) * .8 + .2
        c.poly([(px - size, y), (px, y - size * flip), (px + size, y), (px, y + size * flip)], col)


def chair(c, x, y, s=1.0, col=(176, 112, 70)):
    """y is the floor under the legs."""
    for dx in (-30, 30):
        c.line([(x + dx * s, y), (x + dx * s * .9, y - 58 * s)], col, 8 * s)
    c.rect(x - 38 * s, y - 68 * s, x + 38 * s, y - 56 * s, tone(col, 1.3), 4 * s)
    for dx in (-28, 28):
        c.line([(x + dx * s, y - 66 * s), (x + dx * s * 1.05, y - 128 * s)], col, 7 * s)
    c.rect(x - 34 * s, y - 128 * s, x + 34 * s, y - 102 * s, tone(col, 1.3), 6 * s)


def blinking(t, phase=0.0):
    return (t + phase) % 2.3 < .1


# ---------- festival ----------
def c01(c, t):
    """Volunteers restore the projector; the beam comes on."""
    campus(c, 540)
    string_lights(c, 40, 34, 13, t)
    on = t >= 1.85 and not 1.98 <= t < 2.14
    c.line([(850, 100), (850, 590)], (60, 52, 50), 12)
    c.line([(1236, 100), (1236, 590)], (60, 52, 50), 12)
    c.rect(846, 104, 1240, 416, (246, 242, 220) if on else (86, 104, 106), 8)
    if on:
        c.glow(1043, 260, 330, (255, 244, 205), .35)
        c.rect(866, 122, 1220, 398, (122, 200, 210), 4)
        c.ell(1120, 200, 40, 40, (255, 206, 90))
        c.d.chord([v * c.k for v in (870, 290, 1130, 530)], 180, 360, fill=(62, 150, 112))
        c.d.chord([v * c.k for v in (990, 320, 1216, 476)], 180, 360, fill=(36, 116, 96))
        c.rect(866, 396, 1220, 398, (36, 116, 96))
    got = ease(t, 2.1, 2.7)
    person(c, 570, 640, 360, look(2, (30, 24, 28), "curly", top=MINT, bottom=(58, 64, 94)),
           hands=((mix(-.1, -.24, got), mix(.18, -.34, got)), (mix(.02, .3, got), mix(.22, -.1, got))),
           lean=mix(-.05, .02, got), mouth=.2 + .7 * got, bob=-.02 * got * abs(wave(t, 2)), blink=blinking(t))
    for x in (342, 700):
        c.line([(x, 486), (x + (-14 if x < 500 else 14), 650)], tone(WOOD, .6), 18)
    c.rect(310, 466, 730, 496, WOOD, 8)
    c.rect(428, 372, 604, 466, (222, 226, 224), 18)
    c.rect(452, 392, 520, 402, (100, 110, 116), 4)
    c.rect(452, 414, 520, 424, (100, 110, 116), 4)
    c.rect(596, 394, 632, 448, (64, 72, 82), 10)
    c.ell(630, 421, 11, 22, (255, 250, 224) if on else (120, 140, 158))
    c.ell(566, 450, 7, 7, (90, 240, 130) if t >= 1.75 else (240, 80, 70))
    plug = ease(t, .35, 1.7)
    px, py = mix(330, 428, plug), mix(520, 436, plug) - 40 * math.sin(plug * math.pi)
    c.curve((40, 690), (250, 700), (px - 22, py), (24, 24, 30), 11)
    person(c, 285 + 18 * plug, 660, 400, look(1, (46, 30, 28), "short", top=CORAL, bottom=(44, 74, 96)),
           view="side", face=1, lean=.09 * plug + .02,
           hands=(((px - 340) / 400, .1), ((px - 30 - (285 + 18 * plug)) / 400 - .02, (py - 388) / 400)),
           feet=((-.1, 0), (.09, 0)), mouth=.6 * ease(t, 2.1, 2.5))
    c.rect(px - 26, py - 13, px + 2, py + 13, (50, 54, 62), 5)
    if 1.7 <= t < 1.95:
        for a in range(0, 360, 45):
            ra = math.radians(a)
            c.line([(428 + 20 * math.cos(ra), 436 + 20 * math.sin(ra)), (428 + 42 * math.cos(ra), 436 + 42 * math.sin(ra))], GOLD, 5)
    if on:
        c.veil([(636, 408), (866, 122), (866, 398), (636, 436)], (255, 244, 205), .42 + .03 * wave(t, 3))
        c.glow(634, 421, 74, (255, 250, 220), .9)
        rng = random.Random(8)
        for _ in range(22):
            u, v = (rng.random() + t * .07) % 1, rng.random()
            c.ell(mix(646, 860, u), mix(422 + (v - .5) * 26, mix(140, 380, v), u), 2.4, 2.4, (255, 252, 234))


def c02(c, t):
    """A queue shuffling forward through the gate."""
    campus(c, 520)
    string_lights(c, 70, 40, 14, t)
    c.rect(1010, 190, 1250, 610, tone(TEAL, .55))
    c.rect(1040, 280, 1190, 610, (255, 208, 130), 60)
    c.glow(1115, 420, 200, LAMP, .5)
    person(c, 1115, 610, 300, look(3, FEST_HAIR[1], "cap", top=MARIGOLD, trim=CORAL),
           hands=((-.2, .14), (.16 + .05 * wave(t, 1.3), -.2)), mouth=.6)
    c.rect(1040, 500, 1190, 610, tone(TEAL, .75))
    c.rect(1030, 492, 1200, 512, WOOD, 6)
    c.poly([(975, 200), (1130, 120), (1285, 200)], CORAL)
    c.rect(985, 196, 1275, 232, MARIGOLD, 8)
    c.line([(40, 660), (900, 660)], (210, 170, 90), 6)
    for x in range(60, 920, 215):
        c.line([(x, 640), (x, 712)], GOLD, 9)
        c.ell(x, 638, 9, 9, GOLD)
    lks = [look(i, FEST_HAIR[i % 5], ("short", "long", "curly", "bun", "cap", "short")[i],
                top=(CORAL, MINT, MARIGOLD, (130, 120, 200), CREAM, (90, 160, 210))[i], trim=CORAL) for i in range(6)]
    for i in range(5, -1, -1):
        moved, stepping = 0.0, False
        for beat in (0, 1.35, 2.7):
            a = beat + (5 - i) * .11
            moved += 92 * ease(t, a, a + .75)
            stepping |= a < t < a + .75
        x = -60 + i * 150 + moved
        ft, bob = walking(t, 2.7, .09, i * .2) if stepping else (((-.05, 0), (.05, 0)), .004 * wave(t, .6, i * .3))
        swing = .06 * wave(t, 1.35, i * .2) if stepping else 0
        if x < 1000:
            person(c, x, 640, 310 - (i % 3) * 16, lks[i], view="side", face=1, feet=ft, bob=bob,
                   hands=((-.03 - swing, .29), (.05 + swing, .28)), lean=.02,
                   tilt=.012 * wave(t, .5, i * .4), blink=blinking(t, i * .5))


def c03(c, t):
    """Doors swing open, light spills, people go in."""
    campus(c, 510)
    c.rect(300, 90, 980, 560, (40, 84, 86), 10)
    c.poly([(280, 100), (640, 20), (1000, 100)], tone(CORAL, .7))
    for x in (345, 855):
        for y in (150, 330):
            c.rect(x, y, x + 80, y + 110, (255, 196, 112) if y > 200 else (90, 130, 130), 36)
    o = ease(t, .45, 1.9)
    c.rect(470, 180, 810, 560, (255, 214, 140), 8)
    c.rect(520, 250, 760, 560, (255, 236, 190), 110)
    c.ell(640, 215, 90, 12, (190, 110, 70))
    for s, hinge in ((1, 470), (-1, 810)):
        free = hinge + s * mix(170, -88, o)
        drop = 58 * math.sin(o * math.pi / 2)
        c.poly([(hinge, 180), (free, 180 - drop), (free, 560 + drop), (hinge, 560)], tone(WOOD, mix(.85, .65, o)))
        for y0, y1 in ((215, 350), (385, 520)):
            x0, x1 = mix(hinge, free, .16), mix(hinge, free, .84)
            c.poly([(x0, y0 - drop * .3), (x1, y0 - drop * .7), (x1, y1 + drop * .7), (x0, y1 + drop * .3)], tone(WOOD, mix(1.05, .8, o)))
        c.ell(mix(hinge, free, .88), 375, mix(9, 4, o), 9, GOLD)
    c.veil([(640 - 165 * o, 560), (640 + 165 * o, 560), (640 + 560 * o, 720), (640 - 560 * o, 720)], (255, 214, 140), .55 * o)
    c.glow(640, 400, 420, (255, 214, 140), .45 * o)
    c.rect(440, 555, 840, 572, (150, 160, 150), 6)
    for i, (sx, start, col) in enumerate(((330, .9, CORAL), (910, 1.25, MINT), (520, 1.7, MARIGOLD), (790, 2.2, (130, 120, 200)))):
        u = ease(t, start, start + 2.1) * .93
        x = mix(sx, 600 + i * 30, u)
        ft, bob = walking(t, 2.2, .05, i * .27) if 0 < u < .93 else (((-.06, 0), (.06, 0)), 0)
        if u < .9 or t < 3.95:
            person(c, x, mix(760, 562, u), mix(380, 215, u), look(i, FEST_HAIR[i], ("short", "long", "curly", "bun")[i], top=col),
                   view="back", feet=ft, bob=bob, hands=((-.15, .29 + .03 * wave(t, 1.1, i * .3)), (.15, .29 - .03 * wave(t, 1.1, i * .3))))


def c04(c, t):
    """The host waves and speaks at a microphone."""
    fest_stage(c)
    string_lights(c, 36, 30, 13, t)
    c.veil([(560, 0), (720, 0), (880, 640), (400, 640)], (255, 236, 190), .14)
    c.ell(640, 645, 240, 40, tone(WOOD, 1.3))
    w = wave(t, 1.5)
    up = ease(t, .2, .9)
    person(c, 640, 652, 520, look(3, (28, 22, 30), "curly", top=CORAL, bottom=(40, 52, 80)),
           hands=((-.02 - .0 * w, .06), (mix(.16, .25 + .1 * w, up), mix(.3, -.2 - .02 * abs(w), up))),
           mouth=.35 + .6 * abs(wave(t, 2.3)) * (1 if t % 1.6 < 1.25 else 0), tilt=.012 * wave(t, .75),
           lean=.012 * wave(t, .75), blink=blinking(t, .8))
    c.line([(590, 672), (640, 650), (690, 672)], (26, 28, 34), 10)
    c.line([(640, 650), (620, 440), (624, 385)], (40, 44, 52), 9)
    c.line([(624, 392), (630, 356)], (24, 26, 32), 18)
    c.ell(632, 347, 19, 22, (150, 160, 170))
    for i in range(3):
        a = (t * 1.4 + i / 3) % 1
        c.arc(600, 345, 30 + 70 * a, 30 + 70 * a, 145, 215, tone(CREAM, 1 - .6 * a), 5)
    for i, x in enumerate((90, 270, 450, 850, 1030, 1200)):
        y = 700 + 6 * wave(t, .5, i * .37)
        c.ell(x, y - 24, 46, 48, (10, 30, 34))
        c.ell(x, y + 62, 90, 58, (10, 30, 34))


def c05(c, t):
    """Wide dance formation."""
    fest_stage(c)
    string_lights(c, 40, 34, 13, t)
    spread = 1 + .14 * math.sin(t / 4 * math.pi * 2)
    for i in (0, 4, 1, 3, 2):
        d = i - 2
        ph = 0 if abs(d) != 1 else .5
        y = 668 - abs(d) * 56
        x = 640 + d * 220 * spread
        c.ell(x, y, 80, 14, tone(WOOD, .65))
        person(c, x, y, 360 - abs(d) * 30, fest_dancer(i), mouth=.3, blink=blinking(t, i * .4), **dance_pose(t, ph))


def c06(c, t):
    """Close-up: face, arms and swirling costume of one festival dancer."""
    fest_stage(c)
    for i, (x, y) in enumerate(((150, 130), (330, 250), (1010, 170), (1180, 310), (900, 60), (380, 70))):
        c.glow(x + 16 * wave(t, .25, i * .2), y, 70 + 10 * (i % 3), LAMP, .55)
    c.veil([(0, 0), (1280, 0), (1280, 720), (0, 720)], (8, 32, 38), .22)
    s = wave(t, .5)
    q = wave(t, 1)
    x = 640 + 40 * s

    def ribbon(front):
        pts = []
        for i in range(40):
            a = t * 2.6 - i * .085
            if (math.sin(a) > 0) == front:
                pts.append((x + (400 - i * 3) * math.cos(a), 520 + 95 * math.sin(a) - i * 3))
                if len(pts) > 1:
                    c.line(pts[-2:], tone(CORAL, 1.1), 26 * (1 - i / 48))
            else:
                pts = []

    ribbon(False)
    person(c, x, 850, 820, fest_dancer(1),
           hands=((-.27 - .03 * q, -.08 - .16 * s), (.27 + .03 * q, -.08 + .16 * s)),
           tilt=.035 * s, lean=-.02 * s, swirl=1.1 + .4 * q, phase=t * 1.6,
           mouth=.25, blink=blinking(t, .9))
    ribbon(True)


def c07(c, t):
    """The same dance seen from the side wings."""
    fest_stage(c)
    for y in (120, 250):
        c.veil([(1280, y - 20), (1280, y + 30), (430, 690), (240, 600)], (255, 222, 160), .13)
        c.ell(1240, y, 30, 30, (255, 232, 180))
        c.glow(1240, y, 120, LAMP, .8)
    for i in range(3):
        ph = i * .5
        pose = dance_pose(t, ph)
        step = wave(t, 1, ph)
        pose.update(hands=((-.06 - .2 * max(0, step), .12 - .42 * max(0, step)), (.22 + .08 * step, -.1 - .22 * step)),
                    feet=((-.1 - .05 * step, max(0, step) * .12), (.1 + .05 * step, max(0, -step) * .12)))
        depth = (2 - i)
        x = 920 - depth * 155 + 50 * wave(t, .25, i * .15)
        c.ell(x, 690 - depth * 62, 90, 15, tone(WOOD, .65))
        person(c, x, 690 - depth * 62, 450 - depth * 70, fest_dancer(i), view="side", face=1, **pose)
    sway = wave(t, .35)
    c.poly([(0, 0), (330, 0), (292 + 10 * sway, 330), (250, 720), (0, 720)], (10, 40, 44))
    for x in (40, 120, 200, 262):
        c.veil([(x, 0), (x + 34, 0), (x + 14 + 9 * sway, 720), (x - 20, 720)], (2, 14, 18), .55)
    c.line([(330, 0), (292 + 10 * sway, 330), (250, 720)], tone(MARIGOLD, .65), 6)
    c.rect(1216, 0, 1280, 720, (8, 28, 32))
    c.rect(0, 0, 1280, 34, (8, 28, 32))


AUDIENCE_TOPS = [CORAL, MINT, MARIGOLD, (130, 120, 200), CREAM, (90, 160, 210), (210, 100, 140)]


def c08(c, t):
    """Audience clapping, seen from the front."""
    c.gradient((8, 30, 36), (24, 66, 66), 0, H)
    string_lights(c, 40, 46, 15, t)
    for row, (y, h, n, x0, dx) in enumerate(((450, 310, 8, 85, 160), (600, 370, 6, 130, 200), (790, 450, 5, 120, 260))):
        for i in range(n):
            k = row * 7 + i
            x = x0 + i * dx
            open_ = abs(wave(t, 1.35 + .12 * (k % 3), k * .13))
            cy = .035 - .03 * (k % 2)
            chair(c, x, y - h * .06, h / 240, (16, 48, 52))
            lk = look(k * 3, FEST_HAIR[k % 5], ("short", "long", "curly", "bun")[(k * 3) % 4],
                      top=tone(AUDIENCE_TOPS[k % 7], .72 + .14 * row), bottom=(30, 44, 60))
            a, b = person(c, x, y, h, lk, sit=True, arm_len=.72, hands=((-.012 - .085 * open_, cy), (.012 + .085 * open_, cy)),
                          mouth=.7 if k % 3 == 0 else .3, tilt=.015 * wave(t, .6, k * .2), blink=blinking(t, k * .3))
            if open_ < .22:
                mx, my = (a[0] + b[0]) / 2, a[1] - h * .02
                for ang in (-150, -90, -30):
                    ra = math.radians(ang)
                    c.line([(mx + h * .06 * math.cos(ra), my + h * .06 * math.sin(ra)),
                            (mx + h * .11 * math.cos(ra), my + h * .11 * math.sin(ra))], CREAM, h * .011)


def c09(c, t):
    """Cheering crowd with raised hands, from behind."""
    fest_stage(c)
    c.veil([(0, 0), (1280, 0), (1280, 720), (0, 720)], (8, 30, 36), .25)
    for i, a in enumerate((-1, 1)):
        x = 640 + a * 330 + 150 * wave(t, .4, i * .4)
        c.veil([(640 + a * 520 - 14, 0), (640 + a * 520 + 14, 0), (x + 110, 500), (x - 110, 500)], (255, 230, 170), .22)
    for i in range(5):
        pose = dance_pose(t, i * .25)
        person(c, 340 + i * 150, 440, 250, fest_dancer(i), **pose)
    for row, (y, h, n) in enumerate(((690, 270, 9), (820, 350, 7), (960, 440, 5))):
        for i in range(n):
            k = row * 11 + i
            x = (i + .5) * W / n + 30 * ((k % 3) - 1)
            jump = abs(wave(t, 1.15 + .1 * (k % 3), k * .17))
            shade = .34 + .16 * row
            lk = look(k, tone(FEST_HAIR[k % 5], .8), ("short", "long", "curly", "bun")[(k * 5) % 4],
                      top=tone(AUDIENCE_TOPS[k % 7], shade + .1))
            lk["skin"] = tone(lk["skin"], shade + .28)
            sway = .07 * wave(t, .9, k * .23)
            both = k % 4 != 3
            person(c, x, y - jump * h * .08, h, lk, view="back",
                   hands=((-.2 + sway, -.36 - .05 * jump), (.2 + sway, -.36 + .05 * jump) if both else (.17, .25)))


def trophy(c, x, y, s):
    c.glow(x, y - 30 * s, 150 * s, (255, 226, 130), .55)
    for d in (-1, 1):
        c.arc(x + d * 52 * s, y - 52 * s, 30 * s, 32 * s, 0, 360, GOLD, 10 * s)
    c.d.chord([v * c.k for v in (x - 56 * s, y - 150 * s, x + 56 * s, y - 4 * s)], 0, 180, fill=GOLD)
    c.rect(x - 60 * s, y - 90 * s, x + 60 * s, y - 72 * s, tone(GOLD, 1.35), 7 * s)
    c.rect(x - 10 * s, y - 14 * s, x + 10 * s, y + 24 * s, tone(GOLD, .82))
    c.rect(x - 42 * s, y + 20 * s, x + 42 * s, y + 46 * s, (112, 70, 46), 6 * s)
    c.ell(x - 24 * s, y - 52 * s, 8 * s, 18 * s, tone(GOLD, 1.6))


def c10(c, t):
    """A trophy lifted under confetti."""
    fest_stage(c)
    string_lights(c, 36, 30, 13, t)
    c.veil([(540, 0), (740, 0), (940, 660), (340, 660)], (255, 236, 190), .17)
    up = ease(t, .5, 1.8)
    for i, x in enumerate((320, 960)):
        cheer = ease(t, 1.5 + i * .12, 2.1 + i * .12)
        hop = abs(wave(t, 1.3, i * .4)) * cheer
        inward = 1 if i == 0 else -1
        person(c, x, 668 - 26 * hop, 385, look(i + 2, FEST_HAIR[i + 1], ("long", "short")[i], top=(MINT, CORAL)[i]),
               hands=((mix(-.02, -.22, cheer), mix(.08, -.3, cheer)), (mix(.02, .22, cheer), mix(.08, -.3, cheer))),
               mouth=.3 + .65 * cheer)
    bob = -.018 * abs(wave(t, 1.4)) * ease(t, 1.8, 2.2)
    h = 500
    ty = mix(.3, -.34, up)
    person(c, 640, 682, h, look(0, (40, 28, 30), "bun", top=MARIGOLD, bottom=(40, 60, 90), extra="sash"),
           hands=((-.075, ty), (.075, ty)), mouth=.35 + .6 * up, bob=bob, blink=blinking(t, 1.2))
    chest_y = 682 - h * .69 + bob * h
    trophy(c, 640, chest_y + ty * h - 24, 1.0)
    confetti(c, t, 1.5)


def c11(c, t):
    """Dancers bow while the curtain closes."""
    fest_stage(c)
    string_lights(c, 40, 34, 13, t)
    bow = ease(t, .4, 1.3) - ease(t, 2.0, 2.8) + .75 * ease(t, 3.0, 3.6)
    for i in range(5):
        x = 640 + (i - 2) * 140
        person(c, x, 650, 350, fest_dancer(i), bow=bow, mouth=.35,
               hands=((-.2, mix(.24, .2, bow)), (.2, mix(.24, .2, bow))), swirl=.15, phase=t)
    close = ease(t, 1.7, 3.95)
    curtains(c, mix(1330, 330, close), color=(24, 104, 104), sway=wave(t, .9) * math.sin(close * math.pi))
    c.rect(0, 0, 1280, 56, (18, 80, 82))
    for x in range(0, 1281, 128):
        c.ell(x + 64, 54, 70, 26, (18, 80, 82))
    c.ell(640, 728, 300, 20, (255, 214, 140))


def c12(c, t):
    """Crew coiling cables and stacking chairs."""
    fest_stage(c)
    c.veil([(0, 0), (1280, 0), (1280, 720), (0, 720)], (6, 22, 30), .3)
    work_light(c, 640, 90, 600, 660, 420, .13)
    for k in range(3):
        chair(c, 1090, 660 - k * 34)
    # second crew member fetches a chair and stacks it
    go = ease(t, .9, 2.5)
    x = mix(760, 990, go)
    moving = .9 < t < 2.5
    ft, bob = walking(t, 2.4, .09) if moving else (((-.07, 0), (.07, 0)), 0)
    lift = ease(t, .15, .9)
    drop = ease(t, 2.5, 3.1)
    cx = mix(mix(850, x + 92, lift), 1090, drop)
    cy = mix(mix(670, 540, lift), 660 - 3 * 34, drop)
    cy -= 60 * math.sin(drop * math.pi)
    person(c, x, 672, 400, look(2, (30, 24, 28), "cap", top=(72, 82, 100), bottom=(34, 40, 56), trim=MARIGOLD),
           view="side", face=1, feet=ft, bob=bob, lean=.05 + .05 * math.sin(drop * math.pi),
           hands=(((cx - 40 - x) / 400, (cy - 80 - 396) / 400), ((cx - 34 - x) / 400, (cy - 62 - 396) / 400)))
    chair(c, cx, cy)
    # first crew member winds the cable into a growing coil
    a = t * 2 * math.pi * 1.25
    hx, hy = 395 + 52 * math.cos(a), 455 + 52 * math.sin(a)
    person(c, 300, 680, 430, look(1, (46, 30, 28), "long", top=MINT, bottom=(44, 54, 74), extra="apron", trim=(90, 100, 120)),
           hands=((.06, .16), ((hx - 300) / 430, (hy - 383) / 430)), lean=.015 * math.cos(a), tilt=.02, mouth=.3)
    for i in range(2 + int(t * 1.6)):
        c.arc(326 + i * 2, 495 + i * 3, 34 + i * 2.5, 56 + i * 2, 0, 360, (246, 170, 52), 6)
    c.curve((326, 440), (hx, hy - 60), (hx, hy), (246, 170, 52), 7)
    tail = mix(1000, 470, t / 4)
    c.curve((hx, hy), (hx + 30, 700), (min(tail, 540), 684), (246, 170, 52), 7)
    c.line([(min(tail, 540), 684)] + [(u, 684 + 14 * math.sin(u / 34)) for u in range(540, int(tail), 12)] +
           [(max(tail, 540), 684)], (246, 170, 52), 7)


# ---------- theatre ----------
CAST_TOPS = [(196, 82, 76), (88, 150, 140), (214, 160, 70), (112, 104, 170), (200, 190, 170)]


def cast(i, **kw):
    lk = look(i + 2, FEST_HAIR[(i + 2) % 5], ("curly", "short", "long", "bun", "cap")[i % 5],
              top=CAST_TOPS[i % 5], bottom=(52, 48, 66), trim=IVORY)
    lk.update(kw)
    return lk


DIRECTOR = look(4, (186, 180, 182), "short", top=(54, 60, 82), bottom=(40, 38, 50), trim=(232, 120, 60), extra="glasses")


def t01(c, t):
    """The cast arrives at the rehearsal room."""
    rehearsal_room(c)
    c.rect(70, 130, 300, 500, (58, 36, 46), 6)
    c.rect(92, 152, 278, 500, (176, 214, 224))
    c.ell(230, 210, 26, 26, (255, 236, 180))
    c.poly([(92, 152), (34, 128), (34, 540), (92, 500)], (128, 82, 62))
    c.ell(50, 340, 6, 10, GOLD)
    c.veil([(92, 500), (278, 500), (520, 720), (0, 720)], (255, 240, 200), .22)
    c.rect(520, 130, 1010, 420, (70, 48, 64), 8)
    c.rect(534, 144, 996, 406, (150, 168, 186))
    for x in (640, 820):
        c.veil([(x, 144), (x + 60, 144), (x - 40, 406), (x - 100, 406)], (255, 255, 255), .2)
    c.rect(1070, 220, 1240, 234, (58, 36, 46), 4)
    for i, x in enumerate((1095, 1155, 1215)):
        c.ell(x, 268 + i % 2 * 8, 24, 38, CAST_TOPS[i + 2])
    work_light(c, 760, 84, 760, 640, 260, .1)
    for i in (3, 2, 1, 0):
        start = i * .55
        u = ease(t, start - .25, start + 2.7)
        x = mix(150, 1130 - i * 215, u)
        if t < start - .2:
            continue
        ft, bob = walking(t, 2.1, .1, i * .3) if u < .99 else (((-.06, 0), (.06, 0)), 0)
        wave_on = i == 0 and t > 2.5
        ends = person(c, x, 668 - i % 2 * 22, 370, cast(i), view="side", face=1, feet=ft, bob=bob,
                      hands=((-.08 - .03 * wave(t, 1.05, i * .3), .2),
                             (.14 + .05 * wave(t, 2), -.3) if wave_on else (.07 + .08 * wave(t, 1.05, i * .3), .27)),
                      mouth=.6 if wave_on else .3, lean=.02)
        bx, by = ends[0]
        c.line([(bx + 12, by - 70), (bx, by)], (40, 30, 40), 7)
        c.rect(bx - 40, by - 4, bx + 32, by + 46, ((70, 100, 130), (150, 80, 60), (90, 110, 70), (120, 70, 110))[i], 18)


def t02(c, t):
    """Cue check: a fader goes up and the stage lamp answers."""
    c.gradient((20, 14, 28), (44, 28, 44), 0, 520)
    c.gradient((96, 66, 52), (48, 32, 34), 520, H)
    on = ease(t, 1.5, 1.9)
    second = ease(t, 2.75, 3.1)
    c.line([(560, 74), (1240, 74)], (90, 84, 96), 12)
    for x, col, lvl, aim in ((760, (255, 214, 140), on, 820), (1090, (120, 170, 255), second, 1010)):
        lit = tuple(int(mix(70, v, lvl)) for v in col)
        c.veil([(x - 26, 124), (x + 26, 124), (aim + 170, 640), (aim - 170, 640)], col, .34 * lvl)
        c.ell(aim, 644, 185, 34, tuple(int(mix(b, v, .65 * lvl)) for b, v in zip((76, 52, 46), col)))
        c.line([(x, 74), (x, 92)], (90, 84, 96), 8)
        c.poly([(x - 24, 88), (x + 24, 88), (x + 40, 132), (x - 40, 132)], (60, 56, 70))
        c.ell(x, 132, 40, 12, lit)
        c.glow(x, 134, 110, col, lvl)
    chair(c, 900, 650, 1.35, (150, 100, 66))
    push = ease(t, 1.0, 1.8)
    push2 = ease(t, 2.3, 3.0)
    person(c, 205, 690, 440, look(1, (30, 24, 28), "short", top=(70, 92, 110), bottom=(36, 36, 52), extra="headset"),
           view="side", face=1, lean=.09,
           hands=((.3, .12), ((340 - 205) / 440 + .03 * push2, mix(.21, .1, push))), mouth=.2 + .5 * ease(t, 3.2, 3.5))
    c.poly([(268, 500), (540, 500), (566, 560), (250, 560)], (86, 80, 100))
    c.rect(250, 560, 566, 690, (58, 52, 72), 8)
    for i in range(6):
        x = 296 + i * 44
        lvl = push if i == 1 else push2 if i == 4 else .25
        c.line([(x, 510), (x - 4, 550)], (24, 20, 32), 6)
        c.rect(x - 15 - 4 * (1 - lvl), 540 - 34 * lvl, x + 13 - 4 * (1 - lvl), 554 - 34 * lvl, IVORY, 4)
        c.ell(x, 580, 6, 6, (90, 240, 130) if lvl > .9 else (230, 90, 70))
    c.ell(520, 484, 9, 9, (90, 240, 130) if on > .5 else (230, 90, 70))


def t03(c, t):
    """The director welcomes the seated cast."""
    rehearsal_room(c)
    for x in (120, 930):
        c.rect(x, 110, x + 230, 380, (70, 46, 64), 100)
        c.rect(x + 16, 126, x + 214, 364, (250, 206, 150), 90)
        c.line([(x + 115, 126), (x + 115, 364)], (70, 46, 64), 9)
    work_light(c, 640, 86, 640, 600, 280, .15)
    open_ = ease(t, .4, 1.3)
    second = ease(t, 2.2, 3.0)
    ends = person(c, 640 + 28 * wave(t, .25), 600, 440, DIRECTOR,
                  hands=((mix(-.14, -.37, second), mix(.2, -.06 + .03 * wave(t, 1.6), second)),
                         (mix(.06, .37, open_), mix(.1, -.1 + .04 * wave(t, 1.3), open_))),
                  mouth=.3 + .55 * abs(wave(t, 2.1)), lean=.015 * wave(t, .5), blink=blinking(t, .4))
    bx, by = ends[0]
    c.rect(bx - 34, by - 40, bx + 18, by + 30, (150, 100, 66), 6)
    c.rect(bx - 27, by - 30, bx + 11, by + 22, IVORY, 2)
    for i, x in enumerate((150, 370, 910, 1130)):
        nod = .006 * wave(t, 1.1, i * .3)
        hi = i == 2 and 1.9 < t < 3.6
        person(c, x, 712 - (i in (1, 2)) * 26, 380, cast(i), view="back", sit=True, bob=nod,
               hands=((-.16, .22), (.2 + .06 * wave(t, 2.4), -.34) if hi else (.16, .22)))


def t04(c, t):
    """Choreography travelling on stage left."""
    theatre_stage(c)
    drift = ease(t, 0, 4)
    cx = 300 + 150 * drift
    c.veil([(150, 62), (250, 62), (cx + 270, 680), (cx - 170, 680)], (255, 236, 200), .2)
    c.ell(cx + 50, 660, 230, 46, (190, 142, 100))
    chair(c, 1050, 600, 1.0)
    for i in (0, 1):
        pose = dance_pose(t * 1.5, i * .5 + 1)
        person(c, cx - 70 + i * 190, 640 + i * 40, 370 + i * 40, stage_dancer(i), **pose)


def t05(c, t):
    """The full ensemble circling."""
    theatre_stage(c)
    for x in (330, 640, 950):
        work_light(c, x, 100, 640 + (x - 640) * .5, 640, 200, .08)
    c.ell(640, 600, 420, 90, (168, 122, 86))
    spots = []
    for i in range(6):
        a = 2 * math.pi * (i / 6 + t * .11)
        spots.append((590 + 50 + 350 * math.cos(a), 596 + 82 * math.sin(a), i))
    for x, y, i in sorted(spots, key=lambda s: s[1]):
        h = 250 + (y - 514) * .55
        c.ell(x, y, h * .2, h * .035, (96, 66, 52))
        pose = dance_pose(t, 2)
        pose["hands"] = ((-.34, -.08 - .22 * wave(t, .75)), (.34, -.08 + .22 * wave(t, .75)))
        person(c, x, y, h, stage_dancer(i), **pose)


def t06(c, t):
    """The director, moved, rises from the house seats and applauds."""
    c.gradient((28, 16, 30), (70, 36, 50), 0, H)
    for row, y in enumerate((300, 420, 560)):
        for i in range(-1, 9):
            x = i * 170 + (row % 2) * 85
            c.rect(x, y - 70 + row * 4, x + 146, y + 120, tone(RED, .34 + .12 * row), 38)
    work_light(c, 250, 110, 620, 700, 330, .17)
    rise = ease(t, 1.5, 2.4)
    clap = abs(wave(t, 2.1)) if t > 2.3 else 1
    heart = ease(t, .25, .9)
    before = ((mix(-.2, -.005, heart), mix(.3, .02, heart)), (mix(.2, .045, heart), mix(.3, .03, heart)))
    after = ((-.008 - .085 * clap, .075), (.008 + .085 * clap, .075))
    hands = tuple(tuple(mix(before[s][j], after[s][j], rise) for j in (0, 1)) for s in (0, 1))
    person(c, 640, mix(1030, 900, rise), 800, DIRECTOR, hands=hands, arm_len=mix(1, .68, rise), mouth=.2 + .75 * ease(t, 1.0, 1.4),
           tilt=.02 * (1 - rise) * heart + .008 * wave(t, 1), blink=1.0 < t < 1.25)
    if .9 < t < 2.0:
        c.ell(590, mix(1030, 900, rise) - 800 * .84 + 24 + (t - .9) * 30, 5, 9, (170, 220, 255))
    c.rect(150, 610 + 0, 420, 760, tone(RED, .72), 56)
    c.rect(860, 610, 1130, 760, tone(RED, .72), 56)


def t07(c, t):
    """Cast members react in the wings: a double high-five and a jump."""
    theatre_stage(c)
    c.veil([(0, 0), (1280, 0), (1280, 720), (0, 720)], (20, 10, 26), .3)
    c.poly([(960, 0), (1280, 0), (1280, 720), (1030, 720), (985, 300)], tone(RED, .6))
    for x in (1020, 1100, 1190):
        c.veil([(x, 0), (x + 40, 0), (x + 56, 720), (x + 6, 720)], (40, 6, 16), .5)
    c.glow(180, 200, 330, (255, 222, 170), .4)
    hit = max(math.exp(-((t - b) / .28) ** 2) for b in (1.0, 2.8))
    for i, (x, f) in enumerate(((345, 1), (635, -1))):
        hop = hit * .9
        cheer = ease(t, 3.2, 3.6)
        high = (f * mix(.19, .34, hit), mix(.24, -.3, hit))
        low = (-f * mix(.19 + .03 * wave(t, 1.5), .24, cheer), mix(.24, -.3, cheer))
        person(c, x, 670 - 30 * hop, 450, cast(i), view="front",
               hands=(low, high) if f == 1 else (high, low), lean=.05 * f * hit, mouth=.3 + .65 * hit,
               feet=((-.09, .03 * hop), (.09, .03 * hop)))
    if hit > .82:
        for a in range(-180, 1, 36):
            ra = math.radians(a)
            c.line([(490 + 34 * math.cos(ra), 208 + 34 * math.sin(ra)), (490 + 72 * math.cos(ra), 208 + 72 * math.sin(ra))], IVORY, 7)
    jump = abs(wave(t, .9))
    clap = abs(wave(t, 2.2))
    person(c, 870, 660 - 85 * jump, 400, cast(2), hands=((-.02 - .1 * clap, -.3), (.02 + .1 * clap, -.3)),
           feet=((-.08, .07 * jump), (.08, .1 * jump)), mouth=.85)


def t08(c, t):
    """Close-up of the soloist turning."""
    theatre_stage(c)
    c.veil([(0, 0), (1280, 0), (1280, 720), (0, 720)], (24, 8, 30), .42)
    c.veil([(880, 0), (1060, 0), (760, 720), (190, 720)], (190, 210, 255), .2)
    c.glow(560, 300, 420, (180, 200, 255), .25)
    look_ = math.sin(t * math.pi / 2)
    rise = ease(t, .5, 2.0) - ease(t, 2.7, 3.9)
    person(c, 560 + 120 * ease(t, 0, 4), 1010, 940, stage_dancer(2),
           hands=((mix(-.13, -.06, rise), mix(.16, -.24, rise)), (mix(.3, .1, rise), mix(-.04, -.27, rise))),
           tilt=.04 * look_, lean=-.035 * look_, swirl=.5 + .5 * abs(look_), phase=t,
           mouth=.15, blink=1.9 < t < 2.35)
    rng = random.Random(5)
    for _ in range(36):
        x, y, s = rng.uniform(200, 1050), rng.uniform(0, 720), rng.uniform(1.5, 4)
        c.ell(x + 14 * wave(t, .3, y / 100), (y - 26 * t) % 720, s, s, (200, 212, 245))


def t09(c, t):
    """Dress run ending: final bow as the red curtain comes in."""
    theatre_stage(c)
    c.ell(640, 650, 420, 50, (180, 134, 94))
    bow = ease(t, .6, 1.6) - .35 * ease(t, 3.0, 3.8)
    for i in range(3):
        x = 500 + i * 185
        reach = ((-.25, mix(.24, .18, bow)), (.25, mix(.24, .18, bow)))
        person(c, x, 650, 345, stage_dancer(i), bow=bow, hands=reach, swirl=.2, phase=t * .5, mouth=.35)
    close = ease(t, 1.9, 4.0)
    curtains(c, mix(1020, 250, close), top=40, sway=wave(t, 1) * math.sin(close * math.pi))
    c.rect(0, 0, 1280, 52, tone(RED, .8))
    c.veil([(0, 0), (1280, 0), (1280, 720), (0, 720)], (10, 4, 14), .16)


def t10(c, t):
    """Notes and thanks around the director's notebook."""
    rehearsal_room(c)
    c.rect(480, 100, 800, 330, (60, 72, 74), 10)
    for i, y in enumerate((150, 195, 240, 285)):
        c.line([(515, y), (515 + mix(0, 250 - i * 30, ease(t, i * .5, i * .5 + .9)), y)], (210, 226, 214), 8)
        c.ell(503, y, 5, 5, GOLD)
    work_light(c, 640, 70, 640, 650, 420, .1)
    nod = .012 * max(0, wave(t, 1.2))
    thanks = ease(t, 2.6, 3.2)
    for i, (x, f) in enumerate(((150, 1), (325, 1), (955, -1), (1130, -1))):
        person(c, x, 660 - (i in (1, 2)) * 34, 390, cast(i + 1), view="side", face=f, lean=.02 * f + nod * f,
               tilt=f * nod * (1 + i % 2), bob=nod * .3,
               hands=((f * .0, mix(.29, .02, thanks)), (f * mix(.05, .14, thanks), mix(.28, -.02 + .04 * wave(t, 2.6, i * .2), thanks))),
               mouth=.2 + .6 * thanks)
    c.rect(590, 540, 690, 566, (112, 70, 46), 8)
    for x in (602, 678):
        c.line([(x, 560), (x + (-14 if x < 640 else 14), 660)], (112, 70, 46), 11)
    ends = person(c, 640, 668, 420, DIRECTOR, sit=False, bob=.1, feet=((-.09, 0), (.09, 0)),
                  hands=((-.1, .14), (mix(.03 + .035 * wave(t, 2.2), .03, thanks), mix(.11, .01, thanks))),
                  mouth=.3 + .45 * abs(wave(t, 1.9)), tilt=.012 * wave(t, .5), blink=blinking(t, 1.1))
    bx, by = ends[0]
    c.rect(bx - 34, by - 22, bx + 50, by + 40, (170, 60, 66), 6)
    c.rect(bx - 27, by - 17, bx + 44, by + 34, IVORY, 3)
    for k in range(4):
        c.line([(bx - 18, by - 7 + k * 11), (bx + 34 - k * 6, by - 7 + k * 11)], (110, 100, 120), 3)
    if t < 2.6:
        px, py = ends[1]
        c.line([(px - 16, py + 14), (px + 10, py - 20)], GOLD, 7)


def t11(c, t):
    """Two of the crew fold the painted backdrop."""
    rehearsal_room(c)
    for x in (180, 1100):
        work_light(c, x, 110, 640, 660, 160, .09)
    c.line([(120, 90), (1160, 90)], (50, 34, 44), 12)
    walk = ease(t, .5, 2.6)
    lx, rx = mix(230, 530, walk), mix(1050, 750, walk)
    top = 340 + 30 * math.sin(walk * math.pi)
    sag = mix(34, 150, walk)
    down = ease(t, 2.8, 3.6)
    n = 24
    upper = [(mix(lx + 40, rx - 40, i / n), top + sag * .35 * math.sin(math.pi * i / n) * (1 - down * .6)) for i in range(n + 1)]
    lower = [(x, y + mix(230, 130, down) + sag * .4 * math.sin(math.pi * i / n) + 9 * wave(t, 1.3, i / 7))
             for i, (x, y) in enumerate(upper)]
    c.poly(upper + lower[::-1], (40, 52, 108))
    w = rx - lx - 80
    for u, v in ((.14, .3), (.28, .62), (.45, .2), (.62, .7), (.78, .34), (.9, .6)):
        i = int(u * n)
        y = mix(upper[i][1], lower[i][1], v)
        c.ell(upper[i][0], y, 8, 8, GOLD)
        c.glow(upper[i][0], y, 26, GOLD, .4)
    c.ell(lx + 40 + w * .52, mix(upper[n // 2][1], lower[n // 2][1], .5), min(46, w * .12), 46 * (1 - down * .3), IVORY)
    if walk > .5:
        c.line([(640, upper[n // 2][1]), (640, lower[n // 2][1])], (26, 34, 76), 4)
    c.line(upper, GOLD, 8)
    c.line(lower, GOLD, 8)
    moving = .5 < t < 2.6
    for i, (x, f) in enumerate(((lx, 1), (rx, -1))):
        ft, bob = walking(t, 2.0, .08, i * .5) if moving else (((-.08, 0), (.08, 0)), 0)
        duck = .05 * math.sin(down * math.pi)
        hand = (f * .1, (upper[0][1] - (668 - 440 * .69)) / 440)
        person(c, x, 668, 440, cast(i + 1), view="side", face=f, feet=ft, bob=bob + duck, lean=.03 * f,
               hands=(hand, hand), mouth=.3 + .4 * ease(t, 3.5, 3.8))


def t12(c, t):
    """Carrying the props off the stage."""
    rehearsal_room(c)
    c.rect(1080, 140, 1280, 500, (32, 20, 30), 4)
    c.poly([(1080, 140), (1050, 122), (1050, 530), (1080, 500)], (128, 82, 62))
    for x in (60, 190):
        c.rect(x, 380, x + 120, 500, (110, 76, 56), 6)
        c.line([(x, 440), (x + 120, 440)], (86, 56, 44), 5)
    work_light(c, 500, 90, 500, 660, 300, .12)
    u = t * 140
    # trunk carried by two
    a, b = 230 + u, 530 + u
    ft, bob = walking(t, 2.2, .09)
    ft2, bob2 = walking(t, 2.2, .09, .3)
    person(c, b, 676, 410, cast(1), view="side", face=-1, feet=ft2, bob=bob2, lean=.03,
           hands=((-.17, .23), (-.17, .23)))
    person(c, a, 676, 410, cast(0), view="side", face=1, feet=ft, bob=bob, lean=.03,
           hands=((.17, .23), (.17, .23)))
    y = 676 - 410 * .46 + bob * 410
    c.rect(a + 54, y - 14, b - 54, y + 88, (132, 74, 52), 16)
    for x in (a + 96, b - 96):
        c.rect(x - 9, y - 14, x + 9, y + 88, GOLD)
    c.rect(a + 54, y + 16, b - 54, y + 28, (90, 48, 40))
    # hat stand
    hx = 900 + t * 70
    ft3, bob3 = walking(t, 1.8, .09, .6)
    person(c, hx - 80, 612, 340, cast(3), view="side", face=1, feet=ft3, bob=bob3, lean=.03,
           hands=((.2, .1), (.23, .0)))
    top = 290 + bob3 * 200
    c.line([(hx + 4, top), (hx - 2, 560)], (56, 36, 40), 10)
    for dx in (-30, 30):
        c.line([(hx, top + 30), (hx + dx, top + 4)], (56, 36, 40), 7)
        c.line([(hx - 2, 540), (hx + dx - 2, 570)], (56, 36, 40), 7)
    c.ell(hx + 32, top - 2, 30, 9, (214, 160, 70))
    c.ell(hx + 32, top - 12, 17, 16, (214, 160, 70))


# id -> (draw, handheld shake in px: the low-stability takes really are shaky)
SCENES = {
    "C01": (c01, 4), "C02": (c02, 2), "C03": (c03, 2), "C04": (c04, 3), "C05": (c05, 0), "C06": (c06, 0),
    "C07": (c07, 2), "C08": (c08, 2), "C09": (c09, 3), "C10": (c10, 0), "C11": (c11, 2), "C12": (c12, 7),
    "T01": (t01, 2), "T02": (t02, 2), "T03": (t03, 0), "T04": (t04, 2), "T05": (t05, 0), "T06": (t06, 2),
    "T07": (t07, 2), "T08": (t08, 0), "T09": (t09, 6), "T10": (t10, 3), "T11": (t11, 2), "T12": (t12, 7),
}


def render_frame(clip_id, index, size=(W, H), ss=2):
    draw, shake = SCENES[clip_id]
    w, h = size
    img = Image.new("RGB", (w * ss, h * ss))
    t = index / FPS
    draw(Canvas(img, w * ss / W), t)
    if ss > 1:
        img = img.reduce(ss)
    if shake:
        m = shake * w / W
        dx = m + m * (.7 * wave(t, 1.9) + .3 * wave(t, 4.3, .2))
        dy = m + m * (.7 * wave(t, 2.7, .4) + .3 * wave(t, 5.1))
        sx, sy = (w - 2 * m) / w, (h - 2 * m) / h
        img = img.transform((w, h), Image.AFFINE, (sx, 0, dx, 0, sy, dy), Image.BILINEAR)
    return img
