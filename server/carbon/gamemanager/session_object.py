"""Carbon non-GM 0x1e race-session object helpers.

A local car/session object is uploaded in three logical chunks at offsets
0x000, 0x1e4 and 0x3c8. Object ids are receiver-local, so rebroadcasting must
rewrite the id and the room-player slot while preserving the real car payload.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Iterator

from carbon.gamemanager.protocol import OLMessageType, logical_message


_CHUNK_HEADER_SIZE = 23
_CAR_BUILD_MARKER = bytes.fromhex("22012b18")
_CUSTOMIZATION_SIZE = 0x42C

SESSION_OBJECT_PREFIX = logical_message(OLMessageType.BIG_MESSAGE)
SESSION_OBJECT_CHUNK_OFFSETS = (0, 0x1E4, 0x3C8)
# Compatibility alias for pre-V693 callers.
CAPTURE_OFFSETS = SESSION_OBJECT_CHUNK_OFFSETS


class SessionObjectError(ValueError):
    pass


@dataclass(frozen=True)
class SessionObjectBlock:
    object_id: int
    total_size: int
    offset: int
    raw: bytes


def _parse_session_object_at(body: bytes, start: int) -> tuple[SessionObjectBlock, int] | None:
    """Parse one complete 0x1e chunk beginning at *start*."""
    header_end = start + _CHUNK_HEADER_SIZE
    if start < 0 or header_end > len(body):
        return None
    if body[start:start + len(SESSION_OBJECT_PREFIX)] != SESSION_OBJECT_PREFIX:
        return None

    object_id = int.from_bytes(body[start + 5:start + 9], "big")
    total_size = int.from_bytes(body[start + 9:start + 13], "big")
    offset = int.from_bytes(body[start + 13:start + 17], "big")
    maximum_chunk_size = int.from_bytes(body[start + 17:start + 21], "big")
    chunk_size = int.from_bytes(body[start + 21:header_end], "big")
    end = header_end + chunk_size
    if (
        object_id <= 0
        or total_size <= 0
        or offset not in SESSION_OBJECT_CHUNK_OFFSETS
        or maximum_chunk_size <= 0
        or chunk_size <= 0
        # The first chunk must contain the two slot fields that the receiver
        # rewrites, at payload offsets 12 and 16.
        or (offset == 0 and chunk_size < 20)
        or chunk_size > maximum_chunk_size
        or offset >= total_size
        or offset + chunk_size > total_size
        or end > len(body)
    ):
        return None
    return (
        SessionObjectBlock(object_id, total_size, offset, body[start:end]),
        end,
    )


def iter_session_object_blocks(raw: bytes) -> Iterator[SessionObjectBlock]:
    """Yield complete 0x1e chunks, including chunks embedded in compounds."""
    body = bytes(raw)
    cursor = 0
    while cursor < len(body):
        start = body.find(SESSION_OBJECT_PREFIX, cursor)
        if start < 0:
            return
        parsed = _parse_session_object_at(body, start)
        if parsed is None:
            cursor = start + 1
            continue
        block, cursor = parsed
        yield block


def parse_session_object_block(raw: bytes) -> SessionObjectBlock | None:
    body = bytes(raw)
    if not body.startswith(SESSION_OBJECT_PREFIX):
        return None
    parsed = _parse_session_object_at(body, 0)
    return parsed[0] if parsed is not None else None


def unique_blocks(blocks: Iterable[bytes]) -> tuple[SessionObjectBlock, ...]:
    by_offset: dict[int, SessionObjectBlock] = {}
    for raw in blocks:
        parsed = parse_session_object_block(raw)
        if parsed is not None:
            by_offset.setdefault(parsed.offset, parsed)
    return tuple(by_offset[offset] for offset in sorted(by_offset))


def is_session_object_complete(blocks: Iterable[bytes]) -> bool:
    parsed = unique_blocks(blocks)
    return (
        {item.offset for item in parsed} >= set(SESSION_OBJECT_CHUNK_OFFSETS)
        and len({item.object_id for item in parsed}) == 1
        and len({item.total_size for item in parsed}) == 1
    )


def is_capture_complete(blocks: Iterable[bytes]) -> bool:
    """Compatibility alias; use :func:`is_session_object_complete`."""
    return is_session_object_complete(blocks)


def first_block_identity(blocks: Iterable[bytes]) -> tuple[int, int, str]:
    """Return source object id, player id and embedded persona when available."""
    first = next((item.raw for item in unique_blocks(blocks) if item.offset == 0), b"")
    if not first:
        return 0, 0, ""
    player_id = int.from_bytes(first[31:35], "big") if len(first) >= 35 else 0
    name = ""
    marker = first.find(_CAR_BUILD_MARKER, _CHUNK_HEADER_SIZE)
    if marker >= 0 and marker + 6 <= len(first):
        size = first[marker + 5]
        start = marker + 6
        end = start + size
        if end <= len(first):
            name = first[start:end].decode("ascii", errors="ignore")
    return int.from_bytes(first[5:9], "big"), player_id, name


def rewrite_for_receiver(
    blocks: Iterable[bytes],
    *,
    remote_object_id: int,
    remote_slot: int,
) -> tuple[bytes, ...]:
    object_id = int(remote_object_id)
    slot = int(remote_slot)
    if not 1 <= object_id <= 0xFFFFFFFF:
        raise SessionObjectError(f"invalid remote object id: {remote_object_id}")
    if not 0 <= slot <= 0xFFFFFFFF:
        raise SessionObjectError(f"invalid remote slot: {remote_slot}")

    parsed = unique_blocks(blocks)
    if not is_session_object_complete(item.raw for item in parsed):
        raise SessionObjectError(
            "incomplete or inconsistent 0x1e object"
        )
    rewritten: list[bytes] = []
    for item in parsed:
        body = bytearray(item.raw)
        body[5:9] = object_id.to_bytes(4, "big")
        if item.offset == 0:
            if len(body) < 43:
                raise SessionObjectError("truncated offset-zero 0x1e block")
            # Type-4 stores the receiver-local player slot twice.  The source
            # publishes these fields as ``0 / -1`` until it is allocated.
            # Retail rewrites both to the destination slot: invite-join
            # frames 766 -> 777 and Challenge frames 2484 -> 2493 change
            # ``0 / ffffffff`` to ``1 / 1`` for the joining guest.  Leaving
            # the first copy at zero creates an internally inconsistent
            # remote object and the guest never completes its native
            # ClockSyncStart (0x02) transition.
            body[35:39] = slot.to_bytes(4, "big")
            body[39:43] = slot.to_bytes(4, "big")
        rewritten.append(bytes(body))
    return tuple(rewritten)


def _swap_car_fields(data: bytearray, start: int) -> None:
    """Swap the native 0x42c-byte customization record between PC and 360.

    Xbox 0x825c33e0 packs 106 part indices, two paint records, tuning,
    20 vinyl slots and byte-sized sliders. Offsets are relative to the
    customization record, excluding the preceding car key and lengths.
    """
    def swap(offset: int, width: int) -> None:
        pos = start + offset
        data[pos:pos + width] = data[pos:pos + width][::-1]

    for offset in range(0, 0xD4, 2):
        swap(offset, 2)
    # Two paint flags and alignment bytes at 0xd4 are not words.
    for offset in range(0xD8, 0x138, 4):
        swap(offset, 4)
    for layer in range(0x138, 0x340, 26):
        # Part, two coordinates, then four color indices interleaved
        # with single-byte parameters.
        for field in (0, 2, 4, 10, 14, 18, 22):
            swap(layer + field, 2)
    swap(0x340, 4)  # layer flags. Count and sliders after this are bytes.


def convert_remote_car(blocks: tuple[bytes, ...]) -> tuple[bytes, ...]:
    """Convert one complete, ordered Type-4 publication for an opposite-endian peer.

    The wire header and lengths are big-endian on both platforms. Xbox
    0x82629418 serializes the car key and customization as two raw byte
    arrays. A multibyte field can straddle a chunk boundary depending on
    persona length, so convert before selecting individual offsets.
    """
    data = bytearray()
    identity = None
    for block in blocks:
        chunk = parse_session_object_block(block)
        if chunk is None or len(chunk.raw) != len(block):
            raise SessionObjectError("invalid remote car fragment")
        if identity is None:
            identity = (chunk.object_id, chunk.total_size)
        if identity != (chunk.object_id, chunk.total_size) or chunk.offset != len(data):
            raise SessionObjectError("inconsistent remote car fragments")
        data.extend(block[_CHUNK_HEADER_SIZE:])
    if (
        identity is None or len(data) != identity[1] or len(data) < 26
        or data[:4] != b"\x00\x00\x00\x04" or data[20:24] != _CAR_BUILD_MARKER
    ):
        raise SessionObjectError("unsupported remote car header")
    cursor = 26 + int.from_bytes(data[24:26], "big")
    if (len(data) != cursor + 8 + _CUSTOMIZATION_SIZE or data[cursor:cursor + 2] != b"\x00\x04"
            or int.from_bytes(data[cursor + 6:cursor + 8], "big") != _CUSTOMIZATION_SIZE):
        raise SessionObjectError("unsupported remote car layout")
    data[cursor + 2:cursor + 6] = data[cursor + 2:cursor + 6][::-1]
    _swap_car_fields(data, cursor + 8)
    result = []
    pos = 0
    for block in blocks:
        end = pos + len(block) - _CHUNK_HEADER_SIZE
        result.append(block[:_CHUNK_HEADER_SIZE] + data[pos:end])
        pos = end
    return tuple(result)
