"""One-shot host StartLoading before the end of a shared countdown."""
import time
import unittest

from carbon.gamemanager.race_session import start_timer
from carbon.gamemanager.race_state import RacePhase, RoomAccess
from carbon.tests.test_carbon_race_flow import _finalized_flow, _logical_replies, _send

LOCK = bytes.fromhex("0000000014000130 0000000018000004")
LOAD = bytes.fromhex("000000000800000001")
GUEST_LOAD = bytes.fromhex("000000000800000002")
READY = bytes.fromhex("000000000f")
EXPIRED = bytes.fromhex("000000001c000000000002")


class PendingLoadingTests(unittest.TestCase):
    def send(self, body, guest=False):
        self.counter += 1
        return _send(self.s, self.f.guest_addr if guest else self.f.host_addr,
                     outer=200 + self.counter * 32, sequence=0x40 + self.counter,
                     acknowledgement=0x120, logical=body)

    def setUp(self):
        self.counter = 0
        self.f = _finalized_flow()
        self.s = self.f.service
        self.gid = self.f.game.gid
        self.s._race[self.gid].phase = RacePhase.FINISHED
        self.send(bytes.fromhex("00000000170000"))
        self.race = self.s._race[self.gid]
        self.assertTrue(self.race.post_race_reopened)
        self.send(start_timer(current_seconds=10.0, duration_seconds=30.5))
        self.send(LOCK, guest=True)
        self.send(LOCK)
        self.assertEqual(self.race.room_access, RoomAccess.LOCKED)
        self.assertEqual(self.race.phase, RacePhase.COUNTDOWN)
        self.now = time.monotonic()
        self.race.countdown_deadline = self.now + 4.401
        for addr in (self.f.host_addr, self.f.guest_addr):
            self.s.confirmations.clear_endpoint(addr)

    def targets(self, replies):
        return [addr for raw, addr in replies if LOAD in _logical_replies([(raw, addr)])]

    def test_rematch_host_sends_once_and_both_clients_receive_then_ready(self):
        self.assertFalse(self.targets(self.send(LOAD)))
        self.send(GUEST_LOAD, guest=True)
        self.send(GUEST_LOAD, guest=True)
        self.assertFalse(self.targets(self.s.poll_retries(now=self.now + 2.3)))
        out = self.s.poll_retries(now=self.now + 2.5)
        self.assertCountEqual(self.targets(out), [self.f.host_addr, self.f.guest_addr])
        self.assertEqual(self.race.phase, RacePhase.LOADING)
        for addr in (self.f.host_addr, self.f.guest_addr):
            windows = [w for w in self.s.confirmations.pending(addr) if w.label == 'race-start-loading']
            self.assertEqual(len(windows), 1)
            self.s.confirmations.acknowledge(addr, windows[0].final_sequence)
        self.assertFalse(self.targets(self.s.poll_retries(now=self.now + 3)))
        self.send(READY)
        self.assertEqual(self.race.phase, RacePhase.LOADING)
        self.send(READY, guest=True)
        self.assertEqual(self.race.phase, RacePhase.RACING)

    def test_only_guest_signals_never_open_loading(self):
        self.send(GUEST_LOAD, guest=True)
        self.assertFalse(self.targets(self.s.poll_retries(now=self.now + 5)))
        self.assertEqual(self.race.phase, RacePhase.COUNTDOWN)

    def test_state_two_and_duplicate_request_release_once(self):
        self.send(LOAD)
        self.send(LOAD)
        self.send(EXPIRED)
        self.assertEqual(self.race.phase, RacePhase.COUNTDOWN_EXPIRED)
        out = self.s.poll_retries(now=self.now + 0.1)
        self.assertEqual(len(self.targets(out)), 2)
        self.assertFalse(self.targets(self.send(LOAD)))

    def test_cancel_when_binding_changes(self):
        self.send(LOAD)
        self.s._wire[self.f.guest_addr].bound_at += 1
        self.assertFalse(self.targets(self.s.poll_retries(now=self.now + 5)))
        self.assertIsNone(self.race.pending_start_loading)

    def test_cancel_when_countdown_replaced(self):
        self.send(LOAD)
        self.race.countdown_generation_id += 1
        self.assertFalse(self.targets(self.s.poll_retries(now=self.now + 5)))
        self.assertIsNone(self.race.pending_start_loading)

    def test_incomplete_or_unready_cannot_trigger_loading(self):
        self.send(LOAD)
        self.s._wire[self.f.guest_addr].session_confirmed = False
        self.assertFalse(self.targets(self.s.poll_retries(now=self.now + 5)))
        self.assertEqual(self.race.phase, RacePhase.COUNTDOWN)

    def test_cancel_on_abort(self):
        self.send(LOAD)
        self.s.room_lifecycle.abort_ready_epoch(self.gid, reason="test")
        self.assertIsNone(self.race.pending_start_loading)
        self.assertFalse(self.targets(self.s.poll_retries(now=self.now + 5)))
