"""Loopback MW crossplay with one socket per game and a shared public IP."""
from collections import deque
from contextlib import ExitStack
from importlib.util import find_spec
from itertools import combinations
import socket
import struct
import unittest

from classic.mw_mix.address import CHANNELS, relay_addresses
from classic.protocols.frame import ClassicEAFrame as Frame
from classic.protocols.password import make_password_token
from classic.protocols.stream import ClassicEAStreamDecoder
from classic.tests import test_combined_runtime
from classic.tests.test_mw_modes import running


class Player:
    def __init__(self, stack, app, name, xbox):
        self.name, self.xbox = name, xbox
        self.decoder = ClassicEAStreamDecoder()
        self.pending = deque()
        self.room_members = set()
        app.credentials.create_account(name, "secret", persona=name)
        if xbox:
            from websockets.sync.client import connect

            base = f"ws://127.0.0.1:{app.xbox_gateway.port}/api/carbon-transport/mw-"
            with connect(base + "xbox-dir") as directory:
                directory.send(b"T" + Frame.from_fields("@dir", {"PROD": "nfs-xbox-2006"}).encode())
                reply, _ = Frame.decode_one(directory.recv(timeout=3)[1:])
                mask = reply.fields()["MASK"]
            self.lobby = stack.enter_context(connect(
                base + "xbox-lobby", additional_headers={"X-MW-Peers": "3"}))
            self.request("auth", {"GTAG": name, "NAME": name, "PASS": make_password_token("secret", mask)})
            self.request("pers", {"GTAG": name})
        else:
            conn, _ = test_combined_runtime.CombinedRuntimeTests()._login(app.mw.bootstrap_listener.bound_endpoint, name, name, "secret")
            self.lobby = stack.enter_context(conn)
            self.udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            self.udp.bind(("127.0.0.1", 0))
            self.udp.settimeout(2)
            self.relay = ("127.0.0.1", app.race_listener.bound_endpoint.port)

    def send(self, cmd, fields=()):
        wire = Frame.from_fields(cmd, fields).encode()
        if self.xbox:
            self.lobby.send(b"T" + wire)
        else:
            self.lobby.sendall(wire)

    def until(self, cmd):
        for _ in range(100):
            while not self.pending:
                if self.xbox:
                    data = self.lobby.recv(timeout=3)
                    assert data[:1] == b"T", data[:1]
                    data = data[1:]
                else:
                    data = self.lobby.recv(32768)
                assert data, "lobby closed"
                self.pending.extend(self.decoder.feed(data))
            frame = self.pending.popleft()
            if self.xbox and frame.command == "+usm":
                self.room_members.add(frame.fields()["N"])
            if frame.command == "~png":
                self.send("~png", frame.fields())
            if frame.command == cmd:
                return frame.fields()
        raise AssertionError((self.name, cmd))

    def request(self, cmd, fields=()):
        self.send(cmd, fields)
        return self.until(cmd)

    def roster(self, fields):
        self.addresses = {fields[f"OPPO{i}"]: fields[f"ADDR{i}"] for i in range(int(fields["COUNT"]))}
        return fields

    def prefix(self, other):
        addr = self.addresses[other.name]
        if self.xbox:
            return dict(zip((ip for ip, _ in relay_addresses()), CHANNELS))[addr]
        return struct.pack("!H", 3658) + socket.inet_aton(addr)

    def transmit(self, other, seq, ack, payload=b""):
        order = ">II" if self.xbox else "<II"
        data = self.prefix(other) + struct.pack(order, seq, ack) + payload
        if self.xbox:
            self.lobby.send(data)
        else:
            self.udp.sendto(data, self.relay)

    def read_packet(self, other):
        if self.xbox:
            data = self.lobby.recv(timeout=2)
            while data[:1] == b"T":
                self.pending.extend(self.decoder.feed(data[1:]))
                data = self.lobby.recv(timeout=2)
        else:
            data, source = self.udp.recvfrom(4102)
            assert source == self.relay
        prefix = self.prefix(other)
        assert data.startswith(prefix), (self.name, other.name, data[:6], prefix)
        body = data[len(prefix):]
        return (*struct.unpack_from(">II" if self.xbox else "<II", body), body[8:])


