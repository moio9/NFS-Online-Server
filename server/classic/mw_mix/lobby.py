"""Classic MW crossplay policy, countdown and rematch coordination."""
import logging
from copy import copy
from dataclasses import replace
from time import monotonic

from classic.ea.directory import SessionState
from classic.games.most_wanted.xbox360.clock import xbox_lobby_heartbeat
from classic.lobby.constants import MW_GJOI_UNAVAILABLE_RESERVED
from classic.protocols.frame import ClassicEAFrame as Frame
from classic.protocols.prelogin import ClassicPreloginReply

from .peers import XboxPeers
from .protocol import xbox_room_params
from .views import PC_NAME, PCGuest, RestrictedCommands, XboxView, attach_views

log = logging.getLogger('mw.lobby')
# Local scheduling limits. Publication itself is signalled by Xbox GSET.
SESSION_PUBLISH_TIMEOUT = 2.0
MAX_LEASE_REFRESH_INTERVAL = 20.0


class ClassicPolicy:
    @staticmethod
    def _xbox_race(game):
        return bool(game and (getattr(game, 'xbox_host', False) or
                              getattr(game, 'xbox_session', '')))

    def _viewer_game(self, viewer):
        game = super()._viewer_game(viewer)
        if not game and viewer.userset_id:
            # Owner-first return: guest is still in the userset with G=0.
            with self._usersets_lock:
                pending = self._usersets.get(viewer.userset_id)
                if pending and self._user_id(viewer) in (pending.members or set()):
                    game = self.sessions.get_game(pending.game_id)
        return game

    def _joined_roster(self, context, game, reply):
        """Restore the joining player's room list, including its own row."""
        if (reply.reason not in ('game_joined', 'game_joined_repeat')
                or game.state != SessionState.OPEN or not getattr(game, 'xbox_host', False)):
            return reply
        if self.role == PC_NAME and not context.mw_joined_xbox_host:
            # The first PC join already receives a complete roster.
            context.mw_joined_xbox_host = True
            return reply
        room = self._mw_userset_for_game(game.game_id)
        uid = self._user_id(context)
        if not room or context.userset_id != room.userset_id or uid not in game.participants:
            return reply
        members = tuple(game.ordered_participants())
        frames = [self._mw_userset_frame('+ust', room)]
        for member_id in members:
            member = self._context_for_user(member_id)
            if (not member or member.lobby_game_id != game.game_id
                    or member.userset_id != room.userset_id):
                return reply
            if self.role == PC_NAME:
                frames.append(self._mw_usr_frame(member, game))
            else:
                frames.append(self._xbox_user_frame(member, game, viewer_id=uid))
            frames.append(self._mw_usm_frame(member, game=game, display_game_id=game.game_id))
        if members != tuple(game.ordered_participants()) or room.game_id != game.game_id:
            return reply
        frames.append(self.game_update(game, context))
        return replace(reply, frames=reply.frames + tuple(frames))

    def _mw_start_frames(self, context, game, seed):
        # GSTA is dispatched on the creator's lobby, but +ses is per viewer.
        if self.peer.owns_context(context):
            return self.peer._mw_start_frames(context, game, seed)
        return super()._mw_start_frames(context, game, seed)

    def _stage_rank_report(self, game_key, persona, *, game, **report):
        if self._xbox_race(game):
            return
        return super()._stage_rank_report(game_key, persona, game=game, **report)

    def _race_is_ranked(self, game):
        if self._xbox_race(game):
            return False
        return super()._race_is_ranked(game)

    def dispatch(self, packet, context):
        # Classic postpones its idle heartbeat on every read. A busy MW
        # connection can therefore outlive its SQLite lease between races.
        # Renew the existing socket's claim only, never recreate one.
        if context.persona_selected:
            if not context.authenticated:
                return ClassicPreloginReply((), 'session_revoked', True)
            registry = self.auth.active_sessions
            now = monotonic()
            if hasattr(registry, 'touch') and now >= getattr(context, 'mw_next_touch', 0):
                if not registry.touch(context.auth.connection_id):
                    context.authenticated = False
                    return ClassicPreloginReply((), 'session_revoked', True)
                context.mw_next_touch = now + min(MAX_LEASE_REFRESH_INTERVAL, registry.lease_seconds / 3)
        return super().dispatch(packet, context)


