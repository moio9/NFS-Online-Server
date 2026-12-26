"""One SQLite snapshot per ranking request, plus safety across failed batches."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from carbon.accounts.identity import IdentityStore
from carbon.fesl.frame import FESLFrame, packetize_frame
from carbon.fesl.service import CarbonEndpoints, CarbonFESLService, FESLConnection
from carbon.progression import CarbonProgressionStore


class RankingBatchTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = CarbonProgressionStore(Path(tmp.name) / "progression.sqlite3")
        self.addCleanup(self.store.close)
        identities = IdentityStore()
        self.driver, _ = identities.login("LabDriver")
        self.store.bind_identity(self.driver)
        self.ctx = FESLConnection(identity=self.driver)
        self.service = CarbonFESLService(
            CarbonEndpoints("127.0.0.1", 13505, "127.0.0.1", 18215),
            identities, progression=self.store,
        )
        self.sql = self.store._sqlite

    def request(self, fields, txn=1):
        frame = FESLFrame.from_fields("rank", fields, transaction=0x80000000 + txn)
        replies = []
        for part in packetize_frame(frame, fragment_size=48):
            replies.extend(self.service.dispatch(part, self.ctx))
        return replies

    def update(self):
        fields = {"TXN": "UpdateStats", "u.[]": "1", "u.0.o": str(self.driver.profile_id),
                  "u.0.s.[]": "4"}
        for i, (key, value) in enumerate((("Metric", 5), ("Metric", 2),
                                           ("Moderator", 1), ("Virus1", 1))):
            fields.update({f"u.0.s.{i}.k": key, f"u.0.s.{i}.ut": "3",
                           f"u.0.s.{i}.v": str(value)})
        return fields

    def test_update_once_and_preserve_protected_stats(self):
        with patch.object(self.sql, "read", wraps=self.sql.read) as rd, \
                patch.object(self.sql, "write", wraps=self.sql.write) as wr:
            reply, = self.request(self.update())
            self.assertEqual(reply.fields, {"TXN": "UpdateStats"})
            self.assertEqual(reply.transaction, 0x80000001)
            self.assertEqual(self.request(self.update()), [])
            self.assertEqual((rd.call_count, wr.call_count), (1, 1))
        value = lambda key: self.store.stat_for_profile(self.driver.profile_id, key)
        self.assertEqual([value(k) for k in ("Metric","Moderator","Virus1")], [7,0,0])

    def test_single_read_for_each_stats_request(self):
        self.request(self.update())
        for i, name in enumerate(("GetStats","GetRankedStats","GetStatsForOwners",
                                  "GetRankedStatsForOwners"), 2):
            with self.subTest(operation=name), patch.object(self.sql, "read", wraps=self.sql.read) as rd:
                reply, = self.request({"TXN": name, "keys.[]": "2", "keys.0": "Metric",
                                       "keys.1": "Skill_Level", "owners.[]": "1",
                                       "owners.0.ownerId": str(self.driver.profile_id)}, i)
                self.assertIn("7.0000", reply.fields.values())
                self.assertEqual(rd.call_count, 1)

    def test_no_partial_write_when_second_stat_fails(self):
        original = self.store.apply_rank_update
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("test rollback")
            return original(*args, **kwargs)
        with patch.object(self.store, "apply_rank_update", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "test rollback"):
                self.request(self.update())
        self.assertEqual(self.store.stat_for_profile(self.driver.profile_id, "Metric"), 0)
        self.request(self.update(), 2)
        self.assertEqual(self.store.stat_for_profile(self.driver.profile_id, "Metric"), 7)
