"""Receiver-specific Carbon car fixtures. All player and vehicle data synthetic."""
import unittest

from carbon.accounts.identity import ClientPlatform, Identity
from carbon.ea.directory import GameSession
from carbon.gamemanager.session_object import (
    SESSION_OBJECT_PREFIX, SESSION_OBJECT_CHUNK_OFFSETS, SessionObjectError,
    convert_remote_car, rewrite_for_receiver,
)
from carbon.rebroadcaster.session_objects import SessionObjectCoordinator
from carbon.rebroadcaster.state import EndpointWireState
from carbon.theater.directory import CarbonGame, CarbonParticipant, CarbonTicketResolution

PC, XB, UNKNOWN = ClientPlatform.PC, ClientPlatform.XBOX360, ClientPlatform.UNKNOWN


def fragments(payload):
    blocks = []
    for offset in SESSION_OBJECT_CHUNK_OFFSETS:
        part = payload[offset:offset + 484]
        header = SESSION_OBJECT_PREFIX + b"".join(
            n.to_bytes(4, "big") for n in (5, len(payload), offset, 484)
        )
        blocks.append(header + len(part).to_bytes(2, "big") + part)
    return tuple(blocks)


def payload(platform, name=b"Driver1"):
    endian = "big" if platform is XB else "little"
    record = bytearray(0x42c)
    for pos in (0, 0xD2, 0x138, 0x13A, 0x13C, 0x142, 0x146, 0x14A, 0x14E, 0x33C):
        record[pos:pos + 2] = (0x1234).to_bytes(2, endian)
    for pos in (0xD8, 0xE0, 0xF4, 0xF8, 0x128, 0x130, 0x134, 0x340):
        record[pos:pos + 4] = (0x3f800000).to_bytes(4, endian)
    record[0xd4:0xd8] = bytes.fromhex("0100abcd")
    record[0x13e:0x142] = b"ABCD"
    record[0x144:0x146] = b"EF"
    record[0x344:] = bytes(range(0x42c - 0x344))
    return (bytes.fromhex("00000004 00000064 00000001 00000000 ffffffff 22012b18")
            + len(name).to_bytes(2, "big") + name + b"\x00\x04"
            + (0x12345678).to_bytes(4, endian) + b"\x04\x2c" + record)


class CrossplayCarTests(unittest.TestCase):
    def test_exact_native_fields_and_unchanged_network_lengths_and_bytes(self):
        for length in (1, 4, 7, 15, 16, 25):
            for src, dst in ((PC, XB), (XB, PC)):
                blocks = fragments(payload(src, b"a" * length))
                self.assertEqual(convert_remote_car(blocks), fragments(payload(dst, b"a" * length)))

    def test_split_word_at_fragment_boundary(self):
        # Record starts at 41. The second layer group crossing byte 484
        # contains a two-byte index at customization offset 442.
        data = bytearray(payload(PC))
        data[483:485] = b"\x12\x34"
        result = convert_remote_car(fragments(data))
        self.assertEqual(result[0][-1:], b"\x34")
        self.assertEqual(result[1][23:24], b"\x12")
        self.assertEqual(convert_remote_car(result), fragments(data))

    def test_unknown_layout_is_never_blindly_swapped(self):
        data = payload(PC)
        for pos in (3, 20, 25, 34, 40):
            bad = bytearray(data)
            bad[pos] ^= 1
            with self.assertRaises(SessionObjectError):
                convert_remote_car(fragments(bad))
        for bad in ((), fragments(data)[:-1], fragments(data)[::-1], fragments(data[:-1])):
            with self.assertRaises(SessionObjectError):
                convert_remote_car(bad)

    def test_mixed_or_malformed_fragment_headers_are_rejected(self):
        first, middle, last = fragments(payload(PC))
        for field in (0, 8, 12, 22):  # prefix, object ID, total size, chunk size
            with self.subTest(field=field), self.assertRaises(SessionObjectError):
                bad = bytearray(middle)
                bad[field] ^= 1
                convert_remote_car((first, bytes(bad), last))

    def test_publication_by_recipient_including_bootstrap_and_retries(self):
        for src in (PC, UNKNOWN, XB):
            group = [src, XB, UNKNOWN, PC]
            people = {i: CarbonParticipant(Identity(str(i), str(i), i, i, p), i)
                      for i, p in enumerate(group, 1)}
            game = CarbonGame("12", "u", "l", GameSession(12, 1, 1),
                              people[1].identity, {}, people, server_hosted=True)
            addr = {i: ("127.0.0.1", 41000 + i) for i in people}
            bindings = {addr[i]: CarbonTicketResolution(game, who) for i, who in people.items()}
            wires = {a: EndpointWireState() for a in bindings}
            obj = SessionObjectCoordinator(None, wires, bindings, is_host=lambda b: True)
            original = fragments(payload(src))
            wires[addr[1]].session_blocks = dict(zip(SESSION_OBJECT_CHUNK_OFFSETS, original))
            for i, dst in enumerate(group[1:], 2):
                def select(offsets):
                    return obj.select_remote_parts(addr[1], addr[i], offsets=offsets,
                                                   allow_pending_bootstrap=True)
                first = select({0})
                self.assertEqual(select({0}), ())
                rest = select({484, 968})
                expected = rewrite_for_receiver(fragments(payload(dst)),
                                                remote_object_id=2, remote_slot=0)
                self.assertEqual(first + rest, expected)
                self.assertEqual(select({484, 968}), ())
            self.assertEqual(tuple(wires[addr[1]].session_blocks.values()), original)
