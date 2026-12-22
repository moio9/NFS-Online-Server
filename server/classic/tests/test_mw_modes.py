"""Start real Classic listeners on loopback with temporary accounts and rooms."""
from contextlib import contextmanager
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest

from common.config import ConfigurationError, load_configuration
from classic.app import ClassicOnlineApplication
from classic.protocols.frame import ClassicEAFrame as Frame
from classic.protocols.password import make_password_token
from classic.protocols.stream import ClassicEAStreamDecoder
from classic.tests import test_combined_runtime


class ModeTests(unittest.TestCase):
    def test_binary7_session_bytes_are_not_text_whitespace(self):
        for byte in (0x85, 0xA0):
            nonce = bytes([byte]) + b"\x80" * 9
            frame = Frame("gset", b"PLATPARAMS=" + nonce + b"\n\0")
            self.assertEqual(frame.fields()["PLATPARAMS"].encode("latin1"), nonce)

    def test_config_compatibility_and_validation(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "server.toml"
            path.write_text("[most_wanted]\n")
            self.assertEqual(load_configuration(path)["mw"]["MODE"], "pc")
            self.assertEqual(load_configuration(path)["mw"]["CROSSPLAY_PC_HOST"], "0")
            path.write_text('[most_wanted]\nMODE = "Both"\n')
            self.assertEqual(load_configuration(path)["mw"]["MODE"], "both")
            for setting in ('MODE = "typo"', 'XBOX_WS_PORT = 65536', 'CROSSPLAY_PC_HOST = "bad"'):
                path.write_text("[most_wanted]\n" + setting + "\n")
                with self.assertRaises(ConfigurationError):
                    load_configuration(path)

    def test_pc_and_u2_only_have_no_xbox_services(self):
        for mode, mw in (("pc", True), ("crossplay", False)):
            with self.subTest(mode=mode, mw=mw), running(mode, enable_mw=mw, enable_u2=True) as app:
                self.assertIsNone(app.xbox)
                self.assertIsNone(app.xbox_gateway)
                self.assertIsNone(app.mixed)
                self.assertGreater(app.u2.lobby_listener.bound_endpoint.port, 0)
                self.assertEqual(bool(app.mw.lobby_listener.bound_endpoint.port), mw)


@contextmanager
def running(mode, **overrides):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        settings = replace(
            test_combined_runtime.CombinedRuntimeTests._settings(root),
            account_db_path=str(root / "accounts.sqlite3"), account_files_path=str(root / "users"),
            mw_mode=mode, mw_xbox_ws_port=0, **overrides,
        )
        app = ClassicOnlineApplication(settings)
        app.runtime_status.path = root / "status.json"
        app.web_social_events = None
        for name in ("Host", "Guest"):
            app.credentials.create_account(name, "secret", persona=name)
        app.start()
        try:
            yield app
        finally:
            app.stop()


@unittest.skipUnless(find_spec("websockets"), "Install requirements-xbox.txt to test the gateway")
class GatewayTests(unittest.TestCase):
    def test_xbox_only_native_routes_and_shutdown(self):
        from websockets.sync.client import connect
        from websockets.exceptions import ConnectionClosed, InvalidStatus

        with running("xbox", enable_u2=False) as app:
            self.assertEqual(app.mw.lobby_listener.bound_endpoint.port, 0)
            self.assertEqual(app.mw.bootstrap_listener.bound_endpoint.port, 0)
            self.assertIsNone(app.mixed)
            port = app.xbox_gateway.port
            base = f"ws://127.0.0.1:{port}/api/carbon-transport/mw-"
            with connect(base + "directory") as sock:
                sock.send(Frame.from_fields("@dir", {"PROD": "nfs-xbox-2006"}).encode())
                reply, _ = Frame.decode_one(sock.recv(timeout=3))
                self.assertTrue(reply.fields()["MASK"])
            with connect(base + "unknown") as sock:
                with self.assertRaises(ConnectionClosed):
                    sock.recv(timeout=3)
            with self.assertRaises(InvalidStatus) as denied:
                connect(base + "directory", origin="https://invalid.example")
            self.assertEqual(denied.exception.response.status_code, 403)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()

    def test_busy_gateway_unwinds_both_lobbies(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                settings = replace(
                    test_combined_runtime.CombinedRuntimeTests._settings(root),
                    account_db_path=str(root / "db"), account_files_path=str(root / "users"),
                    mw_mode="crossplay", mw_xbox_ws_port=busy.getsockname()[1],
                    enable_u2=False,
                )
                app = ClassicOnlineApplication(settings)
                app.runtime_status.path = root / "status.json"
                app.web_social_events = None
                with self.assertRaises(OSError):
                    app.start()
                self.assertEqual(app.mw.lobby_listener.bound_endpoint.port, 0)
                # Reuse the same native TCP and UDP endpoints after rollback.
                with running("crossplay", enable_u2=False) as fresh:
                    self.assertGreater(fresh.xbox_gateway.port, 0)

    @contextmanager
    def xbox_client(self, app, name):
        from websockets.sync.client import connect

        base = f"ws://127.0.0.1:{app.xbox_gateway.port}/api/carbon-transport/mw-"
        with connect(base + "xbox-dir") as directory:
            directory.send(b"T" + Frame.from_fields("@dir", {"PROD": "nfs-xbox-2006"}).encode())
            reply, _ = Frame.decode_one(directory.recv(timeout=3)[1:])
            mask = reply.fields()["MASK"]
        with connect(base + "xbox-lobby") as sock:
            decoder = ClassicEAStreamDecoder()
            pending = []

            def exchange(command=None, fields=(), count=1):
                if command:
                    sock.send(b"T" + Frame.from_fields(command, fields).encode())
                while len(pending) < count:
                    data = sock.recv(timeout=3)
                    self.assertEqual(data[:1], b"T")
                    for packet in decoder.feed(data[1:]):
                        if packet.command == "~png":
                            sock.send(b"T" + packet.encode())
                        else:
                            pending.append(packet)
                frames = pending[:count]
                del pending[:count]
                if command:
                    self.assertEqual(frames[-1 if command == "gcre" else 0].command, command)
                return frames

            exchange("addr", {"ADDR": "127.0.0.11", "PORT": 3658})
            exchange("auth", {"GTAG": name, "NAME": name,
                              "PASS": make_password_token("secret", mask)})
            exchange("pers", {"GTAG": name})
            yield exchange, sock

    def test_room_visibility(self):
        for mode in ("both", "crossplay"):
            with self.subTest(mode=mode), running(mode, enable_u2=False) as app:
                with self.xbox_client(app, "Host") as (exchange, _):
                    exchange("ucre", {"NAME": "082.Host", "SIZE": 2,
                                      "PARAMS": "V%3d192641%0aP%3d1%0aE%3d17%0a"}, 3)
                    exchange("gcre", {"NAME": "Host", "MAXSIZE": 2}, 3)
                    status = app._runtime_status_snapshot()["games"]["most_wanted"]
                    self.assertEqual(status["mode"], mode)
                    self.assertEqual(len(status["rooms"]), 1)
                    self.assertEqual(app.mw.sessions is app.xbox.sessions, mode == "crossplay")
                    pc = test_combined_runtime.CombinedRuntimeTests()
                    with pc._login(app.mw.bootstrap_listener.bound_endpoint, "Guest", "Guest", "secret")[0] as guest:
                        pc._send(guest, "usea")
                        view = ClassicEAStreamDecoder()
                        search, = pc._recv_classic(guest, view)
                        self.assertEqual(search.fields()["COUNT"], "1" if mode == "crossplay" else "0")
                        if mode == "crossplay":
                            room, = pc._recv_classic(guest, view)
                            self.assertEqual(room.fields()["N"], "082.Host")
                            self.assertTrue(room.fields()["P"].startswith("V%3d192359%0a"))

    def test_crossplay_xbox_pair(self):
        with (running("crossplay", enable_u2=False) as app,
              self.xbox_client(app, "Host") as (host, a),
              self.xbox_client(app, "Guest") as (guest, b)):
            params = "V%3d192641%0aP%3d1%0aE%3d17%0a"
            host("ucre", {"NAME": "082.Host", "PARAMS": params}, 3)
            host("gcre", {"NAME": "Host", "PASS": "race"}, 3)
            host("gset", {"SESS": "session", "PLATPARAMS": "platform"})
            search, listing = guest("usea", count=2)
            self.assertEqual(search.fields()["COUNT"], "1")
            self.assertEqual(listing.fields()["P"], params)
            _, owner, owner_row, local, local_row = guest("ujoi", {"IDENT": listing.fields()["I"]}, 5)
            self.assertEqual([f.command for f in (owner, owner_row, local, local_row)],
                             ["+usr", "+usm", "+usr", "+usm"])
            self.assertEqual(owner_row.fields()["N"], "Host")
            self.assertEqual(local_row.fields()["N"], "Guest")
            member, _ = host(count=2)
            for record in (owner, member):
                self.assertEqual(record.fields()["A"], "127.0.0.16")
                self.assertTrue(record.fields()["MA"].startswith("$000900007f000010^"))
            self.assertEqual(local.fields()["A"], "127.0.0.11")
            rejected, = guest("gjoi", {"PASS": "wrong"})
            self.assertFalse(rejected.fields().get("IDENT"))
            b.send(b"Rbefore")
            with self.assertRaises(TimeoutError):
                a.recv(timeout=0.15)

            joined, who = guest("gjoi", {"PASS": "race"}, 2)
            def check_roster():
                rows = guest(count=6)
                self.assertEqual([f.command for f in rows],
                                 ["+ust", "+usr", "+usm", "+usr", "+usm", "+mgm"])
                self.assertEqual([rows[i].fields()["N"] for i in (2, 4)], ["Host", "Guest"])
                self.assertEqual(rows[-1].fields()["COUNT"], "2")

            check_roster()
            updated, _, _, _ = host(count=4)
            self.assertEqual(who.fields()["G"], joined.fields()["IDENT"])

            def check_game(frame, local_slot):
                fields = frame.fields()
                self.assertEqual(fields["SESS"], "session")
                self.assertEqual(fields["PLATPARAMS"], "platform")
                self.assertEqual(fields[f"ADDR{local_slot}"], "127.0.0.11")
                self.assertEqual(fields[f"ADDR{1-local_slot}"], "127.0.0.16")
                self.assertTrue(fields[f"MADDR{1-local_slot}"].startswith("$000900007f000010^"))

            check_game(joined, 1)
            check_game(updated, 0)
            for exchange, name in ((host, "Guest"), (guest, "Host")):
                online, = exchange("onln", {"PERS": name})
                self.assertEqual(online.fields()["A"], "127.0.0.16")
                self.assertTrue(online.fields()["MA"].startswith("$000900007f000010^"))
            _, own, _ = guest("auxi", {"TEXT": "LT=0"}, 3)
            remote, _ = host(count=2)
            self.assertEqual(own.fields()["A"], "127.0.0.11")
            self.assertEqual(remote.fields()["A"], "127.0.0.16")
            for sender, receiver, seq in ((b, a, 1), (a, b, 2)):
                wire = b"R" + seq.to_bytes(4, "big") + bytes.fromhex("01020304")
                sender.send(wire)
                self.assertEqual(receiver.recv(timeout=3), wire)

            new_params = params.replace("17", "23")
            host("uadm", {"PARAMS": new_params}, 2)
            change, = guest()
            self.assertEqual(change.fields()["P"], new_params)
            start = host("gsta", count=6)[-1]
            other = guest(count=5)[-1]
            self.assertEqual((start.command, other.command), ("+ses", "+ses"))
            check_game(start, 0)
            check_game(other, 1)
            data = b"R" + bytes.fromhex("00000100000000ff10010100b9")
            a.send(data)
            self.assertEqual(b.recv(timeout=3), data)
            self.assertFalse(app.mixed.routes)

            # The userset survives the start of a new game. No race traffic
            # may reach a departed player or a guest awaiting readmission.
            replacement = host("gcre", {"NAME": "Host", "PASS": "again"}, 3)[-1]
            self.assertNotEqual(replacement.fields()["IDENT"], joined.fields()["IDENT"])
            self.assertEqual([x.command for x in guest(count=2)], ["+ust", "+usm"])
            b.send(data)
            with self.assertRaises(TimeoutError):
                a.recv(timeout=0.15)
            host("gset", {"SESS": "new-session", "PLATPARAMS": "new-platform"})
            guest("ujoi", {"IDENT": listing.fields()["I"]}, 5)
            host(count=2)
            fresh = guest("gjoi", {"PASS": "again"}, 2)[0]
            check_roster()
            host(count=4)
            self.assertEqual(fresh.fields()["SESS"], "new-session")
            self.assertEqual(fresh.fields()["IDENT"], replacement.fields()["IDENT"])
            self.assertEqual(host("gsta", count=6)[-1].command, "+ses")
            self.assertEqual(guest(count=5)[-1].command, "+ses")
            b.send(data)
            self.assertEqual(a.recv(timeout=3), data)
            guest("glea")
            host(count=2)
            a.send(data)
            with self.assertRaises(TimeoutError):
                b.recv(timeout=0.15)

    def test_xbox_cannot_join_pc_room_by_identifier(self):
        pc = test_combined_runtime.CombinedRuntimeTests()
        with (running("crossplay", enable_u2=False) as app,
              pc._login(app.mw.bootstrap_listener.bound_endpoint, "Host", "Host", "secret")[0] as host,
              self.xbox_client(app, "Guest") as (guest, _)):
            decoder = ClassicEAStreamDecoder()
            pc._send(host, "ucre", {"NAME": "026.Host", "SIZE": 2})
            room = pc._recv_classic(host, decoder, 4)[0]
            pc._send(host, "gcre", {"NAME": "Host", "MAXSIZE": 2})
            pc._recv_classic(host, decoder, 3)
            self.assertEqual(guest("usea")[0].fields()["COUNT"], "0")
            for fields in ({"IDENT": room.fields()["I"]}, {"NAME": "026.Host"}):
                self.assertEqual(guest("ujoi", fields)[0].fields()["IDENT"], "0")
            self.assertFalse(guest("gjoi", {"NAME": "Host"})[0].fields().get("IDENT"))

    def test_crossplay_pc_host(self):
        import struct
        pc = test_combined_runtime.CombinedRuntimeTests()
        with (running("crossplay", enable_u2=False, mw_crossplay_pc_host=True) as app,
              pc._login(app.mw.bootstrap_listener.bound_endpoint, "Host", "Host", "secret")[0] as host,
              self.xbox_client(app, "Guest") as (guest, tunnel),
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp):
            decoder = ClassicEAStreamDecoder()

            def receive(*commands):
                frames = pc._recv_classic(host, decoder, len(commands))
                self.assertEqual(tuple(f.command for f in frames), commands)
                return frames

            params = "V%3d192359%0aP%3d-1%0aE%3d17%0aL%3d3%0aM%3d2%0a"
            pc._send(host, "ucre", {"NAME": "026.Host", "SIZE": 4, "PARAMS": params})
            receive("ucre", "+who", "+ust", "+usm")
            pc._send(host, "gcre", {"NAME": "Host", "MAXSIZE": 4, "PASS": "race"})
            created = receive("+who", "+usm", "gcre")[-1]
            self.assertNotIn("SESS", created.fields())
            search, listing = guest("usea", count=2)
            self.assertEqual(search.fields()["COUNT"], "1")
            self.assertEqual(listing.fields()["P"], params.replace("192359", "192641").replace("-1", "1"))
            self.assertEqual(listing.fields()["S"], "2")
            self.assertFalse(guest("gjoi", {"NAME": "Host", "PASS": "race"})[0].fields())
            guest("ujoi", {"IDENT": listing.fields()["I"]}, 5)
            self.assertFalse(guest("gjoi", {"PASS": "bad"})[0].fields())
            self.assertFalse(app.mixed.routes)
            joined, who = guest("gjoi", {"PASS": "race"}, 2)
            fields = joined.fields()
            self.assertEqual(fields["ADDR0"], "127.0.0.16")
            self.assertEqual(fields["ADDR1"], "127.0.0.11")
            self.assertEqual(fields["SELF"], "Guest")
            self.assertEqual(who.fields()["G"], fields["IDENT"])
            self.assertEqual(len(fields["SESS"]), 72)
            self.assertEqual(len(fields["PLATPARAMS"]), 10)
            self.assertTrue(fields["SESS"].startswith("$"))
            from classic.mw_mix.address import local_address
            xnaddr = local_address("127.0.0.16").data.split(b"^")[1]
            self.assertEqual(fields["SESS"][1:43].encode("latin1"), xnaddr)
            self.assertEqual(fields["SYSFLAGS"], "262144")
            _, staged, _ = receive("+ust", "+usm", "~png")
            self.assertEqual(staged.fields()["G"], "0")
            pc._send(host, "onln", {"PERS": "Guest"})
            online, _, managed = receive("onln", "+usm", "+mgm")
            game = managed.fields()
            self.assertEqual(online.fields()["A"], game["ADDR1"])
            self.assertNotIn("SESS", game)
            route, = app.mixed.routes.values()
            self.assertFalse(app.mw.prelogin._race_is_ranked(route.game))
            # The Xbox guest doesn't supply a PC ready marker. The PC owner
            # reads its own CE vector from the room member published by Classic.
            for vector in ("3,1", "3,3"):
                aux = f"SCF%3d0%0aLT%3d0%0aCE%3d{vector}%0aV%3d20%0a"
                pc._send(host, "auxi", {"TEXT": aux})
                ack, _, own = receive("auxi", "+who", "+usm")
                self.assertEqual(ack.fields()["TEXT"], aux)
                self.assertEqual(own.fields()["X"], aux)
                self.assertEqual(own.fields()["G"], game["IDENT"])
                self.assertEqual([frame.command for frame in guest(count=2)], ["+usr", "+usm"])
                self.assertFalse(route.game.ready_participants)
            self.assertFalse(app.mw.sessions.join_game(route.game.game_id, 999, "race"))
            # A larger PC room must not admit a third player while paired.
            app.credentials.create_account("Extra", "secret", persona="Extra")
            with pc._login(app.mw.bootstrap_listener.bound_endpoint, "Extra", "Extra", "secret")[0] as third:
                other_view = ClassicEAStreamDecoder()
                pc._send(third, "usea")
                self.assertEqual(pc._recv_classic(third, other_view)[0].fields()["COUNT"], "0")
                pc._send(third, "ujoi", {"IDENT": listing.fields()["I"]})
                self.assertEqual(pc._recv_classic(third, other_view)[0].fields()["IDENT"], "0")
                pc._send(third, "gjoi", {"IDENT": game["IDENT"], "PASS": "race"})
                self.assertFalse(pc._recv_classic(third, other_view)[0].fields().get("IDENT"))
            relay = (game["RLYHOST"], int(game["RLYPORT"]))
            header = struct.pack("!H", 3658) + socket.inet_aton(game["ADDR1"])
            udp.bind(("127.0.0.1", 0))
            udp.settimeout(2)
            tunnel.send(b"R" + struct.pack(">II", 1, 123))
            udp.sendto(header + struct.pack("<II", 5, 456), relay)
            self.assertEqual(tunnel.recv(timeout=2)[:5], b"R" + struct.pack(">I", 5))
            self.assertEqual(udp.recvfrom(1024), (header + struct.pack("<II", 1, 456), relay))
            udp.sendto(header + struct.pack("<II", 2, 456), relay)
            self.assertEqual(tunnel.recv(timeout=2), b"R" + struct.pack(">II", 2, 123))
            pc._send(host, "uadm", {"PARAMS": params.replace("17", "23")})
            receive("uadm", "+who", "+ust", "+usm", "+mgm")
            refresh, = guest()
            self.assertEqual(refresh.fields()["P"], listing.fields()["P"].replace("17", "23"))
            pc._send(host, "mesg", {"ATTR": "EGT", "TEXT": "TIME%3d-1%0a"})
            receive("mesg", "+msg")
            self.assertEqual(guest()[0].fields()["F"], "EGT")
            pc._send(host, "gsta")
            start = receive("gsta", "+who", "+usm", "+usm", "+mgm", "+ses")[-1]
            other = guest(count=5)[-1]
            self.assertNotIn("SESS", start.fields())
            self.assertEqual(other.command, "+ses")
            self.assertEqual(other.fields()["SESS"], fields["SESS"])
            self.assertEqual(other.fields()["PLATPARAMS"], fields["PLATPARAMS"])
            tunnel.send(b"R" + struct.pack(">II", 257, 256) + b"race")
            self.assertEqual(udp.recvfrom(1024), (header + struct.pack("<II", 257, 256) + b"race", relay))

            # PC replaces the race inside the existing room, then rebinds UDP.
            pc._send(host, "gcre", {"NAME": "Host", "MAXSIZE": 4, "PASS": "again"})
            replacement = receive("+who", "+usm", "gcre")[-1]
            room, member = guest(count=2)
            self.assertEqual(room.fields()["P"], refresh.fields()["P"])
            self.assertEqual(member.fields()["G"], replacement.fields()["IDENT"])
            self.assertFalse(guest("gjoi", {"PASS": "race"})[0].fields())
            fresh, _ = guest("gjoi", {"PASS": "again"}, 2)
            self.assertNotEqual(fresh.fields()["SESS"], fields["SESS"])
            self.assertEqual(fresh.fields()["IDENT"], replacement.fields()["IDENT"])
            receive("+ust", "+usm", "~png")
            pc._send(host, "gset", {"MINSIZE": 2})
            promoted = receive("gset", "+usm", "+mgm")[-1]
            self.assertEqual(promoted.fields()["ADDR1"], game["ADDR1"])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as second:
                second.bind(("127.0.0.1", 0))
                second.settimeout(2)
                second.sendto(header + struct.pack("<II", 5, 789), relay)
                self.assertEqual(tunnel.recv(timeout=2)[:5], b"R" + struct.pack(">I", 5))
                tunnel.send(b"R" + struct.pack(">II", 1, 234))
                self.assertEqual(second.recvfrom(1024), (header + struct.pack("<II", 1, 789), relay))
                second.sendto(header + struct.pack("<II", 2, 789), relay)
                self.assertEqual(tunnel.recv(timeout=2), b"R" + struct.pack(">II", 2, 234))
                pc._send(host, "gsta")
                receive("gsta", "+who", "+usm", "+usm", "+mgm", "+ses")
                self.assertEqual(guest(count=5)[-1].fields()["SESS"], fresh.fields()["SESS"])
