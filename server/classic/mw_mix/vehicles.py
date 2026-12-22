"""Translate native MW car fields inside GameLink messages on mixed links."""

CUSTOM_SIZE = 408
FIRST_FRAGMENT_BYTES = 238
# (first byte, exclusive end, width) in the unpacked customization record.
# Padding and the trailing byte fields have the same order on both platforms.
CUSTOM_FIELDS = ((0, 278, 2), (280, 404, 4))
HISTORY_LIMIT = 16  # Current message plus at most 15 repeated messages.


def _swap_fields(buf, start, stop, base):
    """The one-bit flag shifts each field across byte boundaries."""
    for first, end, width in CUSTOM_FIELDS:
        for offset in range(first, end, width):
            i = start + offset - base
            # A field spanning two datagrams cannot be reordered in place.
            if i < start or i + width >= stop:
                continue
            field = [(buf[j] & 127) << 1 | (buf[j + 1] >> 7)
                     for j in range(i, i + width)]
            for j, value in enumerate(reversed(field), i):
                buf[j] = (buf[j] & 128) | (value >> 1)
                buf[j + 1] = (buf[j + 1] & 127) | ((value & 1) << 7)


def convert_custom(body, start, end, number, pending, result):
    """Match the two-fragment customization layout without a model allowlist."""
    header = body[start:start + 3]
    if header not in (b'\x10\x01\x02', b'\x10\x02\x02') or end - start < 20:
        return result
    kind = body[end - 1]
    if kind not in (0x05, 0x45):
        return result
    limit = end - (13 if kind == 0x45 else 1)
    bits = int.from_bytes(body[start + 3:start + 5], 'big')
    if header[1] == 2:
        used = pending.get(number)
        if used is None or bits != (CUSTOM_SIZE - used) * 8 + 1:
            return result
        if limit - start != 5 + CUSTOM_SIZE - used + 1:
            return result
        if result is None:
            result = bytearray(body)
        _swap_fields(result, start + 5, limit, used)
        return result

    if bits != FIRST_FRAGMENT_BYTES * 8 or limit - start != 5 + FIRST_FRAGMENT_BYTES:
        return result
    name_size = int.from_bytes(body[start + 9:start + 11], 'big')
    pos = start + 13 + name_size
    if not 1 <= name_size <= 15 or body[pos - 2:pos] != b'\x00\x04':
        return result
    # The customization flag and the following 16-bit length share a byte.
    prefix = int.from_bytes(body[pos + 4:pos + 7], 'big') >> 7
    if prefix != (1 << 16) | CUSTOM_SIZE:
        return result
    if result is None:
        result = bytearray(body)
    result[pos:pos + 4] = body[pos:pos + 4][::-1]
    first = pos + 6
    _swap_fields(result, first, limit, 0)
    pending[number + 1] = limit - first
    if len(pending) > HISTORY_LIMIT:
        del pending[next(iter(pending))]
    return result
