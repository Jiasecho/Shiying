"""Rebuild Shiying's original 'frame collected in a tray' application mark.

The editable SVG and Pillow exports share the same 1024-unit geometry.  No
network access, fonts, private settings, or external design assets are used.
"""
from __future__ import annotations

from pathlib import Path
import random

from PIL import Image, ImageDraw, ImageFilter


ROOT = Path(__file__).resolve().parents[1]
ART = ROOT / "art"
SIZE = 1024
SCALE = 2
WHITE = "#F7FAFC"
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)

SVG = '''<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 1024 1024" role="img" aria-labelledby="title desc">
  <title id="title">拾影 — 影框收纳</title>
  <desc id="desc">A mist-white video frame above a simple collecting tray, on a matte Morandi-blue rounded square.</desc>
  <defs>
    <linearGradient id="blue" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#8EA4B8"/>
      <stop offset="0.52" stop-color="#728DA5"/>
      <stop offset="1" stop-color="#5B7790"/>
    </linearGradient>
    <radialGradient id="haze" cx="0.36" cy="0.05" r="0.9">
      <stop offset="0" stop-color="#FFFFFF" stop-opacity="0.12"/>
      <stop offset="1" stop-color="#FFFFFF" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect x="48" y="48" width="928" height="928" rx="208" fill="url(#blue)"/>
  <rect x="48" y="48" width="928" height="928" rx="208" fill="url(#haze)"/>
  <rect x="49" y="49" width="926" height="926" rx="207" fill="none" stroke="#FFFFFF" stroke-opacity="0.20" stroke-width="2"/>
  <g fill="none" stroke="#F7FAFC" stroke-width="52" stroke-linejoin="round">
    <rect x="254" y="234" width="516" height="342" rx="70"/>
  </g>
  <path d="M468 328 L468 484 L598 406 Z" fill="#F7FAFC"/>
  <path d="M224 657 V706 Q224 768 286 768 H738 Q800 768 800 706 V657" fill="none" stroke="#F7FAFC" stroke-width="58" stroke-linejoin="round" stroke-linecap="round"/>
</svg>
'''


def point(x, y):
    return round(x * SCALE), round(y * SCALE)


def box(x0, y0, x1, y1):
    return (*point(x0, y0), *point(x1, y1))


def quadratic(start, control, end, steps=24):
    return [tuple((1-t)**2 * start[j] + 2*(1-t)*t*control[j] + t*t*end[j]
                  for j in range(2)) for t in (i/steps for i in range(1, steps+1))]


def make_icon():
    size = SIZE * SCALE
    mask = Image.new("L", (size, size))
    ImageDraw.Draw(mask).rounded_rectangle(box(48, 48, 976, 976), radius=208*SCALE, fill=255)

    blue = Image.new("RGB", (size, size))
    draw = ImageDraw.Draw(blue)
    stops = ((142, 164, 184), (114, 141, 165), (91, 119, 144))
    for y in range(size):
        proportion = y / (size-1)
        if proportion <= 0.52:
            start, end, amount = stops[0], stops[1], proportion/0.52
        else:
            start, end, amount = stops[1], stops[2], (proportion-0.52)/0.48
        color = tuple(round(a+(b-a)*amount) for a, b in zip(start, end))
        draw.line((0, y, size, y), fill=color)

    # A broad top haze and very fine grain give the backing a matte finish.
    glow = Image.new("L", (size, size))
    ImageDraw.Draw(glow).ellipse(box(-80, -230, 900, 570), fill=22)
    glow = glow.filter(ImageFilter.GaussianBlur(125*SCALE))
    blue = Image.composite(Image.new("RGB", blue.size, "white"), blue, glow)
    rng = random.Random(20261202)
    grain = Image.frombytes("L", (SIZE, SIZE), bytes(rng.randrange(124, 132) for _ in range(SIZE*SIZE)))
    grain = grain.resize(blue.size, Image.Resampling.BICUBIC).convert("RGB")
    blue = Image.blend(blue, grain, 0.025)
    image = blue.convert("RGBA")
    image.putalpha(mask)

    edge = Image.new("RGBA", image.size)
    ImageDraw.Draw(edge).rounded_rectangle(box(49, 49, 975, 975), radius=207*SCALE,
                                           outline=(255, 255, 255, 48), width=2*SCALE)
    image.alpha_composite(edge)

    glyph = Image.new("RGBA", image.size)
    draw = ImageDraw.Draw(glyph)
    # SVG strokes are centered. Pillow strokes are inset, hence the half-width
    # expansion here to keep both native representations visually identical.
    draw.rounded_rectangle(box(228, 208, 796, 602), radius=96*SCALE,
                           outline=WHITE, width=52*SCALE)
    draw.polygon([point(468, 328), point(468, 484), point(598, 406)], fill=WHITE)
    tray = [(224, 657), (224, 706)]
    tray += quadratic((224, 706), (224, 768), (286, 768))
    tray.append((738, 768))
    tray += quadratic((738, 768), (800, 768), (800, 706))
    tray.append((800, 657))
    draw.line([point(x, y) for x, y in tray], fill=WHITE, width=58*SCALE, joint="curve")
    for x in (224, 800):
        draw.ellipse(box(x-29, 657-29, x+29, 657+29), fill=WHITE)
    image.alpha_composite(glyph)
    return image.resize((SIZE, SIZE), Image.Resampling.LANCZOS)


def make_preview(icon):
    canvas = Image.new("RGB", (1060, 700), "#F5F7FA")
    canvas.paste(icon.resize((440, 440), Image.Resampling.LANCZOS), (35, 80),
                 icon.resize((440, 440), Image.Resampling.LANCZOS))
    draw = ImageDraw.Draw(canvas)
    draw.text((60, 550), "SHIYING / FRAME + COLLECT", fill="#5D748A", font_size=22)
    for row, side in enumerate((16, 24, 32, 48, 64, 128)):
        y = 28 + row*99
        row_height = 152 if side == 128 else 87
        draw.rounded_rectangle((530, y, 1018, y+row_height), radius=13, fill="#FFFFFF")
        draw.text((550, y+(row_height-20)//2), f"{side} px", fill="#5D748A", font_size=18)
        for x, background in ((678, "#F5F7FA"), (857, "#26394B")):
            draw.rounded_rectangle((x, y+8, x+142, y+row_height-8), radius=10, fill=background)
            visible = side
            miniature = icon.resize((side, side), Image.Resampling.LANCZOS)
            canvas.paste(miniature, (x+(142-visible)//2, y+(row_height-visible)//2), miniature)
    return canvas


def main():
    ART.mkdir(exist_ok=True)
    icon = make_icon()
    (ART / "shiying.svg").write_text(SVG, encoding="utf-8")
    icon.save(ART / "shiying.png")
    icon.resize((128, 128), Image.Resampling.LANCZOS).save(ART / "brand.png")
    icon.save(ART / "shiying.ico", format="ICO", sizes=[(side, side) for side in ICO_SIZES])
    make_preview(icon).save(ART / "brand-preview.png")
    print("Brand assets generated: SVG, 1024 PNG, sidebar PNG, seven-size ICO, preview.")


if __name__ == "__main__":
    main()
