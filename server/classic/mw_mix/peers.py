"""Per-viewer LAN slots. A console sees its first opponent on .16, then .17/.18."""
from contextvars import ContextVar

from .address import CHANNELS, MAX_PLAYERS, local_address, relay_addresses

PEERS = {channel: (ip, local_address(ip))
         for channel, (ip, _) in zip(CHANNELS, relay_addresses())}


class XboxPeers:
    _viewer_limit = ContextVar('xbox_viewer_limit', default=MAX_PLAYERS)

    def dispatch(self, packet, context):
        token = self._viewer_limit.set(getattr(context, 'mw_guest_limit', MAX_PLAYERS))
        try:
            return super().dispatch(packet, context)
        finally:
            self._viewer_limit.reset(token)

    def set_channels(self, endpoint, channels):
        with self._connections_lock:
            if channels:
                self.channels[endpoint] = channels
            else:
                self.channels.pop(endpoint, None)

    def channel_for(self, viewer_id, target_id):
        """Keep established peers in their original slots across leaves and rematches."""
        viewer = self._context_for_user(viewer_id)
        if not self.owns_context(viewer):
            return None
        with self._usersets_lock:
            room = self._usersets.get(viewer.userset_id)
            if not room or not room.members or viewer_id not in room.members:
                return None
            peers = room.members - {viewer_id}
            if target_id not in peers:
                return None
            slots = getattr(viewer, 'mw_peer_slots', {})
            if getattr(viewer, 'mw_slot_room', None) != room.userset_id:
                slots = {}
            slots = {uid: channel for uid, channel in slots.items() if uid in peers}
            free = (ch for ch in CHANNELS if ch not in slots.values())
            for uid in sorted(peers - slots.keys(), key=lambda uid: (uid != room.owner_id, uid)):
                channel = next(free, None)
                if channel is None:
                    return None
                slots[uid] = channel
            viewer.mw_slot_room = room.userset_id
            viewer.mw_peer_slots = slots
            return slots[target_id]

    def _xbox_address(self, context, address, *, viewer_id=0):
        if context and ((viewer_id and viewer_id != self._user_id(context))
                        or self.peer.owns_context(context)):
            channel = self.channel_for(viewer_id, self._user_id(context))
            return PEERS[channel or CHANNELS[0]]
        return super()._xbox_address(context, self.host_ip, viewer_id=viewer_id)

    def _mw_online_address(self, viewer, target):
        if target is None:
            return super()._mw_online_address(viewer, target)
        return self._xbox_address(target, target.client_address, viewer_id=self._user_id(viewer))

    def _mw_accepts_room(self, room, user_id):
        owner = self._context_for_user(room.owner_id)
        if not self.owns_context(owner):
            if not self.pc_hosts or not self.peer.owns_context(owner):
                return False
            game = self.sessions.get_game(room.game_id)
            if (not game or game.owner_id != room.owner_id or not game.visible_to(user_id)
                    or owner.lobby_game_id != game.game_id):
                return False
        return self.room_fits(room, user_id)

    def room_fits(self, room, user_id):
        members = (room.members or set()) | {user_id}
        game = self.sessions.get_game(room.game_id)
        if game:
            members.update(game.participants)
        return all(len(members) <= getattr(self._context_for_user(uid), 'mw_guest_limit', 8)
                   for uid in members)

    @staticmethod
    def _limit_size(context, fields, key):
        limit = getattr(context, 'mw_guest_limit', MAX_PLAYERS)
        try:
            size = max(2, min(limit, int(fields.get(key, limit))))
        except (TypeError, ValueError):
            size = limit
        return dict(fields, **{key: str(size)})
