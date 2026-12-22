"""Common MW room projections for the public and isolated transports."""
import logging
from dataclasses import replace

from classic.games.most_wanted.xbox360.lobby import XboxPrelogin
from classic.protocols.frame import ClassicEAFrame as Frame
from classic.protocols.prelogin import ClassicPreloginService, ClassicPreloginReply

from .address import XB, XB_RELAY
from .protocol import pc_room_params

log = logging.getLogger('mw.lobby')
XBOX_NAME = 'xbox'
PC_NAME = 'pc'


def _removed_member(fields):
    return fields.keys() == {'I', 'S'} and fields['S'] == '0'


class RestrictedCommands:
    """Xbox and isolated PC clients only. Classic PC retains its normal router."""
    def _mw_context_for_callback(self, fields):
        # A public client may only act through its own authenticated socket.
        return None

    def dispatch(self, packet, context):
        command = getattr(packet, 'command', '').lower()
        if command in {'acct', 'cper', 'dper'}:
            return ClassicPreloginReply((), 'account_changes_disabled', True)
        if not context.persona_selected and command not in {
                'addr', 'skey', 'news', 'sele', 'auth', 'pers', 'user', 'ping',
                '~png', '@tic', '@cnt', 'auxi', ''}:
            return ClassicPreloginReply((), 'login_required')
        if command == 'auth' and context.authenticated:
            return ClassicPreloginReply((), 'already_authenticated', True)
        reply = super().dispatch(packet, context)
        if command in (
                'ucre', 'usea', 'ujoi', 'gcre', 'gjoi', 'gsta', 'glea'):
            log.debug('%s %s game=%s', self.role, reply.reason, context.lobby_game_id)
        return reply


class LobbyView:
    def owns_context(self, context):
        return getattr(context, 'mw_platform', None) == self.role

    def _mw_view_for(self, viewer):
        return self.peer if self.peer.owns_context(viewer) else self

    def _register(self, context):
        context.mw_platform = self.role
        super()._register(context)

    def _send_users(self, user_ids, frames, *, exclude=0):
        for uid in user_ids - {exclude}:
            ctx = self._context_for_user(uid)
            if ctx is None or not ctx.send_wire:
                continue
            outbound = frames
            if self.peer.owns_context(ctx):
                outbound = self.peer.for_viewer(ctx, frames)
            elif any(frame[:4] == b'+mgm' for frame in frames):
                game = self._viewer_game(ctx)
                if game and hasattr(game, 'mw_peer_addresses'):
                    outbound = tuple(self.game_update(game, ctx) if frame[:4] == b'+mgm'
                                     else frame for frame in frames)
            for wire in outbound:
                if not ctx.send_wire(wire):
                    break

    def _viewer_game(self, viewer):
        return self.sessions.get_game(viewer.lobby_game_id)

    def for_viewer(self, viewer, frames):
        game = self._viewer_game(viewer)
        if not game:
            return frames
        room = self._mw_userset_for_game(game.game_id)
        output = []
        for wire in frames:
            if wire[:4] not in (b'+ust', b'+usm', b'+usr', b'+mgm'):
                output.append(wire)
                continue
            frame, _ = Frame.decode_one(wire)
            if frame.command == '+ust' and room:
                wire = self._mw_userset_frame('+ust', room)
            elif frame.command == '+mgm':
                wire = self.game_update(game, viewer)
            elif frame.command in ('+usm', '+usr'):
                fields = frame.fields()
                # ULEA's short deletion record must stay anonymous even if
                # the departed player is still logged in to the lobby.
                if frame.command == '+usm' and _removed_member(fields):
                    output.append(wire)
                    continue
                member = self._mw_context_for_member(fields.get('I', fields.get('IDENT')))
                if member:
                    if frame.command == '+usr' and self.role == XBOX_NAME:
                        wire = self._xbox_user_frame(member, game, viewer_id=self._user_id(viewer))
                    elif frame.command == '+usr':
                        wire = self._mw_usr_frame(member, game)
                    else:
                        wire = self._mw_usm_frame(member, game=game, display_game_id=member.lobby_game_id)
            output.append(wire)
        return tuple(output)

    def _mw_context_for_member(self, wire_id):
        with self._usersets_lock:
            uid = next((uid for uid, value in self._wire_user_ids.items()
                        if str(value) == wire_id), None)
        return self._context_for_user(uid) if uid else None


