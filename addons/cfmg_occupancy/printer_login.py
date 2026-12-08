"""Generate six-digit authenticator codes using RFC 6238."""

import base64
import binascii
import hmac


PERIOD_SECONDS = 30


def decode_setup_key(value: str) -> bytes:
    """Decode a Base32 setup key without including its value in errors."""
    error_message = 'The authenticator setup key must be valid Base32'
    if not isinstance(value, str):
        raise ValueError(error_message)
    normalized = ''.join(value.split())
    if not normalized or not normalized.isascii():
        raise ValueError(error_message)
    if '=' not in normalized:
        normalized += '=' * (-len(normalized) % 8)
    try:
        key = base64.b32decode(normalized, casefold=True)
    except binascii.Error:
        raise ValueError(error_message) from None
    if not key:
        raise ValueError(error_message)
    return key


def code_at(secret: bytes, unix_time: float) -> tuple[str, int]:
    """Return the current code and the Unix time at which it expires."""
    counter = int(unix_time // PERIOD_SECONDS)
    digest = hmac.digest(secret, counter.to_bytes(8, 'big'), 'sha1')
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset:offset + 4], 'big') & 0x7FFFFFFF
    return f'{value % 1_000_000:06d}', (counter + 1) * PERIOD_SECONDS
