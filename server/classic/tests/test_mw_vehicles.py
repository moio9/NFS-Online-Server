"""Wire-level checks for mixed PC and Xbox customization records."""
import struct
import unittest

from classic.mw_mix.race import Handshake


def fragments(name, xbox, clock=False):
    raw = bytearray(408)
    order = ">" if xbox else "<"
    for pos in (0, 100, 262, 276):
        struct.pack_into(order + "H", raw, pos, 0x1234)
    for pos in (280, 304, 400):
        struct.pack_into(order + "I", raw, pos, 0x12345678)
    raw[278:280] = b"xy"
    raw[404:] = b"tail"
    # One flag bit, length in network order, packed bytes, seven padding bits.
    packed = ((1 << 16 | len(raw)) << (8 * len(raw))) | int.from_bytes(raw, "big")
    packed = ((packed << 7) | 0x53).to_bytes(411, "big")
    head = (b"\x10\x01\x02\x07\x70" + bytes(4) + struct.pack(">H", len(name)) + name
            + b"\x00\x04" + struct.pack(order + "I", 0x12345678))
    split = 243 - len(head)
    trailer = bytes(range(12)) + b"E" if clock else b"\x05"
    last = packed[split:]
    return (head + packed[:split] + trailer,
            b"\x10\x02\x02" + struct.pack(">H", len(last) * 8 - 7) + last + trailer)


class VehicleTests(unittest.TestCase):
    def test_native_fields_in_both_directions(self):
        for name in (b"A", b"Racing", b"LongDriverName1"):
            for clock in (False, True):
                for from_pc in (True, False):
                    with self.subTest(name=name, clock=clock, from_pc=from_pc):
                        link = Handshake()
                        source, dest = ("<II", ">II") if from_pc else (">II", "<II")
                        before = fragments(name, not from_pc, clock)
                        after = fragments(name, from_pc, clock)
                        for i in (0, 1, 0, 1):
                            data = struct.pack(source, 300 + i, 290) + before[i]
                            expected = struct.pack(dest, 300 + i, 290) + after[i]
                            self.assertEqual(link.translate(data, from_pc), (expected, None))

    def test_history_can_recover_first_fragment(self):
        def wire(xbox):
            first, last = fragments(b"Driver", xbox)
            header = struct.pack(">II" if xbox else "<II", 0x20000102, 250)
            return header + last + first + bytes([len(first)]) + b"old\x03"

        self.assertEqual(Handshake().translate(wire(False), True), (wire(True), None))

    def test_untouched_unmatched_or_invalid_records(self):
        first, last = fragments(b"Driver", False)
        link = Handshake()

        def check_unchanged(body, seq=300, from_pc=True, route=link):
            src, dst = ("<II", ">II") if from_pc else (">II", "<II")
            result, _ = route.translate(struct.pack(src, seq, 250) + body, from_pc)
            self.assertEqual(result, struct.pack(dst, seq, 250) + body)

        check_unchanged(first[:-1])
        check_unchanged(first[:23] + bytes(3) + first[26:])
        check_unchanged(first[:9] + b"\xff\xff" + first[11:])
        check_unchanged(first + b"\x00", 0x1000012c)
        check_unchanged(last, 301)
        link.translate(struct.pack("<II", 300, 250) + first, True)
        check_unchanged(last, 302)
        check_unchanged(last, 301, from_pc=False)
        check_unchanged(last, 301, route=Handshake())
        check_unchanged(last[:3] + b"\x00\x01" + last[5:], 301)
