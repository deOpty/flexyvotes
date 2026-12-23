"""Small Pillow helpers shared by the ticket PNGs and the contestant flyers.

Fonts: DejaVu (installed in the Docker image) when available, otherwise
Pillow's bundled scalable font, with a stroke standing in for bold.
"""
import io
import logging
from functools import lru_cache
from pathlib import Path

import qrcode
from PIL import Image, ImageDraw, ImageFont, ImageOps

logger = logging.getLogger(__name__)

FONT_FILES = {
    True: ('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
           '/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf',
           '/System/Library/Fonts/Supplemental/Arial Bold.ttf',
           '/Library/Fonts/Arial Bold.ttf'),
    False: ('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
            '/usr/share/fonts/dejavu/DejaVuSans.ttf',
            '/System/Library/Fonts/Supplemental/Arial.ttf',
            '/Library/Fonts/Arial.ttf'),
}

# Refuse absurdly large uploads before decoding them (decompression bombs).
MAX_SOURCE_PIXELS = 40_000_000


@lru_cache(maxsize=1)
def _font_paths():
    return {bold: next((p for p in paths if Path(p).is_file()), None) for bold, paths in FONT_FILES.items()}


@lru_cache(maxsize=256)
def font(size, bold=False):
    """(font, fake_bold). fake_bold means: draw with a stroke to look bold."""
    path = _font_paths()[bold]
    if path:
        try:
            return ImageFont.truetype(path, size), False
        except OSError:
            pass
    return ImageFont.load_default(size=size), bold


def hex_rgb(value, default=(128, 0, 32)):
    value = (value or '').strip().lstrip('#')
    if len(value) == 6:
        try:
            return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            pass
    return default


def shade(rgb, factor):
    """factor < 1 darkens, > 1 lightens (towards white)."""
    if factor <= 1:
        return tuple(max(0, int(c * factor)) for c in rgb)
    return tuple(min(255, int(c + (255 - c) * (factor - 1))) for c in rgb)


def readable_on(rgb):
    """Black or white text, whichever reads better on ``rgb``."""
    r, g, b = (c / 255 for c in rgb)
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return (20, 20, 28) if luminance > 0.55 else (255, 255, 255)


def text_width(draw, text, size, bold=False):
    fnt, fake = font(size, bold)
    box = draw.textbbox((0, 0), text, font=fnt, stroke_width=1 if fake else 0)
    return box[2] - box[0]


def fit_size(draw, text, max_width, start, minimum=14, bold=False):
    size = start
    while size > minimum and text_width(draw, text, size, bold) > max_width:
        size -= 2
    return size


def wrap(draw, text, max_width, size, bold=False, max_lines=3):
    words, lines, line = (text or '').split(), [], ''
    for word in words:
        trial = f'{line} {word}'.strip()
        if text_width(draw, trial, size, bold) <= max_width or not line:
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and text_width(draw, last + '…', size, bold) > max_width:
            last = last[:-1]
        lines[-1] = last.rstrip() + '…'
    return lines


def draw_text(draw, xy, text, size, fill, bold=False, anchor='la'):
    fnt, fake = font(size, bold)
    draw.text(xy, text, font=fnt, fill=fill, anchor=anchor,
              stroke_width=max(1, size // 28) if fake else 0, stroke_fill=fill if fake else None)


def draw_lines(draw, x, y, lines, size, fill, bold=False, anchor='ma', spacing=1.18):
    for line in lines:
        draw_text(draw, (x, y), line, size, fill, bold, anchor)
        y += int(size * spacing)
    return y


def open_upload(field_file, mode='RGBA'):
    """Open an uploaded image (Cloudinary or local); None when missing or unreadable."""
    if not field_file:
        return None
    try:
        field_file.open('rb')
        try:
            data = field_file.read()
        finally:
            field_file.close()
        image = Image.open(io.BytesIO(data))
        if image.width * image.height > MAX_SOURCE_PIXELS:
            return None
        image = ImageOps.exif_transpose(image)
        return image.convert(mode)
    except Exception as exc:  # noqa: BLE001 - a broken upload must not break the export
        logger.warning('Could not read image %s: %s', getattr(field_file, 'name', ''), exc.__class__.__name__)
        return None


def contain(image, width, height):
    image = image.copy()
    image.thumbnail((width, height), Image.LANCZOS)
    return image


def cover(image, width, height):
    return ImageOps.fit(image, (width, height), Image.LANCZOS, centering=(0.5, 0.4))


def circle(image, diameter):
    square = cover(image.convert('RGBA'), diameter, diameter)
    mask = Image.new('L', (diameter * 4, diameter * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, diameter * 4 - 1, diameter * 4 - 1), fill=255)
    square.putalpha(mask.resize((diameter, diameter), Image.LANCZOS))
    return square


def paste(canvas, image, xy):
    if image.mode == 'RGBA':
        canvas.paste(image, xy, image)
    else:
        canvas.paste(image, xy)


def qr(data, size, dark=(0, 0, 0), light=(255, 255, 255)):
    code = qrcode.QRCode(version=None, box_size=10, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    code.add_data(data)
    code.make(fit=True)
    image = code.make_image(fill_color=dark, back_color=light).convert('RGB')
    return image.resize((size, size), Image.NEAREST)


def gradient(width, height, top, bottom):
    base = Image.new('RGB', (width, height), top)
    overlay = Image.new('RGB', (width, height), bottom)
    mask = Image.linear_gradient('L').resize((width, height))
    return Image.composite(overlay, base, mask)


def png_bytes(image):
    buffer = io.BytesIO()
    image.convert('RGB').save(buffer, format='PNG')
    return buffer.getvalue()


def initials(name):
    parts = [p for p in (name or '').split() if p[:1].isalnum()]
    return ''.join(p[0] for p in parts[:2]).upper() or '?'
