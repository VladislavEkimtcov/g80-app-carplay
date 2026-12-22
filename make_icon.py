#!/usr/bin/env python3
"""CarPlay launcher icon: a phone with a play mark beside a dashboard arc, white line art on a transparent
140x140 PNG (the Apps tile style of spec 50 section 2; not Apple's logo).

    python3 make_icon.py <out.png>
    python3 make_icon.py tile <dir>     the three states of the Home > Media tile (cp_tile.py): grey, blue when
                                        pressed, larger with a glow when focused, in the sizes the menu expects

Drawn with Pillow at 4x and downsampled (anti-aliasing). Deterministic output.
"""
import sys

from PIL import Image, ImageDraw, ImageFilter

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


def tile(size, body, glow=None):
    s = size * SS
    k = s / 109.0
    im = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    card = Image.new('L', (s, s), 0)
    ImageDraw.Draw(card).rounded_rectangle([17 * k, 17 * k, 92 * k, 92 * k], radius=17 * k, fill=255)
    if glow:
        im.paste(Image.new('RGBA', (s, s), glow + (255,)), (0, 0), card.filter(ImageFilter.GaussianBlur(7 * k)))
    grad = Image.new('RGBA', (s, s))
    g = ImageDraw.Draw(grad)
    for y in range(s):
        g.line([(0, y), (s, y)], fill=tuple([int(a + (b - a) * y / float(s)) for a, b in zip(*body)]) + (255,))
    im.paste(grad, (0, 0), card)
    d = ImageDraw.Draw(im)
    w = int(4 * k)
    d.arc([25 * k, 29 * k, 84 * k, 88 * k], 200, 340, fill=WHITE, width=w)
    d.rounded_rectangle([42 * k, 42 * k, 67 * k, 83 * k], radius=5 * k, outline=WHITE, width=w)
    d.polygon([(50 * k, 54 * k), (50 * k, 71 * k), (61 * k, 62.5 * k)], fill=WHITE)
    return im.resize((size, size), Image.LANCZOS)


def tiles(folder):
    grey, blue = ((190, 190, 195), (95, 95, 100)), ((70, 140, 245), (15, 60, 170))
    for state, im in (('n', tile(109, grey)), ('p', tile(109, blue)), ('f', tile(158, blue, (40, 130, 255)))):
        im.save('%s/icon_2dep_juke_audio_%s.png' % (folder, state), optimize=False)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'tile':
        tiles(sys.argv[2])
        sys.exit(0)
    if len(sys.argv) != 2:
        sys.stderr.write(__doc__)
        sys.exit(2)
    main(sys.argv[1])