@unittest.skipUnless(find_spec("websockets"), "Xbox gateway dependency required")
class MeshTests(unittest.TestCase):
    def exercise(self, platforms):
        count = len(platforms)
        consoles = sum(platforms)
        with running("crossplay", enable_u2=False, mw_crossplay_pc_host=True) as app, ExitStack() as stack:
            players = [Player(stack, app, f"Pilot{i}", xbox) for i, xbox in enumerate(platforms)]
            host = players[0]
            version = 192641 if host.xbox else 192359
            params = f"V%3d{version}%0aP%3d1%0aE%3d17%0a"
            host.request("ucre", {"NAME": "Race", "SIZE": 4, "PARAMS": params})
            game = host.request("gcre", {"NAME": host.name, "MAXSIZE": 4})
            self.assertEqual(game["MAXSIZE"], "4")
            if host.xbox:
                host.request("gset", {"SESS": "session", "PLATPARAMS": "platform"})
            for index, guest in enumerate(players[1:], 1):
                self.assertEqual(guest.request("usea")["COUNT"], "1")
                room = guest.until("+uss")
                self.assertEqual(room["S"], "4")
                guest.request("ujoi", {"IDENT": room["I"]})
                joined = guest.request("gjoi", {"IDENT": game["IDENT"], "NAME": host.name})
                self.assertEqual(joined.get("COUNT"), str(index + 1))
                if guest.xbox:
                    self.assertEqual(guest.room_members, {p.name for p in players[:index + 1]})
                if not host.xbox:
                    host.request("gset", {"MINSIZE": 2})
            for player in players:
                if player is players[-1]:
                    fields = joined
                else:
                    fields = player.until("+mgm")
                    while fields["COUNT"] != str(count):
                        fields = player.until("+mgm")
                player.roster(fields)
                self.assertEqual(fields["SELF"] if player.xbox else fields["HOST"],
                                 player.name if player.xbox else host.name)
                self.assertEqual(set(player.addresses), {p.name for p in players})
                self.assertEqual(len(set(player.addresses.values())), count)
                self.assertEqual("SESS" in fields, player.xbox)
            self.assertEqual(len(app.mixed.routes), consoles * (count - consoles))
            self.start_race(players, 0)
            if 0 < consoles < count:
                replacement = host.request("gcre", {"NAME": host.name, "MAXSIZE": 4})
                self.assertNotEqual(replacement["IDENT"], game["IDENT"])
                if host.xbox:
                    host.request("gset", {"SESS": "next", "PLATPARAMS": "next-platform"})
                returning = [host, *reversed(players[1:])]
                for index, guest in enumerate(returning[1:], 1):
                    if not guest.xbox:
                        guest.udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                        guest.udp.bind(("127.0.0.1", 0))
                        guest.udp.settimeout(2)
                    guest.request("ujoi", {"IDENT": room["I"]})
                    reply = guest.request("gjoi", {"IDENT": replacement["IDENT"], "NAME": host.name})
                    self.assertEqual(reply.get("COUNT"), str(index + 1))
                    if not host.xbox:
                        host.request("gset", {"MINSIZE": 2})
                self.start_race(returning, 1)

    def start_race(self, players, generation):
        for index, (first, second) in enumerate(combinations(players, 2)):
            with self.subTest(edge=(first.name, second.name), generation=generation):
                a, b = 100 + index + generation * 10, 200 + index + generation * 10
                first.transmit(second, 5, a)
                second.transmit(first, 1, b)
                self.assertEqual(first.read_packet(second)[0], 1)
                self.assertEqual(second.read_packet(first)[0], 5)
                first.transmit(second, 2, a)
                expected = a if first.xbox and second.xbox else b
                self.assertEqual(second.read_packet(first), (2, expected, b""))
        players[0].send("gsta")
        for player in players:
            previous = player.addresses
            player.roster(player.until("+ses"))
            self.assertEqual(previous, player.addresses)
        # Reuse the same UDP source for all opponents and interleave every link.
        seq = 259 + generation
        for sender in players:
            for dest in players:
                if sender != dest:
                    body = (sender.name + dest.name).encode()
                    sender.transmit(dest, seq, seq - 1, body)
                    self.assertEqual(dest.read_packet(sender), (seq, seq - 1, body))

                    # A stock vehicle field, including the ID used by the Supra.
                    # Tuned cars with customization data use a different layout.
                    for delta, model in enumerate((0x66F13434, 0x90944519), 1):
                        src = self.stock_car(sender.name, model, sender.xbox)
                        expected = self.stock_car(sender.name, model, dest.xbox)
                        sender.transmit(dest, seq + delta, seq, src)
                        self.assertEqual(dest.read_packet(sender), (seq + delta, seq, expected))

    @staticmethod
    def stock_car(name, model, xbox):
        label = name.encode("ascii")
        header = struct.pack(">BBBHIH", 0x10, 1, 1, 97 + 8 * len(label), 1, len(label))
        code = model.to_bytes(4, "big" if xbox else "little")
        return header + label + b"\x00\x04" + code + b"\x00\x05"

    def test_two_xboxes_one_pc(self):
        self.exercise([True, False, True])

    def test_two_pcs_one_xbox(self):
        self.exercise([False, True, False])

    def test_pc_host_two_xboxes(self):
        self.exercise([False, True, True])

    def test_xbox_host_two_pcs(self):
        self.exercise([True, False, False])

    def test_xbox_host(self):
        self.exercise([True, False, True, False])

    def test_three_pcs(self):
        self.exercise([True, False, False, False])

    def test_xbox_joins_three_pcs(self):
        self.exercise([False, False, False, True])

    def test_three_consoles(self):
        self.exercise([False, True, True, True])

    def test_four_consoles(self):
        self.exercise([True, True, True, True])

    def test_pc_host(self):
        self.exercise([False, True, False, True])


