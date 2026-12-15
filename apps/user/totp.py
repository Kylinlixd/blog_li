"""Small RFC 6238 TOTP implementation plus recovery-code helpers.

Kept dependency-free (only the Python standard library) so deploying two-factor
authentication does not require installing pyotp or qrcode.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache

DIGITS = 6
PERIOD = 30
WINDOW = 1
RECOVERY_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
DEFAULT_ISSUER = 'SilentTime'


def generate_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode('ascii').rstrip('=')


def _decode_secret(secret):
    normalized = (secret or '').strip().replace(' ', '').upper()
    normalized += '=' * (-len(normalized) % 8)
    return base64.b32decode(normalized.encode('ascii'), casefold=True)


def code_at_step(secret, step):
    digest = hmac.new(
        _decode_secret(secret),
        struct.pack('>Q', step),
        hashlib.sha1,
    ).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10 ** DIGITS)).zfill(DIGITS)


def verify_code(secret, code, now=None, window=WINDOW):
    """Return the matched time step, or None when the code is invalid."""
    normalized = ''.join(str(code or '').split()).replace('-', '')
    if len(normalized) != DIGITS or not normalized.isdigit():
        return None
    current_step = int((time.time() if now is None else now) // PERIOD)
    for delta in range(-window, window + 1):
        step = current_step + delta
        if hmac.compare_digest(code_at_step(secret, step), normalized):
            return step
    return None


def consume_step(user_id, step, ttl=90):
    """Reject replaying the same TOTP code for the same user."""
    key = f'totp:used:{user_id}:{step}'
    return cache.add(key, True, timeout=ttl)


def generate_recovery_codes(count=8):
    codes = []
    for _ in range(count):
        raw = ''.join(secrets.choice(RECOVERY_ALPHABET) for _ in range(8))
        codes.append(f'{raw[:4]}-{raw[4:]}')
    return codes


def hash_recovery_codes(codes):
    return [make_password(code) for code in codes]


def verify_recovery_code(user, code):
    """Consume one recovery code. Returns True when it matched."""
    normalized = str(code or '').strip().upper().replace(' ', '')
    if len(normalized) == 8 and '-' not in normalized:
        normalized = f'{normalized[:4]}-{normalized[4:]}'
    hashes = list(user.totp_recovery_codes or [])
    for index, hashed in enumerate(hashes):
        if check_password(normalized, hashed):
            del hashes[index]
            user.totp_recovery_codes = hashes
            user.save(update_fields=['totp_recovery_codes', 'updated_at'])
            return True
    return False


def build_otpauth_url(secret, account, issuer=None):
    issuer = issuer or getattr(settings, 'TWO_FACTOR_ISSUER', DEFAULT_ISSUER)
    label = quote(f'{issuer}:{account}', safe='')
    query = urlencode({
        'secret': secret,
        'issuer': issuer,
        'algorithm': 'SHA1',
        'digits': DIGITS,
        'period': PERIOD,
    })
    return f'otpauth://totp/{label}?{query}'
