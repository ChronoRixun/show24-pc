"""Captioned covers for the authored Showdowns.

The stock SHOWDOWN_STARTER cover carries its caption in the picture: "Face Off Against Final Boss
Verlander", white italic text on a dark band along the bottom. The select screen draws no text on a
tile, so an authored Showdown on a plain stock background shows no caption. This module paints the
same kind of band on a stock Showdown background from the game folder and returns a WebP of the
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


def _fitted(draw, text, faces, width):
    for size in range(TEXT_SIZE, 13, -1):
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


def _text_layer(text):
    """White caption on a transparent layer, italic from the face or by shearing an upright face."""
    from PIL import Image, ImageDraw, ImageFont
    layer = Image.new('RGBA', (SIZE, SIZE - BAND_TOP), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    width = SIZE - 2 * TEXT_MARGIN
    font = _fitted(draw, text, ITALIC_FACES, width)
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


def render(source, boss):
    """WebP bytes of the captioned cover, or None when Pillow or the source picture is unusable."""
    try:
        from PIL import Image
        with Image.open(source) as picture:
            square = _square(picture.convert('RGB')).convert('RGBA')
        band = Image.new('RGBA', (SIZE, SIZE - BAND_TOP), BAND_FILL)
        square.alpha_composite(band, (0, BAND_TOP))
        square.alpha_composite(_text_layer(caption(boss)), (0, BAND_TOP))
        out = io.BytesIO()
        square.convert('RGB').save(out, 'WEBP', quality=88, method=4)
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
        data = render(base / 'CROSS' / 'LIVE' / (row['cover'] + '.WEBP'), boss) if boss else None
        print(row['id'], boss or '(no boss)', 'written' if data else 'skipped')
        if data:
            (out / (texture_name(row['id']) + '.webp')).write_bytes(data)


if __name__ == '__main__':
    import sys
    main(sys.argv)