class Host(ClassicPolicy, XboxPeers, RestrictedCommands, XboxView):
    """Xbox lobby in the shared directory, for both creators and guests."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.by_endpoint = {}
        self.channels = {}

    def _register(self, context):
        super()._register(context)
        # Gateway TCP and UDP sockets use the same local endpoint.
        endpoint = context.lobby_endpoint
        if endpoint and endpoint[0].startswith('127.'):
            with self._connections_lock:
                self.by_endpoint[endpoint] = context
                context.mw_guest_limit = 1 + len(self.channels.get(endpoint, (b'R',)))

    def release(self, context):
        with self._connections_lock:
            if self.by_endpoint.get(context.lobby_endpoint) is context:
                del self.by_endpoint[context.lobby_endpoint]
        super().release(context)

    def _mw_userset_frame(self, command, userset):
        if self.peer.owns_context(self._context_for_user(userset.owner_id)):
            userset = replace(userset, capacity=min(userset.capacity, self._viewer_limit.get()), params=xbox_room_params(userset.params))
        return super()._mw_userset_frame(command, userset)

    def _mw_wire_user_id(self, uid):
        with self._usersets_lock:
            self.peer._next_wire_user_id = max(2, self.peer._next_wire_user_id)
            return self.peer._mw_wire_user_id(uid)

    def _dispatch_game_create(self, context, fields):
        reply = super()._dispatch_game_create(context, fields)
        if reply.reason != 'game_created':
            return reply
        game = self.sessions.get_game(context.lobby_game_id)
        if game and game.owner_id == self._user_id(context):
            game.xbox_host = True

        return reply

    def _dispatch_game_settings(self, packet, context, fields, command):
        reply = super()._dispatch_game_settings(packet, context, fields, command)
        if command != 'gset' or reply.reason != 'game_settings' or not fields.get('SESS'):
            return reply
        game = self.sessions.get_game(context.lobby_game_id)
        if (not game or game.state != SessionState.OPEN or game.owner_id != self._user_id(context)
                or not getattr(game, 'xbox_session', '')):
            return reply
        session = (game.xbox_session, getattr(game, 'xbox_platform_params', ''))
        if getattr(game, 'mw_announced_session', None) == session:
            return reply
        game.mw_announced_session = session
        published = getattr(game, 'mw_xbox_published', None)
        wake_pc = published is not None and not published.is_set()
        # Xbox returners can finish GJOI before the host supplies SESS.
        # Publish to the host before those guests start their UDP handshakes.
        guests = [self._context_for_user(uid) for uid in game.ordered_participants()
                  if uid != game.owner_id]
        guests = [guest for guest in guests if self.owns_context(guest)]
        if not wake_pc and not guests:
            return reply

        def publish():
            if reply.after_send:
                reply.after_send()
            if self.sessions.get_game(game.game_id) is not game or game.state != SessionState.OPEN:
                return
            if wake_pc:
                published.set()
                self.peer.retry_after_session(game)
            for guest in guests:
                uid = self._user_id(guest)
                if (guest.send_wire and not guest.close_requested and guest.lobby_game_id == game.game_id
                        and uid in game.participants and self._context_for_user(uid) is guest):
                    guest.send_wire(self.game_update(game, guest))

        frames = reply.frames
        if not any(wire[:4] == b'+mgm' for wire in frames):
            frames += (self.game_update(game, context),)
        return replace(reply, frames=frames, after_send=publish)

    def _dispatch_mw_userset_update(self, packet, context, fields):
        # UADM changes the userset. Both room views consume +ust to
        # refresh the event, even when the race mode remains the same.
        with self._usersets_lock:
            room = self._usersets.get(context.userset_id)
            before = room.params if room else None
            reply = super()._dispatch_mw_userset_update(packet, context, self._limit_size(context, fields, 'SIZE') if 'SIZE' in fields else fields)
            if (reply.reason != 'userset_updated' or not room or room.params == before
                    or not room.game_id or room.game_id != context.lobby_game_id):
                return reply
            members = set(room.members or ()) - {room.owner_id}
            snapshot = replace(room, members=set(room.members or ()))
        game = self.sessions.get_game(snapshot.game_id)
        if (not game or game.state != SessionState.OPEN or game.owner_id != snapshot.owner_id
                or self._context_for_user(game.owner_id) is not context):
            return reply
        # Like the LAN DLL, acknowledge the Xbox transaction first and
        # publish the updated room in Xbox format. Uppercase or reserved
        # requests already have +ust as their response.
        if reply.frames and reply.frames[0][:4] == b'uadm':
            refresh = self._mw_userset_frame('+ust', snapshot)
            reply = replace(reply, frames=(*reply.frames, refresh))
            log.debug('mixed Xbox room settings queued game=%d', game.game_id)
        for uid in members.intersection(game.participants):
            guest = self._context_for_user(uid)
            if (guest and guest.authenticated
                    and guest.persona_selected and not guest.close_requested and guest.send_wire
                    and guest.userset_id == snapshot.userset_id and guest.lobby_game_id == game.game_id):
                view = self.peer if self.peer.owns_context(guest) else self
                wire = view._mw_userset_frame('+ust', snapshot)
                if guest.send_wire(wire):
                    log.debug('mixed %s room settings sent game=%d', view.role, game.game_id)
        return reply

    def _xbox_join_target(self, context, room):
        if (room and not context.lobby_game_id and self._user_id(context)
                in self._mw_postrace_handoff_returners.get(room.game_id, ())):
            return room.game_id
        return super()._xbox_join_target(context, room)

    def _join_xbox_game(self, context, game, userset, fields):
        owner = self._context_for_user(game.owner_id)
        if not self.peer.owns_context(owner):
            reply = super()._join_xbox_game(context, game, userset, fields)
            return self._joined_roster(context, game, reply)
        # Reuse the PC owner's admission and ONLN/GSET roster transaction.
        # The Xbox itself expects native GJOI +who, with the LAN session.
        reply = self.peer.admit_xbox(context, game, fields.get('PASS', ''))
        if reply.reason not in ('game_joined', 'game_joined_repeat'):
            return self.peer._reject_join()
        if reply.reason == 'game_joined':
            clock = xbox_lobby_heartbeat()
            for player in (owner, context):
                if player.send_wire:
                    player.send_wire(clock)
        return self._xbox_join_reply(context, game)

    def _mw_game_fields(self, game, **kwargs):
        if self.peer.owns_context(self._context_for_user(game.owner_id)):
            # Use the Xbox LAN game profile only on the Xbox wire.
            game = copy(game)
            viewer = self._context_for_user(kwargs.get("viewer_id") or game.owner_id)
            game.capacity = min(game.capacity, getattr(viewer, "mw_guest_limit", 2))
            game.sysflags = '262144'  # Xbox LAN GCRE SYSFLAGS
            game.custflags = '0'
        return super()._mw_game_fields(game, **kwargs)

    def _roster_prefix(self, viewer, game, guest_id):
        guest = self._context_for_user(guest_id)
        if (getattr(guest,'mw_platform',None) == PC_NAME
                and guest.lobby_game_id == game.game_id
                and guest_id in viewer.mw_staged_onln_target_ids.get(game.game_id, set())):
            # The Xbox initializes its UDP peer from the G=0 membership
            # before the updated +mgm. Stage only after the PC
            # passes GJOI (including any room password).
            staged = copy(guest)
            staged.lobby_game_id = 0
            # A busy PC may never have received an idle heartbeat.
            # Set both clocks from one UTC sample before Xbox can see
            # its new peer and issue an absolute EGT deadline.
            clock = xbox_lobby_heartbeat()
            if self._user_id(viewer) == game.owner_id and (not guest.send_wire or not guest.send_wire(clock)):
                log.warning('mixed PC clock send failed game=%d',game.game_id)
            log.debug('mixed Xbox roster game=%d', game.game_id)
            return (clock, self._xbox_user_frame(staged,game, viewer_id=self._user_id(viewer)),
                    self._mw_usm_frame(staged,game=game))
        return ()


class Guest(ClassicPolicy, PCGuest):
    def _mw_echo_member_state(self, context, game):
        if super()._mw_echo_member_state(context, game):
            return True
        # The PC owner reads CE from its own room member to start the
        # countdown. Xbox guests need not send the PC ready marker first.
        uid = self._user_id(context)
        if uid != game.owner_id or game.state != SessionState.OPEN or not self.owns_context(context):
            return False
        state = self._mw_ready_state(game).auxiliary.get(uid)
        return bool(state and state.get("CE") and any(
            self.peer.owns_context(self._context_for_user(peer))
            for peer in game.participants - {uid}
        ))

    def admit_xbox(self, context, game, password):
        # The accepted userset is authoritative. Never fall back to a
        # similarly named game if the host retires this one during GJOI.
        return super()._dispatch_game_join(context, {'IDENT': str(game.game_id), 'PASS': password})

    def _mw_native_join_reply(self, context):
        return self.peer.owns_context(context)

    def _mw_accepts_room(self, room, user_id):
        return self.peer.room_fits(room, user_id)

    def _mw_game_fields(self, game, **kwargs):
        fields = super()._mw_game_fields(game, **kwargs)
        viewer = kwargs.get('viewer_id') or game.owner_id
        addresses = getattr(game, 'mw_peer_addresses', {})
        if not addresses:
            return fields
        overrides = {}
        for index, uid in enumerate(game.ordered_participants()):
            addr = addresses.get((viewer, uid))
            if addr:
                overrides[f'ADDR{index}'] = overrides[f'LADDR{index}'] = addr
        return tuple((key, overrides.get(key, value)) for key, value in fields)

    def _mw_online_address(self, viewer, target):
        if target and viewer.lobby_game_id and viewer.lobby_game_id == target.lobby_game_id:
            game = self.sessions.get_game(target.lobby_game_id)
            pair = (self._user_id(viewer), self._user_id(target))
            addr = getattr(game, 'mw_peer_addresses', {}).get(pair)
            if addr:
                return addr, ''
        return super()._mw_online_address(viewer, target)

    def for_viewer(self, viewer, frames):
        # Xbox publishes presence at UJOI. A PC host must only see the
        # guest after GJOI has checked the game password and reserved a slot.
        if len(frames) == 2 and frames[0][:4] == b'+usr' and frames[1][:4] == b'+usm':
            game = self._viewer_game(viewer)
            if game:
                member = self._mw_context_for_member(Frame.decode_one(frames[0])[0].fields().get('I'))
                if member is None or self._user_id(member) not in game.participants:
                    return ()
        return super().for_viewer(viewer, frames)

    # Both platforms allocate room IDs under the same userset lock.
    @property
    def _next_userset_id(self):
        return self.peer._next_userset_id if hasattr(self, 'peer') else 1

    @_next_userset_id.setter
    def _next_userset_id(self, value):
        if hasattr(self, 'peer'):
            self.peer._next_userset_id = value

    def _mw_context_for_callback(self, fields):
        ctx = super()._mw_context_for_callback(fields)
        if self.owns_context(ctx):
            return ctx

    def _xbox_owner(self, uid):
        return self.peer.owns_context(self._context_for_user(uid))

    def retry_after_session(self, game):
        """Rearm each waiting PC once both GSET and its ugam have been sent."""
        with self._usersets_lock:
            if not game.mw_xbox_published.is_set():
                return
            waiting = getattr(game, 'mw_pending_pc_retries', {})
            game.mw_pending_pc_retries = {}
        for uid, guest in waiting.items():
            self._retry_guest(game, uid, guest)

    def _retry_guest(self, game, uid, guest):
        with self._usersets_lock:
            room = self._usersets.get(guest.userset_id)
            if (not room or room.game_id != game.game_id or uid not in (room.members or set())
                    or room.owner_id != game.owner_id or guest.lobby_game_id or guest.close_requested):
                return
        host = self._context_for_user(game.owner_id)
        if (self.sessions.get_game(game.game_id) is not game or game.state != SessionState.OPEN
                or self._context_for_user(uid) is not guest or not guest.send_wire
                or not host or host.close_requested or host.lobby_game_id != game.game_id):
            return
        if guest.send_wire(self._mw_usm_frame(host,game=game,display_game_id=game.game_id)):
            guest.send_wire(self._mw_userset_frame('+ust',room))

    def _join_target(self, context, uid, room):
        returning = uid in self._mw_postrace_handoff_returners.get(room.game_id, ())
        if room.game_id == context.lobby_game_id or (not context.lobby_game_id and returning):
            return room.game_id
        return context.mw_userset_staged_game_id

    def _dispatch_game_join(self, context, fields):
        uid = self._user_id(context)
        room, staged = self._staged_room(context, uid)
        if not room or not self._xbox_owner(room.owner_id):
            try:
                gid = int(fields.get('IDENT', fields.get('GAME', 0)) or 0)
            except (ValueError,TypeError):
                gid = 0
            target = self.sessions.get_game(gid) if gid else None
            if target is None:
                name = fields.get('NAME','').strip().casefold()
                target = next((g for g in self.sessions.list_games() if g.name.casefold() == name), None)
            if not target or not self._xbox_owner(target.owner_id):
                return super()._dispatch_game_join(context, fields)
            return self._reject_join()
        game = self.sessions.get_game(staged) if staged else None
        host = self._context_for_user(game.owner_id) if game else None
        # Classic answers an early return with the reserved 'ugam' marker,
        # then rearms the guest after the owner creates the replacement.
        early = (game and game.state in (SessionState.ACTIVE, SessionState.FINISHED)
                 and context.mw_postrace_return_pending and context.lobby_game_id == staged
                 and uid in game.participants)
        if (not game or not self.peer.owns_context(host)
                or (game.state != SessionState.OPEN and not early)):
            return self._reject_join()
        published = getattr(game, 'mw_xbox_published', None)
        if not early and published is not None and not published.is_set():
            # Only the returning PC's connection waits. The owner is served
            # by its own TCP worker. Never hold a shared lobby or UDP lock.
            log.debug('mixed PC waiting for Xbox session game=%d', staged)
            ready = published.wait(SESSION_PUBLISH_TIMEOUT)
            with self._usersets_lock:
                still_member = (self._usersets.get(context.userset_id) is room
                                and room.game_id == staged and uid in (room.members or set()))
            if (not still_member or context.close_requested
                    or self._context_for_user(uid) is not context
                    or self._context_for_user(game.owner_id) is not host or host.close_requested
                    or self.sessions.get_game(staged) is not game or game.state != SessionState.OPEN):
                return self._reject_join()
            if not ready:
                log.info('mixed Xbox session timeout game=%d', staged)
                def remember_retry():
                    with self._usersets_lock:
                        if not hasattr(game, 'mw_pending_pc_retries'):
                            game.mw_pending_pc_retries = {}
                        game.mw_pending_pc_retries[uid] = context
                    self.retry_after_session(game)
                unavailable = Frame('gjoi', b'\0', reserved=MW_GJOI_UNAVAILABLE_RESERVED).encode()
                return ClassicPreloginReply((unavailable,), 'game_join_unavailable_postrace',
                                            after_send=remember_retry)
        reply = self._join_xbox(context, fields, game)
        return self._joined_roster(context, game, reply)


def attach(app, xbox):
    resolver = app.mw.prelogin.endpoint_resolver
    guest = attach_views(app, xbox, Host, Guest)
    guest.peer.pc_hosts = app.settings.mw_crossplay_pc_host
    guest.set_endpoint_resolver(resolver)
    return guest
