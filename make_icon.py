#!/usr/bin/env python3
"""CarPlay launcher icon: a phone with a play mark beside a dashboard arc, white line art on a transparent
140x140 PNG (the Apps tile style of spec 50 section 2; not Apple's logo).

    python3 make_icon.py <out.png>
    python3 make_icon.py tile <dir>     the three states of the Home > Media tile (cp_tile.py): silver; blue when
                                        pressed; larger, blue, with a glow when focused. A solid block in the
                                        style of the car's own objects there (owner, 2026-12-23)

Drawn with Pillow at 4x and downsampled (anti-aliasing). Deterministic output.
"""
import math
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter

SIZE = 140
SS = 4
S = SIZE * SS
LINE = 5 * SS
WHITE = (255, 255, 255, 255)


def main(out):
    im = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    # dashboard arc (the car)
    d.arc([10 * SS, 20 * SS, 130 * SS, 140 * SS], 200, 340, fill=WHITE, width=LINE)
    # phone body
    d.rounded_rectangle([48 * SS, 46 * SS, 92 * SS, 124 * SS], radius=8 * SS, outline=WHITE, width=LINE)
    d.line([64 * SS, 54 * SS, 76 * SS, 54 * SS], fill=WHITE, width=3 * SS)
    # play mark on the screen
    d.polygon([(62 * SS, 72 * SS), (62 * SS, 100 * SS), (82 * SS, 86 * SS)], fill=WHITE)
    im.resize((SIZE, SIZE), Image.LANCZOS).save(out, optimize=False)


def _persp(src, quad, size):
    """The square picture src laid onto the four corners quad (top left, top right, bottom right, bottom left)."""
    n = src.size[0]
    rows, rhs = [], []
    for (x, y), (u, v) in zip(quad, ((0, 0), (n, 0), (n, n), (0, n))):
        rows += [[x, y, 1, 0, 0, 0, -u * x, -u * y], [0, 0, 0, x, y, 1, -v * x, -v * y]]
        rhs += [u, v]
    m = [r + [b] for r, b in zip(rows, rhs)]
    for i in range(8):                                    # Gauss-Jordan, 8 unknowns
        p = max(range(i, 8), key=lambda r: abs(m[r][i]))
        m[i], m[p] = m[p], m[i]
        m[i] = [v / m[i][i] for v in m[i]]
        for r in range(8):
            if r != i:
                m[r] = [a - m[r][i] * b for a, b in zip(m[r], m[i])]
    return src.transform((size, size), Image.PERSPECTIVE, [r[8] for r in m], Image.BICUBIC)


def _ramp(size, stops):
    """A vertical gradient: stops = ((0..1, grey or colour), ...)."""
    im = Image.new('RGB', (1, size))
    for y in range(size):
        t = y / float(size - 1)
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t <= t1:
                break
        k = min(1.0, max(0.0, (t - t0) / float(t1 - t0)))
        im.putpixel((0, y), tuple([int(round(a + (b - a) * k)) for a, b in zip(c0, c1)]))
    return im.resize((size, size))


# The front is a plate a little wider than high, turned away on its left: TURN = its height / its width, flat. Everything
# on it (corners, rim, ring, play mark) is drawn flat with true circles and then made narrower with it. As a square it was
# hardly narrower than high in the picture, so the marks seemed to face the viewer; the car's own disc is about 0.8.
TURN = 0.86
LEAN = 0.08                      # how much shorter the far edge is, above (below: 0.75 of it); the car's radios: 0.86 in all
# The play mark, flat, in parts of the front's height: left edge, half height, corner radius. Three equal sides: a longer
# one, made narrower by the turn, is again the mark everyone knows from the front.
PLAY_X, PLAY_H, PLAY_R = 0.408, 0.162, 0.030
PLAY_LONG = PLAY_H * math.sqrt(3)
MARK_X = 0.485                   # the ring's middle


def _symbol(n, grow=0.0):
    """The mark on the front: a ring, open to the right, and a play mark that points out of the opening."""
    im = Image.new('L', (n, n), 0)
    d = ImageDraw.Draw(im)
    c, r, w = MARK_X * n, (0.315 + grow) * n, (0.082 + 2 * grow) * n
    a = 36                                               # degrees the ring is open above and below the middle
    d.arc([c - r, 0.5 * n - r, c + r, 0.5 * n + r], a, 360 - a, fill=255, width=int(w))
    for s in (-1, 1):                                    # round ends
        x, y = c + (r - w / 2) * math.cos(math.radians(a)), 0.5 * n + s * (r - w / 2) * math.sin(math.radians(a))
        d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=255)
    q = PLAY_R * n                                       # the play mark's round corners
    x0, x1, h = PLAY_X * n, (PLAY_X + PLAY_LONG) * n, PLAY_H * n
    pts = [(x0, 0.5 * n - h), (x1, 0.5 * n), (x0, 0.5 * n + h)]
    q += grow * n
    d.polygon(pts, fill=255)
    d.line(pts + pts[:2], fill=255, width=int(2 * q), joint='curve')
    for x, y in pts:
        d.ellipse([x - q, y - q, x + q, y + q], fill=255)
    # narrower about the ring's middle, as the plate is
    return im.transform((n, n), Image.AFFINE, (1 / TURN, 0, c - c / TURN, 0, 1, 0), Image.BICUBIC)


SILVER = {'face': ((0, (252, 252, 252)), (.45, (205, 205, 206)), (.72, (150, 150, 152)), (1, (188, 188, 190))),
          'wall': ((0, (168, 168, 170)), (.25, (120, 120, 123)), (1, (62, 62, 65))),
          'mark': ((0, (34, 34, 36)), (1, (74, 74, 77))), 'under': (255, 255, 255), 'rim': (255, 255, 255)}
