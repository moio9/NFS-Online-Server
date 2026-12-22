"""Construct an Xbox lobby against the existing Classic account services."""
from dataclasses import replace
import ipaddress

from classic.app import ClassicOnlineApplication, MW_PRELOGIN
from classic.core.catalog import GameId
from classic.core.config import ClassicGameSettings, Endpoint, ServerSettings
from classic.ea.ranking import ClassicRankingStore
from classic.games.most_wanted.xbox360.auth import create_auth_service
from classic.games.most_wanted.xbox360.clock import xbox_lobby_heartbeat
from classic.games.most_wanted.xbox360.lobby import XboxPrelogin
from classic.protocols.runtime import ClassicGameRuntime
from classic.mw_mix.views import RestrictedCommands


class NativeXboxLobby(RestrictedCommands, XboxPrelogin):
    """Use only the authenticated Xbox socket for requests through the gateway."""
    role = "xbox"


def create_runtime(settings, *, bind_ip="127.0.0.1", directory_port=30960, lobby_port=10901):
    """Standalone Xbox lab, independent of the launcher's MW mode."""
    app = ClassicOnlineApplication(replace(settings, mw_mode="pc"))
    return app, build_xbox(app, bind_ip, directory_port, lobby_port)


def build_xbox(app, bind_ip, directory_port=30960, lobby_port=10901):
    settings = app.settings
    if not ipaddress.ip_address(bind_ip).is_loopback:
        raise ValueError("Xbox service must bind to loopback; use an encrypted tunnel")
    if settings.auth_mode != "password" or not settings.account_db_path or not settings.account_files_path:
        raise ValueError("Xbox service requires password authentication and the shared account database")
    if not (0 <= int(directory_port) <= 65535 and 0 <= int(lobby_port) <= 65535):
        raise ValueError("invalid Xbox service port")
    # Xbox stat fields are not yet reconciled with the PC schema. Keep these
    # experiments in memory until the wire mapping and results are verified.
    xbox_ranking = ClassicRankingStore()
    bootstrap = Endpoint(bind_ip, int(directory_port))
    lobby = Endpoint(bind_ip, int(lobby_port))
    xbox_prelogin_profile = replace(MW_PRELOGIN, lobby_heartbeat_wire=xbox_lobby_heartbeat)
    runtime = ClassicGameRuntime(
        ClassicGameSettings(GameId.MOST_WANTED, bootstrap, bootstrap, lobby, lobby),
        credentials=app.credentials, identities=app.identities, social=app.social,
        ranking=xbox_ranking, auth_factory=create_auth_service, prelogin_profile=xbox_prelogin_profile,
        messenger_public=settings.messenger_public, web_public=settings.web_public,
        max_frame_size=settings.max_frame_size, connection_timeout=settings.connection_timeout,
        directory_ttl=settings.classic_directory_ttl,
        lobby_idle_timeout=settings.classic_lobby_idle_timeout,
        lobby_heartbeat_interval=settings.classic_lobby_heartbeat_interval,
        verify_passwords=True, auto_enroll=False,
        active_sessions=app.mw.active_sessions, live_connections=app.live_connections,
    )
    lobby_type = NativeXboxLobby if settings.mw_xbox_enabled else XboxPrelogin
    runtime.prelogin = lobby_type(
        runtime.auth, profile=xbox_prelogin_profile, control_endpoint=settings.messenger_public,
        web_endpoint=settings.web_public, sessions=runtime.sessions,
        ranking=xbox_ranking, social=app.social,
    )
    return runtime
