"""Use the normal Classic PC listener and relay. Only the WSS adaptor sees Xbox sockets."""
import socket
import struct
from threading import RLock
from time import monotonic

from classic.core.udp import UDPListener
from classic.ea.directory import SessionState
from .mesh import PeerDirectory
from .lobby import attach

BIND = '127.0.0.24'


class MixedRelay(PeerDirectory):
    def __init__(self, app, xbox):
        self.app, self.xbox = app, xbox
        # PC subtracts the ~png REF clock from the host's absolute EGT
        # deadline. Use the same UTC clock even before a room is chosen.
        self.app.mw.lobby_heartbeat_wire = self.xbox.lobby_heartbeat_wire
        self.pc = attach(self.app, self.xbox)
        self.udp = UDPListener(xbox.settings.lobby_listen, self.from_xbox, name='mixed-mw')
        self.lock = RLock()
        self._init_peers()
        self.base = self.app.race_relay
        self.pc.peer.race_registrar = self.register_shared_virtual_game
        self.pc.peer.race_unregistrar = self.unregister_game
        self.pc.peer.race_handoff = self.handoff

    def inactive_reason(self, route):
        return self._inactive_pair(route.game, route.host, route.guest)

    def _inactive_pair(self, g, host, guest):
        if g.state not in (SessionState.OPEN, SessionState.ACTIVE):
            return 'state'
        if self.pc.sessions.get_game(g.game_id) is not g:
            return 'retired'
        if len(g.participants) < 2:
            return 'waiting'
        for side, ctx in (('host',host), ('guest',guest)):
            uid = self.pc._user_id(ctx)
            if not ctx.authenticated or not ctx.persona_selected or ctx.close_requested:
                return side + '_offline'
            if ctx.lobby_game_id != g.game_id:
                return side + '_lobby'
            if uid not in g.participants or self.pc._context_for_user(uid) is not ctx:
                return side + '_membership'
            if self.pc.peer.owns_context(ctx):
                with self.pc.peer._connections_lock:
                    if self.pc.peer.by_endpoint.get(ctx.lobby_endpoint) is not ctx:
                        return side + '_offline'
        return None

    def handle_channel(self, data, source, channel):
        if len(data) <= 6:
            return self.base.handle_channel(data, source, channel)
        key = socket.inet_ntoa(data[2:6])
        with self.lock:
            candidates = self.pc_targets.get(key)
            if not candidates:
                return self.base.handle_channel(data, source, channel)
            matches = [(room, uid, target) for room, uid, target in candidates
                       if room.members[uid].auth.client_ip == source[0]]
            if len(matches) > 1:
                # Wire aliases can be shared by multiple PCs behind one NAT.
                # Only a previously learned endpoint can disambiguate them.
                matches = [(r, u, t) for r, u, t in matches if (u, t) in r.links
                           and r.links[u, t].remote == source]
            if len(matches) != 1:
                return ()
            room, uid, target = matches[0]
            route = room.links.get((uid, target))
            if route is None:
                if (channel != 0 or data[:2] != struct.pack('!H', 3658)
                        or self._inactive_pair(room.game, room.members[uid], room.members[target])
                        or not self.pc.owns_context(room.members[target])):
                    return ()
                return self.base.handle_mw_peer(room.game, uid, target, data, source)
        if source[0] != route.pc.auth.client_ip:
            return ()
        if channel != 0 or len(data) > 4102 or data[:2] != struct.pack('!H', 3658):
            return ()
        probe = 5 if route.handshake.pc_host else 1
        connect = len(data) == 14 and data[6:10] == struct.pack('<I', probe)
        with self.lock:
            if self.routes.get((id(room), uid, target)) is not route:
                return ()
            reason = self.inactive_reason(route)
            if reason:
                return ()
            if route.remote is None and not connect:
                return ()
            if route.remote is not None and route.remote != source:
                # The last data packet can target the wire alias. It must not
                # change the peer against which a new CommUDP connect is checked.
                if not connect:
                    return ()
                if route.game.state != SessionState.OPEN or not route.rebind_until:
                    return ()
                if monotonic() > route.rebind_until:
                    return ()
                canonical = socket.inet_aton(route.xbox_virtual)
                if source[0] != route.remote[0] or (
                        data[:6] != route.connect_header and data[2:6] != canonical):
                    return ()
            if connect:
                route.connect_header = data[:6]
            if connect or route.game.state == SessionState.ACTIVE:
                route.rebind_until = 0.0
            payload, cmd = route.handshake.translate(data[6:], True)
            if payload:
                port_changed = route.remote != source
                route.remote = source
                route.reply_header = data[:6]
                self.udp.send_datagram(route.channel + payload, route.xbox_addr)
                if connect and route.pending_connect:
                    # Replay only if the probe could not reach this socket.
                    if port_changed:
                        request, _ = route.handshake.translate(route.pending_connect, False)
                        self.app.race_listener.send_datagram(route.reply_header + request, source)
                    route.pending_connect = b''
        if cmd == 2:
            self.pc.notify_mw_transport_settled(route.game.game_id, self.pc._user_id(route.guest))
        return ()

    def _late_close(self, data, source):
        if len(data) != 9 or data[1:5] != struct.pack('>I', 3):
            return ()
        saved = self.pending_closes.pop((source, data[:1]), None)
        if not saved:
            return ()
        deadline, game_id, owner, peer, destination, channel = saved
        if monotonic() >= deadline or any(ctx.lobby_game_id not in (0, game_id)
                                          for ctx in (owner, peer)):
            return ()
        view = self.pc.peer
        with view._connections_lock:
            if view.by_endpoint.get(source) is not owner or view.by_endpoint.get(destination) is not peer:
                return ()
        return ((channel + data[1:], destination),)

    def from_xbox(self, data, source):
        if not 1 < len(data) <= 4097:
            return ()
        with self.lock:
            entry = self.xbox_targets.get((source, data[:1]))
            if not entry:
                return self._late_close(data, source)
            room, uid, target, channel = entry
            sender, peer = room.members[uid], room.members[target]
            if self._inactive_pair(room.game, sender, peer):
                return ()
            data = data[1:]
            if self.pc.peer.owns_context(peer):
                if not channel or not sender.userset_id or sender.userset_id != peer.userset_id:
                    return ()
                return ((channel + data, peer.lobby_endpoint),)
            route = room.links.get((target, uid))
            if not route:
                return ()
            probe = 1 if route.handshake.pc_host else 5
            if ((not route.remote or route.rebind_until) and len(data) == 8
                    and data[:4] == struct.pack('>I', probe)):
                route.pending_connect = data
            if not route.remote:
                if route.pending_connect:
                    route.handshake.translate(route.pending_connect, False)
                return ()
            payload, cmd = route.handshake.translate(data, False)
            if payload:
                self.app.race_listener.send_datagram(route.reply_header + payload, route.remote)
        if cmd == 2:
            self.pc.notify_mw_transport_settled(route.game.game_id, self.pc._user_id(route.guest))
        return ()
