"""Captioned covers for the authored Showdowns and Mini Seasons.

The stock SHOWDOWN_STARTER cover carries its caption in the picture: "Face Off Against Final Boss
Verlander", white italic text on a dark band along the bottom. The select screen draws no text on a
tile, so an authored Showdown on a plain stock background shows no caption. This module paints the
title and boss bands on a stock Showdown background from the game folder and returns a WebP of the
Starter's size and format (512 x 512 RGB).

Nothing here is stored in the repository: the server builds the pictures in memory at start and
publishes them through the downloaded-texture route of mlb_login.post_update. To look at them,
run this file with the game folder and an output folder:

    python showdown_covers.py <CUSA43942 folder> <output folder>

The output folder should be one that git ignores, such as server/generated.
"""
import io
from pathlib import Path

SIZE = 512
# Measured on SHOWDOWN_STARTER: the band covers rows 456-511, the text sits at rows 470-495
# and spans x 35-478.
BAND_TOP = 456
BAND_FILL = (24, 22, 34, 168)
TEXT_FILL = (226, 226, 226, 255)
TEXT_SIZE = 25
TEXT_MARGIN = 24
SHEAR = 0.2  # Applied only when no italic face is installed.
ITALIC_FACES = ('segoeuii.ttf', 'calibrii.ttf', 'ariali.ttf', 'DejaVuSans-Oblique.ttf',
                'LiberationSans-Italic.ttf')
BOLD_ITALIC_FACES = ('seguisbi.ttf', 'arialbi.ttf', 'DejaVuSans-BoldOblique.ttf', 'LiberationSans-BoldItalic.ttf')
UPRIGHT_FACES = ('segoeui.ttf', 'arial.ttf', 'DejaVuSans.ttf', 'LiberationSans-Regular.ttf')


def caption(boss):
    return f'Face Off Against Final Boss {boss}'


def boss_name(definition):
    """The boss as the final node names it: 'Doval Final' -> 'Doval'."""
    final = next((node for node in reversed(definition.get('moments', ())) if node.get('kind') == 4), None)
    name = (final or {}).get('name', '')
    return name[:-len(' Final')].strip() if name.endswith(' Final') else ''


def _font(faces, size):
    from PIL import ImageFont
    for face in faces:
        try:
            return ImageFont.truetype(face, size)
        except OSError:
            continue
    return None


def _fitted(draw, text, faces, width, max_size=TEXT_SIZE):
    for size in range(max_size, 13, -1):
        font = _font(faces, size)
        if font is None:
            return None
        left, _, right, _ = draw.textbbox((0, 0), text, font=font)
        if right - left <= width:
            return font
    return font


def _square(picture):
    """The centre square of a 2:1 Showdown background, between the brush banner and the grey bottom edge."""
    from PIL import Image
    width, height = picture.size
    side = min(width, round(height * 0.84))
    top = max(0, round(height * 0.08))
    left = (width - side) // 2
    return picture.crop((left, top, left + side, top + side)).resize((SIZE, SIZE), Image.Resampling.LANCZOS)


