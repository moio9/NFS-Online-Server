"""Loopback backend for the Xbox client's WSS reverse proxy."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
import logging
import socket
from threading import Thread

from classic.core.config import Endpoint
from classic.mw_mix.address import CHANNELS

log = logging.getLogger(__name__)
BASE = "/api/carbon-transport/mw-"
MAX_DATAGRAM = 4096


class XboxGateway:
    """Only the fixed MW endpoints are reachable through this adapter."""

    def __init__(self, port: int, xbox, web, *, crossplay: bool):
        self.port = port
        self.xbox = xbox
        self.web = web
        self.crossplay = crossplay
        self.connections = 0
        self._thread: Thread | None = None

    def start(self) -> None:
        ready = Future()

        def run():
            try:
                asyncio.run(self._serve(ready))
            except Exception as exc:
                if not ready.done():
                    ready.set_exception(exc)
                else:
                    log.exception("MW Xbox gateway stopped unexpectedly")

        self._thread = Thread(target=run, name="mw-xbox-ws", daemon=True)
        self._thread.start()
        self.port = ready.result()
        log.info("MW Xbox WebSocket backend listening on 127.0.0.1:%d", self.port)

    async def _serve(self, ready: Future) -> None:
        try:
            from websockets.asyncio.server import serve
        except ImportError as exc:
            raise RuntimeError("MW Xbox requires websockets. Install requirements-xbox.txt") from exc
        self._loop = asyncio.get_running_loop()
        self._done = asyncio.Event()
        async with serve(
            self.handle, "127.0.0.1", self.port, origins=[None], compression=None,
            max_size=65537, max_queue=16, close_timeout=2,
        ) as server:
            ready.set_result(server.sockets[0].getsockname()[1])
            await self._done.wait()

    def stop(self) -> None:
        if self._thread and self._thread.is_alive():
            self._loop.call_soon_threadsafe(self._done.set)
            self._thread.join()
        self._thread = None

    async def handle(self, ws) -> None:
        from websockets.exceptions import ConnectionClosed

        path = ws.request.path
        if not path.startswith(BASE) or self.connections >= 72:
            return await ws.close(1008)
        route = path[len(BASE):]
        if route == "pair-health":
            await ws.send(b"MWPAIR1")
            return
        directory = self.xbox.bootstrap_listener.bound_endpoint
        lobby = self.xbox.lobby_listener.bound_endpoint
        web = self.web.bound_endpoint
        if web.host == "0.0.0.0":
            web = Endpoint("127.0.0.1", web.port)
        targets = {"xbox-dir": directory, "xbox-lobby": lobby, "pair-web": web}
        # Native Xbox routes transport raw TCP. The crossplay launcher adds
        # a channel prefix and carries race traffic on its lobby connection.
        raw = route in ("directory", "lobby", "web")
        if not self.crossplay:
            targets.update(directory=directory, lobby=lobby, web=web)
        if route not in targets:
            return await ws.close(1008)
        self.connections += 1
        try:
            await self._forward(ws, targets[route], raw, self.crossplay and route == "xbox-lobby")
        except (ConnectionClosed, OSError, asyncio.TimeoutError):
            pass
        finally:
            self.connections -= 1

    async def _forward(self, ws, target: Endpoint, raw: bool, race: bool) -> None:
        remote = (target.host, target.port)
        reader, writer = await asyncio.wait_for(asyncio.open_connection(*remote), 4)
        udp = None
        peer = writer.get_extra_info("sockname")[:2]
        channels = CHANNELS[:1]
        if race and ws.request.headers.get_all("X-MW-Peers") == [str(len(CHANNELS))]:
            channels = CHANNELS
        tasks = []
        loop = asyncio.get_running_loop()

        async def receive():
            async for data in ws:
                if not isinstance(data, bytes) or not data:
                    return
                if raw:
                    writer.write(data)
                elif len(data) > 1 and data[:1] == b"T":
                    writer.write(data[1:])
                elif data[:1] in channels and 1 < len(data) <= MAX_DATAGRAM + 1:
                    # Only crossplay mode relays race traffic. Native Xbox clients
                    # can still send a probe while negotiating a direct link.
                    if udp:
                        await loop.sock_sendall(udp, data)
                    continue
                else:
                    return
                await writer.drain()

        async def send_tcp():
            while data := await reader.read(32768):
                await ws.send(data if raw else b"T" + data)

        async def send_udp():
            while True:
                data = await loop.sock_recv(udp, MAX_DATAGRAM + 2)
                if data[:1] in channels and 1 < len(data) <= MAX_DATAGRAM + 1:
                    await ws.send(data)

        try:
            if race:
                # The relay matches each authenticated TCP peer by IP and port.
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                udp.setblocking(False)
                udp.bind(peer)
                self.xbox.prelogin.set_channels(peer, channels)
                udp.connect(remote)
                tasks.append(asyncio.create_task(send_udp()))
            tasks.extend((asyncio.create_task(receive()), asyncio.create_task(send_tcp())))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if udp:
                self.xbox.prelogin.set_channels(peer, ())
                udp.close()
            writer.close()
            await writer.wait_closed()
