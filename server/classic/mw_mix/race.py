"""CommUDP connection tokens, wire order and MW vehicle records."""
import struct

from .vehicles import convert_custom


def _vehicle_offset(body, start, end):
    """Locate a stock vehicle ID, excluding the optional 12-byte clock."""
    if end - start < 20 or body[start:start + 3] != b'\x10\x01\x01':
        return None
    kind = body[end - 1]
    if kind not in (0x05, 0x45):
        return None
    limit = end - (13 if kind == 0x45 else 1)
    bits = int.from_bytes(body[start + 3:start + 5], 'big')
    name_size = int.from_bytes(body[start + 9:start + 11], 'big')
    pos = start + 13 + name_size
    if (name_size and bits == 97 + 8 * name_size and pos + 5 == limit
            and body[pos - 2:pos] == b'\x00\x04'):
        return pos
    return None


def _convert_vehicles(seq, body, pending=None):
    """Process CommUDP history oldest first. Validate framing before any edits."""
    count, serial = seq >> 28, seq & 0x0fffffff
    if serial < 256 + count or len(body) < 20:
        return body
    end = len(body)
    spans = []
    for _ in range(count):
        size = body[end - 1]
        start = end - 1 - size
        if not size or start <= 0:
            return body
        spans.append((start, end - 1))
        end = start
    spans.append((0, end))

    if pending is None:
        pending = {}
    result = None
    for number, (start, end) in enumerate(spans, serial - count):
        pos = _vehicle_offset(body, start, end)
        if pos is None:
            result = convert_custom(body, start, end, number, pending, result)
        else:
            if result is None:
                result = bytearray(body)
            result[pos:pos + 4] = body[pos:pos + 4][::-1]
    return body if result is None else bytes(result)


class Handshake:
    """Keep local CommUDP tokens scoped to their endpoint and game."""
    def __init__(self, *, controls_only=False, pc_host=False):
        self.pc_host = pc_host
        self.controls_only = controls_only
        self._fragments = {True: {}, False: {}}
        self.pc_token = None
        self.xbox_token = None if pc_host else 0

    def translate(self, payload, from_pc):
        """Convert each native 32-bit word in the header and recognized
        vehicle IDs. The outer ASI address is handled by the relay.
        Sequence flags include the history count.
        Only connection controls use a peer-specific token instead of an ACK.
        """
        if len(payload) < 8:
            return payload, None
        src, dst = ('<II', '>II') if from_pc else ('>II', '<II')
        seq, ack = struct.unpack_from(src, payload)
        if len(payload) == 8:
            from_host = from_pc == self.pc_host
            if (not from_host and seq == 1) or (from_host and seq in (2, 5)):
                if seq != 2:
                    if from_pc:
                        self.pc_token = ack
                    else:
                        self.xbox_token = ack
                target = self.xbox_token if from_pc else self.pc_token
                if seq == 2 and target is None:
                    return None, None
                return struct.pack(dst, seq, target or 0), seq
        # The isolated pair transport historically passes data and
        # disconnects through. Only Classic translates those datagrams.
        if self.controls_only:
            return payload, None
        if len(payload) == 8 and seq == 3:
            ack = (self.xbox_token if from_pc else self.pc_token) or 0
        body = _convert_vehicles(seq, payload[8:], self._fragments[from_pc])
        return struct.pack(dst, seq, ack) + body, None