def _text_layer(text, *, heading=False):
    """White caption on a transparent layer, italic from the face or by shearing an upright face."""
    from PIL import Image, ImageDraw, ImageFont
    layer = Image.new('RGBA', (SIZE, SIZE - BAND_TOP), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    width = SIZE - 2 * TEXT_MARGIN
    faces = BOLD_ITALIC_FACES + ITALIC_FACES if heading else ITALIC_FACES
    font = _fitted(draw, text, faces, width, 38 if heading else TEXT_SIZE)
    sheared = font is None
    if sheared:
        font = _fitted(draw, text, UPRIGHT_FACES, width - 12) or ImageFont.load_default(TEXT_SIZE - 3)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    x = (SIZE - (right - left)) // 2 - left
    y = (layer.height - (bottom - top)) // 2 - top
    draw.text((x, y), text, font=font, fill=TEXT_FILL)
    if sheared:
        # x' = x + SHEAR * (y - h): lean the glyph tops to the right around the baseline.
        layer = layer.transform(layer.size, Image.Transform.AFFINE,
                                (1, SHEAR, -SHEAR * layer.height / 2, 0, 1, 0), Image.Resampling.BICUBIC)
    return layer


def render(source, boss, title=''):
    """WebP bytes of the captioned cover, or None when Pillow or the source picture is unusable."""
    try:
        from PIL import Image
        with Image.open(source) as picture:
            square = _square(picture.convert('RGB')).convert('RGBA')
        if title:
            # r_HomeMain shows only the cover. Match the Starter heading and keep the boss footer.
            heading = title.removesuffix(' Showdown').upper()
            shade = Image.new('RGBA', (SIZE, 128))
            for y in range(shade.height):
                shade.paste((8, 8, 24, 205 * (128 - y) // 128), (0, y, SIZE, y + 1))
            square.alpha_composite(shade)
            square.alpha_composite(_text_layer(heading, heading=True), (0, 20))
        band = Image.new('RGBA', (SIZE, SIZE - BAND_TOP), BAND_FILL)
        square.alpha_composite(band, (0, BAND_TOP))
        square.alpha_composite(_text_layer(caption(boss)), (0, BAND_TOP))
        out = io.BytesIO()
        square.convert('RGB').save(out, 'WEBP', quality=88, method=4)
        return out.getvalue()
    except Exception:
        return None


def render_mini(source, title, accent):
    """Wide Mini Seasons cover. The game places its own title and rules over the top and bottom."""
    try:
        from PIL import Image, ImageDraw, ImageOps
        with Image.open(source) as picture:
            base = picture.convert('L').resize((1024, 512), Image.Resampling.LANCZOS)
        cover = ImageOps.colorize(base, '#090c1b', accent, whitepoint=255).convert('RGBA')
        stripe = Image.new('RGBA', (1056, 512))  # Bleed past both sides when tilted.
        draw = ImageDraw.Draw(stripe)
        text = title.upper()
        for size in range(86, 29, -2):
            font = _font(BOLD_ITALIC_FACES + ITALIC_FACES + UPRIGHT_FACES, size)
            if not font:
                return None
            left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
            if right - left <= 850:
                break
        else:
            return None
        draw.rectangle((0, 187, stripe.width, 319), fill=(8, 11, 25, 229))
        draw.rectangle((0, 319, stripe.width, 325), fill=accent)
        draw.rectangle((0, 184, stripe.width, 187), fill=accent)
        x, y = (stripe.width - right - left) // 2, (506 - top - bottom) // 2
        draw.text((x + 3, y + 4), text, font=font, fill=accent)
        draw.text((x, y), text, font=font, fill='white')
        cover.alpha_composite(stripe.rotate(4, resample=Image.Resampling.BICUBIC), (-16, 0))
        out = io.BytesIO()
        cover.convert('RGB').save(out, 'WEBP', quality=88, method=4)
        return out.getvalue()
    except Exception:
        return None


# The part of the picture that the Challenge of the Week's box shows, measured in the game (12-27): the box cuts
# it out of a 2:1 picture and enlarges it. Left, top, right, bottom in a picture of 2048 x 1024.
MATCHUP_BOX = (372, 325, 1673, 892)


def render_matchup(source, pitcher, batter, bonuses):
    """The Challenge of the Week's box: both last names and the bonus tasks [(name, points)] on the disc's own
    picture of a pitcher (left) and a batter (right)."""
    try:
        from PIL import Image, ImageDraw
        left, top, right, bottom = MATCHUP_BOX
        width, height, bleed = right - left, bottom - top, 24       # a little more on each side than is shown
        with Image.open(source) as picture:
            art = picture.convert('RGB')
        shown = round(art.width * height / width)
        box = art.crop((0, 20, art.width, 20 + shown)).resize((width + 2 * bleed, height + 2 * bleed), Image.Resampling.LANCZOS).convert('RGBA')
        layer = Image.new('RGBA', box.size)
        draw = ImageDraw.Draw(layer)
        dark = bleed + round(height * .53)
        for y in range(dark, layer.height):
            draw.line((0, y, layer.width, y), fill=(8, 11, 25, min(225, (y - dark) * 2)))
        faces, plain = BOLD_ITALIC_FACES + ITALIC_FACES + UPRIGHT_FACES, UPRIGHT_FACES + ITALIC_FACES

        def write(x, y, text, faces, size, room, anchor, fill='white'):
            font = _fitted(draw, text, faces, room, size)
            if font is None:
                raise OSError('no font')
            x, y = bleed + round(x), bleed + round(y * height)
            draw.text((x + 2, y + 3), text, font=font, anchor=anchor, fill=(0, 0, 0, 200))
            draw.text((x, y), text, font=font, anchor=anchor, fill=fill)
        write(44, .68, pitcher, faces, 68, 520, 'ls')
        write(width - 44, .68, batter, faces, 68, 520, 'rs')
        write(width / 2, .68, 'VS', faces, 52, 110, 'ms', (255, 200, 40))
        for index, (name, points) in enumerate(bonuses):
            x, room = width * (index + .5) / len(bonuses), width // len(bonuses) - 20
            write(x, .82, name, faces, 33, room, 'ms')
            write(x, .9, f'{points} points', plain, 28, room, 'ms', (255, 214, 90))
        box.alpha_composite(layer)
        whole = Image.new('RGB', (2048, 1024), (8, 11, 25))
        whole.paste(box.convert('RGB'), (left - bleed, top - bleed))
        out = io.BytesIO()
        whole.save(out, 'WEBP', quality=90, method=4)
        return out.getvalue()
    except Exception:
        return None


def texture_name(raid_id):
    return f'SHOWDOWN_CAPTION_{raid_id}'


def main(argv):
    import json
    if len(argv) != 3:
        raise SystemExit(__doc__)
    base, out = Path(argv[1]), Path(argv[2])
    out.mkdir(parents=True, exist_ok=True)
    content = Path(__file__).parent / 'content' / 'CUSA43942'
    latest = max((p for p in content.iterdir() if p.name[1:].isdigit()), key=lambda p: int(p.name[1:]))
    for row in json.loads((latest / 'showdowns.json').read_text(encoding='utf-8')):
        boss = boss_name(row)
        data = render(base / 'CROSS' / 'LIVE' / (row['cover'] + '.WEBP'), boss, row['name']) if boss else None
        print(row['id'], boss or '(no boss)', 'written' if data else 'skipped')
        if data:
            (out / (texture_name(row['id']) + '.webp')).write_bytes(data)


if __name__ == '__main__':
    import sys
    main(sys.argv)