class XboxView(LobbyView, XboxPrelogin):
    role = XBOX_NAME
    host_ip = XB[0]
    relay_ip = XB_RELAY[0]

    @staticmethod
    def _limit_size(context, fields, key):
        # The isolated pair transport always has one guest.
        return dict(fields, **{key: '2'})

    def _dispatch_mw_userset_create(self, packet, context, fields):
        if not self.owns_context(context):
            return ClassicPreloginReply((), 'wrong_role')
        return super()._dispatch_mw_userset_create(packet, context, self._limit_size(context, fields, 'SIZE'))

    def _dispatch_game_create(self, context, fields):
        if not self.owns_context(context):
            return ClassicPreloginReply((), 'wrong_role')
        context.client_address = self.host_ip
        return super()._dispatch_game_create(context, self._limit_size(context, fields, 'MAXSIZE'))

    def _mw_projected_address(self, context, game=None):
        return self.host_ip if self.owns_context(context) else self.relay_ip

    def _mw_usr_frame(self, context, game):
        return self._xbox_user_frame(context, game)

    def _roster_prefix(self, viewer, game, guest_id):
        return ()

    def for_viewer(self, viewer, frames):
        result = super().for_viewer(viewer, frames)
        game = self.sessions.get_game(viewer.lobby_game_id)
        if game and len(game.participants) >= 2 and [f[:4] for f in frames] == [b'+ust', b'+usm']:
            update = self.game_update(game, viewer)
            fields = Frame.decode_one(frames[1])[0].fields()
            if _removed_member(fields):
                return result
            member = self._mw_context_for_member(fields.get('I'))
            guest_id = self._user_id(member) if member else 0
            return (*self._roster_prefix(viewer, game, guest_id), update, *result, update)
        if game and len(frames) == 1 and frames[0][:4] == b'+usm':
            fields = Frame.decode_one(frames[0])[0].fields()
            if _removed_member(fields):
                return result
            member = self._mw_context_for_member(fields.get('I'))
            if member and member.lobby_game_id == game.game_id:
                return (self._xbox_user_frame(member, game, viewer_id=self._user_id(viewer)), *result)
        return result


class XboxHostView(XboxView):
    """The isolated pair adapter only accepts the host on its Xbox side."""
    def _dispatch_game_join(self, context, fields):
        return ClassicPreloginReply((), 'xbox_host_only')


class XboxHost(RestrictedCommands, XboxHostView):
    def _dispatch_mw_userset_join(self, packet, context, fields):
        return ClassicPreloginReply((), 'xbox_host_only')


class PCGuest(LobbyView, ClassicPreloginService):
    role = PC_NAME

    def game_update(self, game, viewer):
        fields = self._mw_game_fields(game, viewer_id=self._user_id(viewer))
        return Frame.from_fields('+mgm', fields, separator='\t', final_separator=False).encode()

    def _mw_room_params(self, userset, owner):
        if self.peer.owns_context(owner):
            # The PC formatter reads self.P from the owner's presence.
            return pc_room_params(userset.params, owner.mw_ping_ms)
        return super()._mw_room_params(userset, owner)

    def _staged_room(self, context, uid):
        """Read room membership and the allowed join target under one lock."""
        with self._usersets_lock:
            room = self._usersets.get(context.userset_id)
            if not room or not uid or not self.owns_context(context) or uid not in (room.members or ()):
                return room, 0
            staged = self._join_target(context, uid, room)
            return room, staged if staged == room.game_id else 0

    @staticmethod
    def _reject_join():
        wire = Frame.from_fields('gjoi', ()).encode()
        return ClassicPreloginReply((wire,), 'game_join_rejected')

    def _join_xbox(self, context, fields, game):
        staged = game.game_id
        reply = super()._dispatch_game_join(context, dict(fields, IDENT=str(staged)))
        if reply.reason != 'game_joined':
            return reply
        # The PC guest expects the final membership snapshot following the
        # host's ONLN. Xbox has its own update sequence, so finish the PC
        # projection immediately after its staged G=0 transaction.
        for uid in game.participants - {self._user_id(context)}:
            viewer = self._context_for_user(uid)
            if viewer:
                pending = viewer.mw_staged_onln_target_ids.get(staged, set())
                pending.discard(self._user_id(context))
                if not pending:
                    viewer.mw_staged_onln_target_ids.pop(staged, None)
                if self.owns_context(viewer) and viewer.send_wire:
                    viewer.send_wire(self._mw_usm_frame(context, game=game, display_game_id=staged))
                    viewer.send_wire(self.game_update(game, viewer))
        context.mw_join_pending_game_id = 0
        context.mw_join_pending_viewer_ids.clear()
        membership = (
            self._mw_who_frame(context, game=game, display_game_id=staged),
            self._mw_usm_frame(context, game=game, display_game_id=staged),
            self.game_update(game, context),
        )
        return replace(reply, frames=reply.frames + membership)


def attach_views(app, xbox, host_type, guest_type):
    """Share one Classic room directory while keeping each profile and auth service."""
    pc = app.mw
    xbox.sessions = pc.sessions

    def build(cls, runtime):
        prior = runtime.prelogin
        return cls(runtime.auth, profile=prior.profile, control_endpoint=prior.control_endpoint,
                   web_endpoint=prior.web_endpoint, sessions=pc.sessions,
                   ranking=prior.ranking, social=prior.social)

    host = build(host_type, xbox)
    guest = build(guest_type, pc)
    host.peer, guest.peer = guest, host

    # Classic creates these registries per listener. Both lobby views must
    # see the same objects and locks, including while a rematch is pending.
    guest._usersets_lock = host._usersets_lock
    guest._usersets = host._usersets
    guest._wire_user_ids = host._wire_user_ids
    guest._connections_lock = host._connections_lock
    guest._connections = host._connections
    guest._participant_aux = host._participant_aux
    guest._mw_control_messages = host._mw_control_messages
    guest._mw_ready_states = host._mw_ready_states
    guest._mw_session_seeds = host._mw_session_seeds
    guest._mw_postrace_room_view_games = host._mw_postrace_room_view_games
    guest._mw_join_serial_condition = host._mw_join_serial_condition
    guest._mw_join_serial_unstable = host._mw_join_serial_unstable
    guest._mw_join_serial_expires_at = host._mw_join_serial_expires_at
    guest._mw_postrace_handoff_returners = host._mw_postrace_handoff_returners
    xbox.prelogin, pc.prelogin = host, guest
    return guest
