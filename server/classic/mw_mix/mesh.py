"""One directory of admitted peer links per MW game, shared by both lobby views."""
from dataclasses import dataclass, field
import socket
import struct
from threading import Event
from time import monotonic

from classic.ea.directory import SessionState
from .address import lan_session
from .race import Handshake

REJOIN_PORT_WINDOW = 15.0


@dataclass
class Route:
    """Conversion state belongs to one PC/Xbox pair, never the whole room."""
    game: object
    host: object
    guest: object
    xbox_addr: tuple
    channel: bytes
    alias: str
    xbox_virtual: str
    handshake: Handshake
    remote: tuple | None = None
    reply_header: bytes = b''
    connect_header: bytes = b''
    rebind_until: float | None = 0.0
    pending_connect: bytes = b''

    @property
    def pc(self):
        return self.host if self.handshake.pc_host else self.guest


@dataclass
class Room:
    game: object
    members: dict = field(default_factory=dict)
    addresses: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)
    pc_keys: set = field(default_factory=set)
    xbox_keys: set = field(default_factory=set)
    returning: set = field(default_factory=set)


class PeerDirectory:
    def _init_peers(self):
        self.rooms = {}
        self.routes = {}
        self.pc_targets = {}
        self.xbox_targets = {}
        self.pending_closes = {}

    def _unindex(self, room):
        for key in room.pc_keys:
            self.pc_targets.pop(key, None)
        for key in room.xbox_keys:
            self.xbox_targets.pop(key, None)
        room.pc_keys.clear()
        room.xbox_keys.clear()
        for pair in room.links:
            self.routes.pop((id(room), *pair), None)

    def unregister_game(self, game):
        with self.lock:
            room = self.rooms.pop(id(game), None)
            if room:
                if getattr(game, 'xbox_host', False):
                    self._retain_closes(room)
                self._unindex(room)
            return self.base.unregister_game(game)

    def _retain_closes(self, room):
        # GDEL can overtake the owner's final CommUDP disconnects.
        now = monotonic()
        self.pending_closes = {key: route for key, route in self.pending_closes.items()
                               if route[0] > now}
        for key in room.xbox_keys:
            current, uid, target, channel = self.xbox_targets[key]
            if current is room and uid == room.game.owner_id and channel:
                peer = room.members[target]
                if self.pc.peer.owns_context(peer):
                    self.pending_closes[key] = (now + 1, room.game.game_id, room.members[uid],
                                                peer, peer.lobby_endpoint, channel)

    def handoff(self, previous, replacement):
        with self.lock:
            room = self.rooms.get(id(previous))
            if room:
                for uid, ctx in room.members.items():
                    if uid in previous.participants and self.pc._context_for_user(uid) is not ctx:
                        return None
            addresses = self.base.handoff_game(previous, replacement)
            if not room or not addresses:
                return addresses
            del self.rooms[id(previous)]
            self._unindex(room)
            room.game = replacement
            replacement.mw_peer_addresses = {}
            replacement.mw_pc_tokens = {}
            room.returning = set(previous.participants) - {previous.owner_id}
            self.rooms[id(replacement)] = room
            if self.pc.peer.owns_context(room.members[previous.owner_id]):
                replacement.xbox_host = True
                if room.links:
                    replacement.mw_xbox_published = Event()
            for link in room.links.values():
                link.game = replacement
                link.pending_connect = b''
                link.rebind_until = None
            return addresses

    def register_shared_virtual_game(self, game):
        ids = game.ordered_participants()
        members = {uid: self.pc._context_for_user(uid) for uid in ids}
        xbox = {uid for uid, ctx in members.items() if self.pc.peer.owns_context(ctx)}
        # Resolve lobby slots before taking the transport lock.
        channels = {(uid, target): self.pc.peer.channel_for(uid, target)
                    for uid in xbox for target in ids if target != uid}
        aliases = {uid: socket.inet_ntoa(struct.pack('<I', self.pc._mw_wire_user_id(uid)))
                   for uid in ids} if xbox else {}
        with self.lock:
            addresses = self.base.register_shared_virtual_game(game)
            room = self.rooms.get(id(game))
            if not xbox and not room:
                return addresses
            if room is None:
                room = self.rooms[id(game)] = Room(game)
            self._unindex(room)
            if game.state != SessionState.OPEN:
                room.returning.clear()
            room.returning.difference_update(ids)
            keep = set(ids) | room.returning
            room.members = {uid: ctx for uid, ctx in room.members.items() if uid in keep}
            room.members.update(members)
            game.mw_pc_tokens = {key: value for key, value in getattr(game, 'mw_pc_tokens', {}).items()
                                 if set(key) <= keep}
            room.addresses = {pair: addr for pair, addr in room.addresses.items()
                              if set(pair) <= keep}
            room.links = {pair: link for pair, link in room.links.items()
                          if set(pair) <= keep and room.members.get(pair[0]) is link.pc
                          and room.members.get(pair[1]) is (link.guest if link.handshake.pc_host else link.host)}
            if game.owner_id in xbox:
                game.xbox_host = True
            elif xbox and not getattr(game, 'xbox_session', ''):
                game.xbox_session, game.xbox_platform_params = lan_session()
            elif not xbox and game.state == SessionState.OPEN:
                game.xbox_session = game.xbox_platform_params = ''
            self._index(room, ids, xbox, channels, aliases, addresses)
            game.mw_peer_addresses = dict(room.addresses)
            return addresses

    def _index(self, room, ids, xbox, channels, aliases, addresses):
        game = room.game
        # The PC wrapper names only its destination. Give each viewer a
        # unique destination even if two PCs share one public IP and port.
        used = set(room.addresses.values())
        for uid in ids:
            ctx = room.members[uid]
            if not ctx:
                continue
            for target in ids:
                if target == uid or not room.members[target]:
                    continue
                pair = (uid, target)
                if uid in xbox:
                    channel = channels.get(pair)
                    if channel and ctx.lobby_endpoint:
                        key = (ctx.lobby_endpoint, channel)
                        self.pending_closes.pop(key, None)
                        self.xbox_targets[key] = (room, uid, target, channels.get((target, uid)))
                        room.xbox_keys.add(key)
                    continue
                if pair not in room.addresses:
                    addr = addresses[target]
                    if addr in used:
                        with self.base._lock:
                            addr = self.base._allocate_virtual()
                    room.addresses[pair] = addr
                    used.add(addr)
                addr = room.addresses[pair]
                keys = [addr]
                if target in aliases:
                    keys.append(aliases[target])
                for key in keys:
                    self.pc_targets.setdefault(key, []).append((room, uid, target))
                    room.pc_keys.add(key)
                if target not in xbox:
                    continue
                peer = room.members[target]
                channel = channels.get((target, uid))
                if not channel or not peer.lobby_endpoint:
                    continue
                # The earlier member listens. Two guests may reverse their
                # join order on a rematch while retaining the same addresses.
                pc_host = ids.index(uid) < ids.index(target)
                host, guest = (ctx, peer) if pc_host else (peer, ctx)
                link = room.links.get(pair)
                if not link:
                    link = room.links[pair] = Route(
                        game, host, guest, peer.lobby_endpoint, channel,
                        aliases[target], addr, Handshake(pc_host=pc_host))
                else:
                    link.channel = channel
                    if link.rebind_until is None:
                        link.host, link.guest = host, guest
                        link.handshake = Handshake(pc_host=pc_host)
                        link.rebind_until = monotonic() + REJOIN_PORT_WINDOW
                self.routes[(id(room), uid, target)] = link
