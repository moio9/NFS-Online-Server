"""MW ping measurement and the PC room and presence views."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from classic.app import ClassicOnlineApplication
from classic.lobby.models import ClassicPreloginContext, ClassicUserset
from classic.lobby.mw_control_bridge import MWControlProjection
from classic.lobby.mw_ping import MWLobbyPing
from classic.lobby.usersets import ClassicUsersetMixin
from classic.protocols.auth import ClassicAuthContext
from classic.protocols.control import ClassicControlContext, ClassicControlService
from classic.protocols.frame import ClassicEAFrame
from classic.protocols.runtime import ClassicGameRuntime
from classic.protocols.stream import ClassicEAStreamDecoder
from classic.tests import test_combined_runtime


class PingTests(unittest.TestCase):
    def setUp(self):
        clock = patch("classic.lobby.mw_ping.monotonic", return_value=100.0)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        self.ping = MWLobbyPing(20)

    def test_probe_deadline_tracks_join_sync_and_not_other_traffic(self):
        self.assertFalse(self.ping.due(100.5, 100.0))
        self.assertTrue(self.ping.due(101.0, 100.0))
        self.now.return_value = 101
        self.ping.sent("A")
        self.assertFalse(self.ping.due(120.9, 100.0))
        self.assertTrue(self.ping.due(121.0, 100.0))
        self.now.return_value = 121
        self.ping.sent("B")
        self.assertFalse(self.ping.due(121.1, 100.0))

    def test_only_matching_reply_once_per_connection(self):
        other = MWLobbyPing(20)
        self.ping.received("A")
        self.ping.sent("A")
        other.sent("A")
        self.now.return_value += 0.073
        self.ping.received("")
        self.ping.received("B")
        self.assertEqual(self.ping.milliseconds, -1)
        self.ping.received("A")
        self.now.return_value += 0.1
        self.ping.received("A")
        self.assertEqual(self.ping.milliseconds, 73)
        self.assertEqual(other.milliseconds, -1)
        other.received("A")
        self.assertEqual(other.milliseconds, 173)

    def test_ambiguous_stale_and_replaced_probes(self):
        self.ping.sent("A")
        self.ping.sent("A")
        self.ping.received("A")
        self.assertEqual(self.ping.milliseconds, -1)
        self.ping.sent("B")
        self.ping.sent("C")
        self.ping.received("B")
        self.assertEqual(self.ping.milliseconds, -1)
        self.now.return_value += 20
        self.ping.received("C")
        self.assertEqual(self.ping.milliseconds, -1)
        self.ping.sent("D")
        self.ping.received("D")
        self.assertEqual(self.ping.milliseconds, 1)
        self.now.return_value += 40
        self.assertEqual(self.ping.milliseconds, -1)

    def test_room_refresh_preserves_unknown_versions_case_and_event_bytes(self):
        owner = ClassicPreloginContext(ClassicAuthContext("host"), mw_ping=self.ping)
        prefix = "V%3D192359%0AP%3d"
        tail = "%0aE%3d17%0aCUSTOM%3dP%253d1"
        lobby = ClassicUsersetMixin()
        self.ping.sent("A")
        self.now.return_value += 0.064
        self.ping.received("A")
        for value in ("", "-1", "425"):
            room = ClassicUserset(1, 2, "Host", "Room", params=prefix + value + tail)
            self.assertEqual(lobby._mw_room_params(room, owner), prefix + "64" + tail)
            self.assertEqual(room.params, prefix + value + tail)
        for raw in ("V%3d192641%0aP%3d1%0a", prefix + "foo" + tail, prefix + "8"):
            room = ClassicUserset(1, 2, "Host", "Room", params=raw)
            self.assertEqual(lobby._mw_room_params(room, owner), raw)

    def test_control_projection_tracks_disconnect(self):
        control = object.__new__(ClassicControlService)
        ctx = ClassicControlContext("callback", "192.0.2.1")
        frame = ClassicEAFrame.from_fields("AUXI", {"CALLPING": 9999})
        projection = MWControlProjection(2, 1, "Driver", "", "", ctx.client_ip, self.ping)

        def reported():
            reply = control._dispatch_mw_auxiliary_callback(frame, ctx, frame.fields())
            return ClassicEAFrame.decode_one(reply.frames[1])[0].fields()["PING"]

        with patch("classic.protocols.control.resolve_mw_control_projection") as resolve:
            resolve.return_value = projection
            self.assertEqual(reported(), "-1")
            self.ping.sent("A")
            self.now.return_value += 0.043
            self.ping.received("A")
            self.assertEqual(reported(), "43")
            self.ping.close()
            self.assertEqual(reported(), "-1")
            resolve.return_value = None
            self.assertEqual(reported(), "-1")


class SocketTests(unittest.TestCase):
    def test_slow_login_does_not_consume_the_idle_heartbeat_interval(self):
        runtime = Mock(connection_timeout=0.1, max_frame_size=8192)
        conn = Mock()
        stop = Mock()
        stop.is_set.return_value = False
        with patch("classic.protocols.runtime.time") as clock:
            clock.monotonic.return_value = 0.0

            def login(packet):
                clock.monotonic.return_value = 2.0
                return [b"reply"], False

            def reads():
                yield ClassicEAFrame.from_fields("auth", {}).encode()
                conn.sendall.assert_called_once_with(b"reply")
                clock.monotonic.return_value = 3.1
                yield TimeoutError()
                yield b""

            conn.recv.side_effect = reads()
            reason = ClassicGameRuntime._recv_loop(
                runtime, conn, stop, service_name="lobby", on_packet=login,
                idle_timeout=None, heartbeat_interval=1.0,
                heartbeat_ready=lambda: True, heartbeat_wire=b"heartbeat",
            )
            self.assertEqual(reason, "peer-eof")
            self.assertEqual([call.args[0] for call in conn.sendall.call_args_list],
                             [b"reply", b"heartbeat"])

    def test_lobby_echo_drives_host_presence_and_search(self):
        client = test_combined_runtime.CombinedRuntimeTests()
        with TemporaryDirectory() as tmp:
            settings = replace(client._settings(Path(tmp)), connection_timeout=0.05)
            app = ClassicOnlineApplication(settings)
            for name in ("Driver", "Guest"):
                app.credentials.create_account(name, "secret", persona=name)
            app.start()
            try:
                endpoint = app.mw.bootstrap_listener.bound_endpoint
                with client._login(endpoint, "Driver", "Driver", "secret")[0] as host:
                    decoder = ClassicEAStreamDecoder()
                    probe, = client._recv_classic(host, decoder)
                    self.assertEqual(probe.command, "~png")
                    client._send(host, "~png", {"REF": "wrong", "TIME": 9999})
                    client._send(host, "onln", {"PERS": "Driver"})
                    self.assertEqual(client._recv_classic(host, decoder)[0].fields()["P"], "-1")
                    time.sleep(0.035)
                    client._send(host, "~png", {"REF": probe.fields()["REF"], "TIME": 9999})
                    client._send(host, "ucre", {
                        "NAME": "026.Driver", "SIZE": 4,
                        "PARAMS": "V%3d192359%0aP%3d-1%0aE%3d17%0a",
                    })
                    created, who, update, _ = client._recv_classic(host, decoder, 4)
                    measured = int(who.fields()["P"])
                    self.assertGreaterEqual(measured, 34)
                    self.assertLess(measured, 3000)
                    params = f"V%3d192359%0aP%3d{measured}%0aE%3d17%0a"
                    self.assertEqual(created.fields()["P"], params)
                    self.assertEqual(update.fields()["P"], params)
                    client._send(host, "gcre", {"NAME": "Driver", "MAXSIZE": 4})
                    _, _, game = client._recv_classic(host, decoder, 3)
                    self.assertEqual(game.command, "gcre")
                    with client._login(endpoint, "Guest", "Guest", "secret")[0] as guest:
                        view = ClassicEAStreamDecoder()
                        client._send(guest, "usea")
                        search, listing = client._recv_classic(guest, view, 2)
                        self.assertEqual(search.fields()["COUNT"], "1")
                        self.assertEqual(listing.command, "+uss")
                        self.assertEqual(listing.fields()["P"], params)
                        client._send(guest, "onln", {"PERS": "Driver"})
                        self.assertEqual(client._recv_classic(guest, view)[0].fields()["P"], str(measured))
                        client._send(guest, "onln", {"PERS": "Guest"})
                        self.assertEqual(client._recv_classic(guest, view)[0].fields()["P"], "-1")
            finally:
                app.stop()
