#!/usr/bin/env python3
"""CarPlay launcher icon: a phone with a play mark beside a dashboard arc, white line art on a transparent
140x140 PNG (the Apps tile style of spec 50 section 2; not Apple's logo).

    python3 apps/carplay/make_icon.py <out.png>

Drawn with Pillow at 4x and downsampled (anti-aliasing). Deterministic output.
"""
import sys

from PIL import Image, ImageDraw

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


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.stderr.write(__doc__)
        sys.exit(2)
    main(sys.argv[1])