BLUE = {'face': ((0, (96, 178, 246)), (.4, (30, 108, 212)), (.75, (22, 52, 160)), (1, (40, 34, 150))),
        'wall': ((0, (40, 108, 200)), (.3, (14, 56, 140)), (1, (10, 18, 78))),
        'mark': ((0, (255, 255, 255)), (1, (214, 224, 238))), 'under': (6, 20, 80), 'rim': (190, 226, 255)}
GLOW = (64, 160, 240)


def tile(size, box, look, glow=0.0):
    """One state of the tile: a thick block, turned to the left and seen a little from above, as the car's own
    objects in this menu are: front face with a lit rim and a slanting reflex, wall on the right, reflection on the
    floor. box = the front's (left, top, right, bottom) in the finished picture; glow = its width there, 0 = none."""
    ss = 6
    s, n = size * ss, 720
    x0, y0, x1, y1 = [v * ss for v in box]
    lean = LEAN * (y1 - y0)                               # the far (left) edge is that much shorter, above and below
    quad = ((x0, y0 + lean), (x1, y0), (x1, y1), (x0, y1 - 0.75 * lean))
    clear = Image.new('L', (n, n), 0)

    def block(inset):
        wide = int(round(n / TURN))
        m = Image.new('L', (wide, n), 0)
        ImageDraw.Draw(m).rounded_rectangle([inset, inset, wide - 1 - inset, n - 1 - inset], radius=0.2 * n - inset, fill=255)
        return m.resize((n, n), Image.BICUBIC)
    # the front, flat
    face = _ramp(n, look['face'])
    rim = ImageChops.subtract(block(0), block(13))
    face.paste(look['rim'], (0, 0), rim.filter(ImageFilter.GaussianBlur(3)).point(lambda v: int(v * 0.8)))
    mark, big = _symbol(n), _symbol(n, 0.006)
    face.paste(look['under'], (0, 9), big.point(lambda v: int(v * 0.75)))      # the mark's lower lip / its shadow
    face.paste(_ramp(n, look['mark']), (0, 0), mark)
    shine = clear.copy()                                                       # the slanting reflex of the car's icons
    ImageDraw.Draw(shine).polygon([(0.62 * n, 0), (n, 0), (n, 0.80 * n), (0.24 * n, 0.80 * n)], fill=255)
    fall = Image.new('L', (1, n))
    for y in range(n):
        fall.putpixel((0, y), int(74 * max(0.0, 1 - y / (0.80 * n))))
    face.paste((255, 255, 255), (0, 0), ImageChops.multiply(ImageChops.multiply(shine, fall.resize((n, n))), block(13)))
    flat = face.convert('RGBA')
    flat.putalpha(block(0))
    front = _persp(flat, quad, s)
    shape = _persp(block(0), quad, s)
    # the wall: the same outline, pushed back to the right and a little up
    depth, up = 0.135 * (x1 - x0), 0.030 * (x1 - x0)
    wall = Image.new('L', (s, s), 0)
    steps = int(depth)
    for i in range(steps, 0, -1):
        wall = ImageChops.lighter(wall, ImageChops.offset(shape, int(round(depth * i / steps)), -int(round(up * i / steps))))
    solid = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    paint = _ramp(int(y1 - y0 + up) + 2, look['wall']).resize((s, int(y1 - y0 + up) + 2))
    full = Image.new('RGB', (s, s), look['wall'][-1][1])
    full.paste(paint, (0, int(y0 - up)))
    solid.paste(full, (0, 0), wall)
    edge = ImageChops.subtract(ImageChops.offset(shape, int(0.10 * depth) + 2, 0), shape)
    solid.paste((255, 255, 255), (0, 0), ImageChops.multiply(edge, wall).point(lambda v: int(v * 0.22)))
    solid.alpha_composite(front)
    whole = ImageChops.lighter(wall, shape)
    # below it: glow or a soft shadow, then the reflection, then the block
    im = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    if glow:
        g = whole.filter(ImageFilter.MaxFilter(2 * int(glow * ss * 0.10) + 1)) if glow else whole
        halo = g.filter(ImageFilter.GaussianBlur(glow * ss * 0.42)).point(lambda v: min(255, int(v * 1.7)))
        im.paste(GLOW + (255,), (0, 0), halo)
        im.putalpha(halo.point(lambda v: int(v * 0.86)))
    floor = int(y1) - ss // 2
    high = int(0.17 * (y1 - y0))
    mirror = solid.transpose(Image.FLIP_TOP_BOTTOM)
    mirror = ImageChops.offset(mirror, 0, 2 * floor - s)
    fade = Image.new('L', (1, s), 0)
    for y in range(floor, min(s, floor + high)):
        fade.putpixel((0, y), int(118 * (1 - (y - floor) / float(high)) ** 1.5))
    mirror.putalpha(ImageChops.multiply(mirror.split()[3], fade.resize((s, s))))
    im.alpha_composite(mirror)
    im.alpha_composite(solid)
    return im.resize((size, size), Image.LANCZOS)


def tiles(folder):
    for state, im in (('n', tile(109, (21, 20, 82, 89), SILVER)), ('p', tile(109, (21, 20, 82, 89), BLUE)),
                      ('f', tile(158, (32, 31, 116, 126), BLUE, 22.0))):
        im.save('%s/icon_2dep_juke_audio_%s.png' % (folder, state), optimize=False)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'tile':
        tiles(sys.argv[2])
        sys.exit(0)
    if len(sys.argv) != 2:
        sys.stderr.write(__doc__)
        sys.exit(2)
    main(sys.argv[1])
