"""PlayNow search across the two observed Carbon builds."""
import unittest

from carbon.accounts.identity import ClientPlatform, IdentityStore
from carbon.core.config import Endpoint
from carbon.fesl.frame import FESLFrame
from carbon.fesl.service import CarbonEndpoints, CarbonFESLService, FESLConnection
from carbon.gamemanager.race_session import decode_session_attributes, session_attributes
from carbon.tests.test_carbon_matchmaking import find_fields, reset_fields
from carbon.theater.directory import CarbonGameDirectory
from carbon.theater.service import CarbonTheaterService, TheaterConnection

PC = "298_prod_server+22012b18"
XBOX = "295_prod_server+22012b18"


class CrossplaySearchTests(unittest.TestCase):
    def setUp(self):
        self.ids = IdentityStore()
        self.games = CarbonGameDirectory(Endpoint("127.0.0.1", 19118))
        self.pc = self.ids.login("LocalPC", client_platform=ClientPlatform.PC)[0]
        self.xbox = self.ids.login("LocalXbox", client_platform=ClientPlatform.XBOX360)[0]
        self.fesl = CarbonFESLService(
            CarbonEndpoints("127.0.0.1", 13505, "127.0.0.1", 18215),
            self.ids, self.games,
        )
        self.theater = CarbonTheaterService(self.ids, self.games)

    def play(self, identity, fields):
        partition = "/XBL2/NFS-2007" if identity is self.xbox else "/eagames/NFS-2007"
        frame = FESLFrame.from_fields(
            "pnow", {**fields, "partition.partition": partition}, transaction=0x80000019,
        )
        start, status = self.fesl.dispatch(frame, FESLConnection(identity=identity))
        self.assertEqual(start.fields["id.partition"], partition)
        self.assertEqual(status.fields["id.partition"], partition)
        return status.fields

    def enter(self, identity, gid):
        conn = TheaterConnection(identity=identity)
        def send(command):
            return self.theater.dispatch(FESLFrame.from_fields(
                command, {"GID": gid, "TID": "1", "LID": "257"}), conn)
        self.assertEqual(send("GDAT")[0].fields["GID"], gid)
        entry = next(r for r in send("EGAM") if r.command == "EGEG")
        return entry.fields["TICKET"]

    def allocate(self, host, version, kind="1", state="1"):
        fields = reset_fields(kind)
        fields["players.0.props.{filter-version}"] = version
        fields["players.0.props.{filter-matchmaking_state}"] = state
        gid = self.play(host, fields)["props.{games}.0.gid"]
        return self.games.get(gid), self.enter(host, gid)

    def check_pair(self, host, guest, host_version, guest_version, kind):
        game, first = self.allocate(host, host_version, kind)
        search = find_fields(kind + "|2", version=guest_version)
        search["players.0.props.{fitThreshold}"] = "0:5400"
        status = self.play(guest, search)
        self.assertEqual(status["props.{resultType}"], "JOIN")
        self.assertEqual(status["props.{games}.0.gid"], game.gid)
        second = self.enter(guest, game.gid)
        self.assertNotEqual(first, second)
        self.assertEqual(set(game.participants), {host.user_id, guest.user_id})
        self.assertEqual(game.row()["B-U-version"], host_version)
        self.assertEqual(len(self.games.list()), 1)

    def test_room_defaults_and_explicit_values_reach_invites_and_race(self):
        for props, version, location in (
            ({}, PC, "WH-EU"),
            ({"B-U-version": XBOX, "B-U-location": "WH-US"}, XBOX, "WH-US"),
        ):
            with self.subTest(version=version):
                room = self.games.create(self.pc, props)
                self.assertEqual(room.row()["B-U-version"], version)
                for fields in (room.invite_fields(), decode_session_attributes(session_attributes(props))):
                    self.assertEqual(fields["version"], version)
                    self.assertEqual(fields["location"], location)

    def test_pc_host_unranked(self):
        self.check_pair(self.pc, self.xbox, PC, XBOX, "1")

    def test_xbox_host_unranked(self):
        self.check_pair(self.xbox, self.pc, XBOX, PC, "1")

    def test_pc_host_ranked(self):
        self.check_pair(self.pc, self.xbox, PC, XBOX, "0")

    def test_xbox_host_ranked(self):
        self.check_pair(self.xbox, self.pc, XBOX, PC, "0")

    def test_no_general_version_wildcard(self):
        self.allocate(self.pc, PC)
        for version in ("295", "295_prod_server+22012b19", "296_prod_server+22012b18",
                        "295_dev_server+22012b18", "298_prod_server+22012b19"):
            with self.subTest(version=version):
                self.assertIsNone(self.games.resolve_play_now(
                    self.xbox, find_fields("1|2", version=version)))
        self.assertEqual(len(self.games.list()), 1)

    def test_closed_room_stays_hidden(self):
        self.allocate(self.pc, PC, state="0")
        self.assertIsNone(self.games.resolve_play_now(self.xbox, find_fields("1|2", version=XBOX)))

    def test_type_lock_and_threshold_still_apply(self):
        game, _ = self.allocate(self.xbox, XBOX)
        self.assertIsNone(self.games.resolve_play_now(self.pc, find_fields("0|2", version=PC)))
        strict = find_fields("1|2", version=PC)
        strict["players.0.props.{fitThreshold}"] = "0:10000"
        strict["players.0.props.{pref-help_type}"] = "0"
        self.assertIsNone(self.games.resolve_play_now(self.pc, strict))
        game.quick_join_locked = True
        self.assertIsNone(self.games.resolve_play_now(self.pc, find_fields("1|2", version=PC)))

    def test_coop_keeps_version_filter(self):
        self.games.challenge_quick_join_before_ready = True
        self.allocate(self.xbox, XBOX, kind="2", state="0")
        self.assertIsNone(self.games.resolve_play_now(self.pc, find_fields("1|2", version=PC)))