@unittest.skipUnless(find_spec("websockets"), "Xbox gateway dependency required")
class RosterTests(unittest.TestCase):
    def test_owner_deletion_ends_only_xbox_peer_sessions(self):
        with running("crossplay", enable_u2=False, mw_crossplay_pc_host=True) as app, ExitStack() as stack:
            host, xbox, pc = [Player(stack, app, f"Pilot{i}", i != 2) for i in range(3)]
            host.request("ucre", {"NAME": "Race", "SIZE": 4, "PARAMS": "V%3d192641%0aP%3d1%0aE%3d17%0a"})
            game = host.request("gcre", {"NAME": host.name, "MAXSIZE": 4})
            host.request("gset", {"SESS": "$session", "PLATPARAMS": "platform"})
            for guest in (xbox, pc):
                guest.request("usea")
                room = guest.until("+uss")
                guest.request("ujoi", {"IDENT": room["I"]})
                guest.request("gjoi", {"IDENT": game["IDENT"], "NAME": host.name})
            # Drain the join updates before checking the deletion sequence.
            for guest in (xbox, pc):
                guest.request("onln", {"PERS": host.name})
            host.request("gdel")
            deleted = {"IDENT": game["IDENT"]}
            self.assertEqual(xbox.until("+mgm"), {
                **deleted, "NAME": host.name, "SESS": "$session", "COUNT": "0",
            })
            self.assertEqual(xbox.until("+mgm"), deleted)
            self.assertEqual(pc.until("+mgm"), deleted)

    def test_owner_disconnect_after_room_teardown(self):
        with running("crossplay", enable_u2=False, mw_crossplay_pc_host=True) as app, ExitStack() as stack:
            host, a, b = [Player(stack, app, f"Pilot{i}", True) for i in range(3)]
            host.request("ucre", {"NAME": "Race", "SIZE": 4, "PARAMS": "V%3d192641%0aP%3d1%0aE%3d17%0a"})
            game = host.request("gcre", {"NAME": host.name, "MAXSIZE": 4})
            host.request("gset", {"SESS": "session", "PLATPARAMS": "platform"})
            for guest in (a, b):
                guest.request("usea")
                room = guest.until("+uss")
                guest.request("ujoi", {"IDENT": room["I"]})
                guest.request("gjoi", {"IDENT": game["IDENT"], "NAME": host.name})
            relay = app.mixed
            routes = [(addr, channel) for (addr, channel), (r, uid, _, _) in relay.xbox_targets.items()
                      if uid == r.game.owner_id]
            self.assertEqual(len(routes), 2)
            close = bytes.fromhex("0000000300000001")
            expected = [relay.udp.handler(ch + close, addr) for addr, ch in routes]
            self.assertTrue(all(expected))
            host.request("gdel")
            host.request("udel")
            a.until("+sst")
            for (addr, ch), reply in zip(routes, expected):
                self.assertFalse(relay.udp.handler(ch + bytes(8), addr))
                self.assertEqual(relay.udp.handler(ch + close, addr), reply)
                self.assertFalse(relay.udp.handler(ch + close, addr))

    def test_xbox_rematch_before_host_session(self):
        with running("crossplay", enable_u2=False, mw_crossplay_pc_host=True) as app, ExitStack() as stack:
            host, a, b = [Player(stack, app, f"Pilot{i}", True) for i in range(3)]
            host.request("ucre", {"NAME": "Race", "SIZE": 4, "PARAMS": "V%3d192641%0aP%3d1%0aE%3d17%0a"})
            for turn in range(2):
                game = host.request("gcre", {"NAME": host.name, "MAXSIZE": 4})
                if not turn:
                    host.request("gset", {"SESS": "first", "PLATPARAMS": "old"})
                for guest in (a, b):
                    if not turn:
                        guest.request("usea")
                        room = guest.until("+uss")
                    guest.request("ujoi", {"IDENT": room["I"]})
                    joined = guest.request("gjoi", {"IDENT": game["IDENT"], "NAME": host.name})
                    if turn:
                        self.assertFalse(joined.get("SESS"))
            for guest in (a, b):
                for _ in range(4):
                    if guest.until("+mgm")["COUNT"] == "3":
                        break
                else:
                    self.fail("Incomplete roster before the host published its session")
            ack = host.request("gset", {"SESS": "second", "PLATPARAMS": "new"})
            for guest in (host, a, b):
                # The first guest may have another pre-session roster queued.
                for _ in range(4):
                    update = guest.until("+mgm")
                    if update.get("SESS"):
                        break
                for key in ("IDENT", "COUNT", "SESS", "PLATPARAMS"):
                    self.assertEqual(update[key], ack[key])

    def test_return_in_changed_order(self):
        with running("crossplay", enable_u2=False, mw_crossplay_pc_host=True) as app, ExitStack() as stack:
            host, pc, a, b = [Player(stack, app, f"Pilot{i}", i != 1) for i in range(4)]
            host.request("ucre", {"NAME": "Race", "SIZE": 4, "PARAMS": "V%3d192641%0aP%3d1%0aE%3d17%0a"})
            for round_no, guests in enumerate(((pc, a, b), (a, pc, b), (b, a, pc))):
                game = host.request("gcre", {"NAME": host.name, "MAXSIZE": 4})
                host.request("gset", {"SESS": "session", "PLATPARAMS": "platform"})
                names = [host.name]
                for guest in guests:
                    if not round_no:
                        guest.request("usea")
                        room = guest.until("+uss")
                    guest.request("ujoi", {"IDENT": room["I"]})
                    guest.request("gjoi", {"IDENT": game["IDENT"], "NAME": host.name})
                    names.append(guest.name)
                    # Consume the normal join reply before the final room refresh.
                    if not guest.xbox:
                        guest.until("+mgm")
                        if not round_no:
                            continue
                    guest.until("+ust")
                    for name in names:
                        presence = guest.until("+usr")
                        self.assertEqual(presence["N" if guest.xbox else "NAME"], name)
                        member = guest.until("+usm")
                        self.assertEqual((member["N"], member["G"]), (name, game["IDENT"]))
                    self.assertEqual(guest.until("+mgm")["COUNT"], str(len(names)))

    def test_pc_rejoins_same_game(self):
        with running("crossplay", enable_u2=False, mw_crossplay_pc_host=True) as app, ExitStack() as stack:
            host, pc = Player(stack, app, "Pilot0", True), Player(stack, app, "Pilot1", False)
            host.request("ucre", {"NAME": "Race", "SIZE": 4, "PARAMS": "V%3d192641%0aP%3d1%0aE%3d17%0a"})
            game = host.request("gcre", {"NAME": host.name, "MAXSIZE": 4})
            host.request("gset", {"SESS": "session", "PLATPARAMS": "platform"})
            for attempt in range(2):
                pc.request("usea")
                room = pc.until("+uss")
                pc.request("ujoi", {"IDENT": room["I"]})
                pc.request("gjoi", {"IDENT": game["IDENT"], "NAME": host.name})
                pc.until("+mgm")
                if not attempt:
                    pc.request("glea")
                    pc.request("ulea")
            pc.until("+ust")
            for name in (host.name, pc.name):
                self.assertEqual(pc.until("+usr")["NAME"], name)
                self.assertEqual(pc.until("+usm")["N"], name)
            self.assertEqual(pc.until("+mgm")["COUNT"], "2")

    def test_departure_is_not_a_named_member(self):
        with running("crossplay", enable_u2=False, mw_crossplay_pc_host=True) as app, ExitStack() as stack:
            host, pc, a, b = [Player(stack, app, f"Pilot{i}", i != 1) for i in range(4)]
            host.request("ucre", {"NAME": "Race", "SIZE": 4, "PARAMS": "V%3d192641%0aP%3d1%0aE%3d17%0a"})
            game = host.request("gcre", {"NAME": host.name, "MAXSIZE": 4})
            host.request("gset", {"SESS": "session", "PLATPARAMS": "platform"})
            for guest in (pc, a, b):
                guest.request("usea")
                room = guest.until("+uss")
                guest.request("ujoi", {"IDENT": room["I"]})
                guest.request("gjoi", {"IDENT": game["IDENT"], "NAME": host.name})

            def next_row(player):
                # Player.until assumes all +usm rows include N. Read the wire directly.
                while not player.pending:
                    data = player.lobby.recv(timeout=3)
                    player.pending.extend(player.decoder.feed(data[1:]))
                return player.pending.popleft()
            for guest in (a, b):
                while True:
                    frame = next_row(guest)
                    if frame.command == "+mgm" and frame.fields().get("COUNT") == "4":
                        break
            pc.request("glea")
            pc.request("ulea")
            for guest in (a, b):
                for _ in range(30):
                    frame = next_row(guest)
                    if frame.command == "+ust" and frame.fields().get("C") == "3":
                        break
                row = next_row(guest)
                self.assertEqual(row.command, "+usm")
                self.assertEqual(set(row.fields()), {"I", "S"})
                game_row = next_row(guest).fields()
                self.assertEqual({game_row[f"OPPO{i}"] for i in range(3)}, {host.name, a.name, b.name})
