"""Experimental password-backed MW Xbox lobby on loopback only.

The Xbox client needs a local authentication bridge. For remote use, forward
these ports through an authenticated encrypted tunnel. This separate runtime
does not yet provide Internet race relay or PC/Xbox cross-platform rooms.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path
import signal
from threading import Event

from classic.core.config import ServerSettings
from .original_host import OriginalHostBridge
from .runtime import create_runtime


def main():
    root = Path(__file__).resolve().parents[5]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(root / "config" / "server.toml"))
    parser.add_argument("--bind-ip", default="127.0.0.1")
    parser.add_argument("--directory-port", type=int, default=30960)
    parser.add_argument("--lobby-port", type=int, default=10901)
    parser.add_argument("--backend", choices=("python", "original"), default="python",
                        help="choose the room backend; original requires a separate LAN DLL host")
    parser.add_argument("--original-listen-ip", default="127.0.0.9",
                        help="loopback address exposed by the original DLL bridge")
    parser.add_argument("--original-dll-ip", default="127.0.0.1")
    parser.add_argument("--original-dll-port", type=int, default=9900)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    settings = ServerSettings.load(args.config, games="mw")
    _app, runtime = create_runtime(settings, bind_ip=args.bind_ip,
                                   directory_port=args.directory_port, lobby_port=args.lobby_port)
    done = Event()
    signal.signal(signal.SIGINT, lambda *_: done.set())
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    original = None
    if args.backend == "original":
        if args.original_listen_ip == args.bind_ip:
            parser.error("--original-listen-ip must differ from --bind-ip")
        original = OriginalHostBridge(args.original_listen_ip, args.bind_ip, args.original_dll_ip,
                                      directory_port=args.directory_port, lobby_port=args.lobby_port,
                                      dll_port=args.original_dll_port)
    runtime.start()
    try:
        if original is None:
            done.wait()
        else:
            asyncio.run(_serve_original_until_stopped(original, done))
    finally:
        runtime.stop()


async def _serve_original_until_stopped(original, done):
    task = asyncio.create_task(original.serve())
    try:
        while not done.is_set():
            if task.done():
                await task  # Surface listener errors instead of running half a stack.
                return
            await asyncio.sleep(0.2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    main()
