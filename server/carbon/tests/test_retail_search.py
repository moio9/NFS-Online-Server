"""Empty PlayNow searches and the client's follow-up allocation.

PC reference: xan1242/NFSC_MasterServer, EXAMPLE PACKETS, commit f2342e36.
Xbox 295 uses the same fallback with a different partition and version.
"""
import unittest
from unittest.mock import patch

from common.config import CONFIG_DEFAULTS
from carbon.accounts.identity import IdentityStore
from carbon.core.config import Endpoint, ServerSettings
from carbon.fesl.frame import FESLFrame
from carbon.fesl.service import CarbonEndpoints, CarbonFESLService, FESLConnection
from carbon.tests.test_carbon_matchmaking import find_fields, reset_fields
from carbon.theater.directory import CarbonGameDirectory


def settings(values=None):
    with patch("carbon.core.config.load_service_values", return_value={"MESSENGER_IPC_SECRET": "offline-test-only", **(values or {})}):
        return ServerSettings.load("test.toml")


class RetailSearchTests(unittest.TestCase):
    def setUp(self):
        self.ids = IdentityStore()
        self.a = FESLConnection(identity=self.ids.login("Host")[0])
        self.b = FESLConnection(identity=self.ids.login("Guest")[0])
        self.games = CarbonGameDirectory(
            Endpoint("127.0.0.1", 19118),
            auto_create_on_empty_search=settings().carbon_play_now_auto_create,
        )
        self.service = CarbonFESLService(
            CarbonEndpoints("127.0.0.1", 13505, "127.0.0.1", 18215),
            self.ids, self.games,
        )

    def play(self, client, fields, txn, partition):
        frame = FESLFrame.from_fields(
            "pnow", {**fields, "partition.partition": partition}, transaction=txn,
        )
        start, status = self.service.dispatch(frame, client)
        self.assertEqual(start.transaction, txn)
        self.assertEqual(status.transaction, 0x80000000)
        self.assertEqual(start.fields["TXN"], "Start")
        self.assertEqual(status.fields["TXN"], "Status")
        self.assertEqual(status.fields["id.id"], start.fields["id.id"])
        self.assertEqual(status.fields["id.partition"], partition)
        self.assertEqual(status.fields["sessionState"], "COMPLETE")
        return status.fields

    def test_deployment_and_standalone_defaults_agree(self):
        self.assertEqual(CONFIG_DEFAULTS["carbon"]["PLAY_NOW_AUTO_CREATE"], "0")
        self.assertFalse(ServerSettings.__dataclass_fields__["carbon_play_now_auto_create"].default)
        self.assertFalse(settings().carbon_play_now_auto_create)
        self.assertTrue(settings({"CARBON_PLAY_NOW_AUTO_CREATE": "1"}).carbon_play_now_auto_create)

    def exercise(self, kind, version, partition):
        search = find_fields(kind + "|2", version=version)
        search["players.0.props.{fitThreshold}"] = "0:5400"
        miss = self.play(self.a, search, 0x80000019, partition)
        self.assertEqual(miss["props.{resultType}"], "NOSERVER")
        self.assertEqual(miss["props.{}"], "2")
        self.assertFalse(any("games" in key for key in miss))
        self.assertEqual(self.games.list(), [])
        create = reset_fields(kind)
        create["players.0.props.{filter-version}"] = version
        create["players.0.props.{fitThreshold}"] = "0:5500|5:5200|10:4900|15:4300|20:3100|25:1900|30:700|35:0"
        room = self.play(self.a, create, 0x8000001a, partition)
        self.assertNotEqual(room["id.id"], miss["id.id"])
        self.assertEqual(room["props.{resultType}"], "JOIN")
        gid = room["props.{games}.0.gid"]
        game = self.games.get(gid)
        self.assertFalse(game.auto_created)
        self.assertEqual(game.properties["B-U-game_type"], kind)
        self.assertEqual(game.properties["B-U-matchmaking_state"], "1")
        self.games.enter(gid, self.a.identity, internal_ip="127.0.0.1", internal_port=1042)
        hit = self.play(self.b, search, 0x80000011, partition)
        self.assertEqual(hit["props.{games}.0.gid"], gid)
        self.assertEqual(len(self.games.list()), 1)

    def test_ranked_pc(self):
        self.exercise("0", "298_prod_server+22012b18", "/eagames/NFS-2007")

    def test_unranked_xbox(self):
        self.exercise("1", "295_prod_server+22012b18", "/XBL2/NFS-2007")

    def test_unranked_setup_stays_closed_without_waiting_assist(self):
        fields = reset_fields("1", game_mode="ABSTAIN")
        fields["players.0.props.{filter-matchmaking_state}"] = "0"
        for key in fields:
            if "pref-race_type_" in key:
                fields[key] = "ABSTAIN"
        room = self.games.resolve_play_now(self.a.identity, fields).game
        self.assertEqual(room.properties["B-U-matchmaking_state"], "0")
        self.assertIsNone(self.games.resolve_play_now(self.b.identity, find_fields("1|2")))
        self.assertEqual(len(self.games.list()), 1)

    def test_empty_assist_search_never_allocates(self):
        self.assertIsNone(self.games.resolve_play_now(self.a.identity, find_fields("2")))
        self.assertEqual(self.games.list(), [])
