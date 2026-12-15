"""Dependency-free slider CAPTCHA challenge generation and verification.

The background image contains a darkened jigsaw-shaped hole and the piece image
contains the matching pixels cut from that hole. The target x coordinate is only
stored in the cache, never returned to the client, so the client must actually
solve the visual alignment task. Challenges are single-use and expire quickly.
"""

import base64
import colorsys
import random
import secrets
import struct
import zlib

from django.conf import settings
from django.core.cache import cache

CACHE_PREFIX = 'login_captcha:'
IMAGE_WIDTH = 320
IMAGE_HEIGHT = 160
PIECE_SIZE = 56


def _png_chunk(tag, data):
    return (
        struct.pack('>I', len(data))
        + tag
        + data
        + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _encode_png(width, height, rows, color_type):
    raw = b''.join(b'\x00' + bytes(row) for row in rows)
    header = struct.pack('>IIBBBBB', width, height, 8, color_type, 0, 0, 0)
    return (
        b'\x89PNG\r\n\x1a\n'
        + _png_chunk(b'IHDR', header)
        + _png_chunk(b'IDAT', zlib.compress(raw, 6))
        + _png_chunk(b'IEND', b'')
    )


def _hsv_color(hue, saturation, value):
    red, green, blue = colorsys.hsv_to_rgb(hue % 1.0, saturation, value)
    return int(red * 255), int(green * 255), int(blue * 255)


def _blend(buf, width, height, x, y, color, alpha, channels=3):
    if not (0 <= x < width and 0 <= y < height):
        return
    index = (y * width + x) * channels
    inverse = 1.0 - alpha
    for offset in range(3):
        buf[index + offset] = int(buf[index + offset] * inverse + color[offset] * alpha)


def _draw_circle(buf, width, height, cx, cy, radius, color, alpha):
    x0 = max(0, cx - radius)
    x1 = min(width - 1, cx + radius)
    y0 = max(0, cy - radius)
    y1 = min(height - 1, cy + radius)
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            if (x - cx) ** 2 + (y - cy) ** 2 <= radius * radius:
                _blend(buf, width, height, x, y, color, alpha)


def _draw_rect(buf, width, height, x0, y0, x1, y1, color, alpha):
    for y in range(max(0, y0), min(height, y1)):
        for x in range(max(0, x0), min(width, x1)):
            _blend(buf, width, height, x, y, color, alpha)


def _draw_line(buf, width, height, x0, y0, x1, y1, color, alpha, thickness=2):
    dx = abs(x1 - x0)
    dy = -abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    error = dx + dy
    while True:
        for oy in range(-thickness // 2, thickness // 2 + 1):
            for ox in range(-thickness // 2, thickness // 2 + 1):
                _blend(buf, width, height, x0 + ox, y0 + oy, color, alpha)
        if x0 == x1 and y0 == y1:
            break
        doubled = 2 * error
        if doubled >= dy:
            error += dy
            x0 += sx
        if doubled <= dx:
            error += dx
            y0 += sy


def _background_canvas(rng):
    width, height = IMAGE_WIDTH, IMAGE_HEIGHT
    hue = rng.random()
    start = _hsv_color(hue, rng.uniform(0.45, 0.75), rng.uniform(0.55, 0.9))
    end = _hsv_color(hue + rng.uniform(0.12, 0.38), rng.uniform(0.45, 0.8), rng.uniform(0.25, 0.55))
    buf = bytearray(width * height * 3)
    denominator = width * 0.6 + height * 0.4
    step = 0.6 / denominator
    for y in range(height):
        row_t = (y * 0.4) / denominator
        for x in range(width):
            t = row_t + x * step
            index = (y * width + x) * 3
            noise = rng.randint(-16, 16)
            for channel in range(3):
                value = int(start[channel] * (1.0 - t) + end[channel] * t) + noise
                buf[index + channel] = 0 if value < 0 else 255 if value > 255 else value

    for _ in range(10):
        color = _hsv_color(rng.random(), rng.uniform(0.35, 0.85), rng.uniform(0.35, 0.95))
        _draw_circle(
            buf, width, height,
            rng.randrange(width), rng.randrange(height),
            rng.randint(12, 44), color, rng.uniform(0.18, 0.48),
        )
    for _ in range(6):
        color = _hsv_color(rng.random(), rng.uniform(0.25, 0.7), rng.uniform(0.3, 0.9))
        x0 = rng.randrange(-20, width - 20)
        y0 = rng.randrange(-20, height - 20)
        _draw_rect(
            buf, width, height,
            x0, y0, x0 + rng.randint(24, 90), y0 + rng.randint(18, 60),
            color, rng.uniform(0.15, 0.4),
        )
    for _ in range(5):
        color = (255, 255, 255) if rng.random() < 0.55 else (18, 22, 36)
        _draw_line(
            buf, width, height,
            rng.randrange(width), rng.randrange(height),
            rng.randrange(width), rng.randrange(height),
            color, rng.uniform(0.12, 0.3),
        )
    for _ in range(36):
        color = _hsv_color(rng.random(), 0.25, rng.uniform(0.25, 1.0))
        _draw_circle(
            buf, width, height,
            rng.randrange(width), rng.randrange(height),
            rng.randint(1, 4), color, rng.uniform(0.3, 0.75),
        )
    return buf


def _piece_mask(size):
    mask = bytearray(size * size)
    left, top, right, bottom, radius = 6, 8, 42, 48, 9
    for y in range(size):
        for x in range(size):
            inside = False
            if left <= x <= right and top <= y <= bottom:
                nearest_x = min(max(x, left + radius), right - radius)
                nearest_y = min(max(y, top + radius), bottom - radius)
                if (x - nearest_x) ** 2 + (y - nearest_y) ** 2 <= radius * radius:
                    inside = True
            if (x - 42) ** 2 + (y - 28) ** 2 <= 8 * 8:
                inside = True
            if inside:
                mask[y * size + x] = 1
    return mask


def _edge_mask(mask, size):
    edges = bytearray(size * size)
    for y in range(size):
        for x in range(size):
            index = y * size + x
            if not mask[index]:
                continue
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if nx < 0 or ny < 0 or nx >= size or ny >= size or not mask[ny * size + nx]:
                    edges[index] = 1
                    break
    return edges


def _build_images(rng):
    width, height = IMAGE_WIDTH, IMAGE_HEIGHT
    size = PIECE_SIZE
    canvas = _background_canvas(rng)
    mask = _piece_mask(size)
    edges = _edge_mask(mask, size)

    target_x = rng.randint(72, width - size - 4)
    target_y = rng.randint(14, height - size - 14)

    background = bytearray(canvas)
    piece = bytearray(size * size * 4)
    for py in range(size):
        for px in range(size):
            mask_index = py * size + px
            if not mask[mask_index]:
                continue
            sx = target_x + px
            sy = target_y + py
            source_index = (sy * width + sx) * 3
            red, green, blue = canvas[source_index], canvas[source_index + 1], canvas[source_index + 2]
            piece_index = mask_index * 4
            if edges[mask_index]:
                red = int(red * 0.42 + 255 * 0.58)
                green = int(green * 0.42 + 255 * 0.58)
                blue = int(blue * 0.42 + 255 * 0.58)
            piece[piece_index:piece_index + 4] = bytes((red, green, blue, 255))

            hole_index = (sy * width + sx) * 3
            background[hole_index] = int(red * 0.2 + 10 * 0.8)
            background[hole_index + 1] = int(green * 0.2 + 16 * 0.8)
            background[hole_index + 2] = int(blue * 0.2 + 28 * 0.8)
            if edges[mask_index]:
                background[hole_index] = 238
                background[hole_index + 1] = 242
                background[hole_index + 2] = 250

    background_rows = [
        background[y * width * 3:(y + 1) * width * 3]
        for y in range(height)
    ]
    piece_rows = [
        piece[y * size * 4:(y + 1) * size * 4]
        for y in range(size)
    ]
    background_png = _encode_png(width, height, background_rows, color_type=2)
    piece_png = _encode_png(size, size, piece_rows, color_type=6)
    return background_png, piece_png, target_x, target_y


def _data_uri(png_bytes):
    return 'data:image/png;base64,' + base64.b64encode(png_bytes).decode('ascii')


def create_challenge():
    """Create a slider challenge, store its answer server-side and return its public data."""
    rng = random.Random(secrets.randbits(128))
    background_png, piece_png, target_x, target_y = _build_images(rng)
    captcha_id = secrets.token_urlsafe(18)
    ttl = max(30, int(getattr(settings, 'LOGIN_CAPTCHA_TTL', 120)))
    cache.set(
        CACHE_PREFIX + captcha_id,
        {'x': target_x, 'y': target_y, 'width': IMAGE_WIDTH},
        timeout=ttl,
    )
    return {
        'captcha_id': captcha_id,
        'bg_image': _data_uri(background_png),
        'piece_image': _data_uri(piece_png),
        'piece_y': target_y,
        'piece_size': PIECE_SIZE,
        'image_width': IMAGE_WIDTH,
        'image_height': IMAGE_HEIGHT,
        'expires_in': ttl,
    }


def verify_challenge(captcha_id, offset_x):
    """Verify a slider offset. Every challenge can be checked only once."""
    if not captcha_id:
        return False
    key = CACHE_PREFIX + str(captcha_id)
    challenge = cache.get(key)
    if not challenge:
        return False
    cache.delete(key)
    try:
        offset = int(offset_x)
    except (TypeError, ValueError):
        return False
    tolerance = max(1, int(getattr(settings, 'LOGIN_CAPTCHA_TOLERANCE', 5)))
    return abs(offset - int(challenge['x'])) <= tolerance
