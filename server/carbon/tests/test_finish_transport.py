"""Loss around LeaderFinished and the trailing driver's report."""
import time
import unittest

from carbon.gamemanager.results import (
    FINAL_GAME_RESULTS, GAME_RESULTS, LEADER_FINISHED, RACER_FINISHED,
    FinishSignal, PlayerGameResults, RacerResult,
)
from carbon.gamemanager.race_state import RacePhase
from carbon.tests import test_carbon_race_flow as flow_helpers
from carbon.transport.commudp import parse_channel_one, is_empty_timing_ack
from carbon.transport.prototunnel import decode_datagram


class FinishTransportTests(unittest.TestCase):
    def setUp(self):
        self.f = flow_helpers._finalized_flow()
        self.s = self.f.service
        self.pc, self.other = self.f.guest_addr, self.f.host_addr
        self.race = self.s._race[self.f.game.gid]
        self.race.phase = RacePhase.RACING
        self.wire = self.s._wire[self.pc]
        for addr in (self.pc, self.other):
            self.s.confirmations.clear_endpoint(addr)
            self.s._wire[addr].gameplay_ready = True
            self.s._wire[addr].last_client_footer = bytes(range(12))

    def publish(self, label):
        replies = []
        self.s.outbound.append_active_body(
            replies, self.pc, b"\0\0\0\0\x12" + bytes(8) + b"\x04", confirmation=label,
        )
        return replies[0][0]

    def packet(self, data, offset):
        wire = decode_datagram(data, self.wire.tunnel_key or self.s.key, stream_offset_words=offset)
        return parse_channel_one(wire.packets[0])

    def test_loss_across_tunnel_wrap_uses_new_offset_but_same_sequence(self):
        self.wire.next_offset_words = 65534
        original = self.publish("session-latency-info")
        first = self.packet(original, 65534)
        window, = self.s.confirmations.pending(self.pc)
        self.s.outbound.append_transport_ack([], self.pc)
        next_seq = self.wire.next_server_sequence
        self.wire.last_client_sequence = 0x208
        for trigger in (
            lambda: self.s.confirmations.poll(now=window.retry.opened_at + 0.3),
            lambda: self.s.confirmations.replay_pending(self.pc, reason="peer-retry"),
        ):
            offset = self.wire.next_offset_words
            (data, address), = trigger()
            self.assertEqual(address, self.pc)
            self.assertNotEqual(data, original)
            self.assertEqual(int.from_bytes(data[:2], "big"), offset & 0xFFFF)
            retry = self.packet(data, offset)
            self.assertEqual(retry.sequence, first.sequence)
            self.assertEqual(retry.acknowledgement, 0x208)
            self.assertEqual(retry.payload[8:], first.payload[8:])
            self.assertEqual(self.wire.next_server_sequence, next_seq)
            self.assertGreater(self.wire.next_offset_words, offset)
            self.assertEqual(len(self.s.confirmations.pending(self.pc)), 1)
        self.s.confirmations.acknowledge(self.pc, first.sequence)
        self.assertFalse(self.s.confirmations.pending(self.pc))

    def test_old_retry_policy_for_setup_clear_and_unrelated_packets(self):
        for clear, ready, label in ((False, False, "session-latency-info"),
                                    (True, True, "race-result"), (False, True, "room-attributes")):
            self.s.confirmations.clear_endpoint(self.pc)
            self.wire.clear_tunnel, self.wire.gameplay_ready = clear, ready
            original = self.publish(label)
            offset = self.wire.next_offset_words
            replay = self.s.confirmations.replay_pending(self.pc, reason="peer-retry")
            self.assertEqual(replay, [(original, self.pc)])
            self.assertEqual(self.wire.next_offset_words, offset)

    def test_timing_only_for_finished_recipient_until_reopen(self):
        now = time.monotonic()
        tracker = self.s.race_results.tracker(self.f.game)
        self.assertFalse(self.s.poll_retries(now=now))
        tracker.record_finish(self.f.guest_participant.identity.profile_id, FinishSignal(110, 1))
        offset = self.wire.next_offset_words
        (raw, dest), = self.s.poll_retries(now=now)
        self.assertEqual(dest, self.pc)
        first = self.packet(raw, offset)
        self.assertTrue(is_empty_timing_ack(first))
        self.assertFalse(self.s.poll_retries(now=now + 0.1))
        self.s.poll_retries(now=now + 1.1)
        self.assertEqual(len(self.s.confirmations.pending(self.pc)), 1)
        self.s.confirmations.acknowledge(self.pc, first.sequence)
        self.race.phase = RacePhase.FINISHED
        self.assertEqual({addr for _, addr in self.s.poll_retries(now=now + 2.2)}, {self.pc, self.other})
        for addr in (self.pc, self.other):
            self.s.confirmations.clear_endpoint(addr)
        self.race.phase = RacePhase.SESSION_SETUP
        self.assertFalse(self.s.poll_retries(now=now + 4.0))

    def test_missing_finish_recovered_before_both_reports_commit(self):
        def send(addr, index, body):
            return flow_helpers._send(self.s, addr, outer=200 + index * 200,
                sequence=0x40 + index, acknowledgement=0x118, logical=body)
        send(self.pc, 0, FinishSignal(110, 1).encode(LEADER_FINISHED))
        for addr in (self.pc, self.other):
            self.s.confirmations.clear_endpoint(addr)
        send(self.other, 1, FinishSignal(100, 11).encode(RACER_FINISHED))
        window, = self.s.confirmations.pending(self.pc)
        first = self.s.confirmations.replay_pending(self.pc, reason="peer-retry")
        self.assertEqual(first, [(window.records[0], self.pc)])
        self.s.outbound.append_transport_ack([], self.pc)
        offset = self.wire.next_offset_words
        (data, _), = self.s.confirmations.replay_pending(self.pc, reason="peer-retry")
        retry = self.packet(data, offset)
        self.assertEqual(retry.payload[8:13], bytes(4) + bytes([RACER_FINISHED]))
        self.s.confirmations.acknowledge(self.pc, retry.sequence)
        def report(car):
            return PlayerGameResults(number_of_racers=2, reporting_server_car_id=car, racers=(
                RacerResult(server_car_id=110, ranking=1, race_time=171.0),
                RacerResult(server_car_id=100, ranking=2, finish_reason=11),
            )).encode(GAME_RESULTS)
        send(self.other, 2, report(100))
        self.assertEqual(self.race.phase, RacePhase.RACING)
        replies = send(self.pc, 3, report(110))
        for addr in (self.pc, self.other):
            bodies = flow_helpers._logical_replies(replies, addr)
            self.assertEqual(sum(body[4:5] == bytes([FINAL_GAME_RESULTS]) for body in bodies), 1)
        self.assertEqual(self.race.phase, RacePhase.FINISHED)
