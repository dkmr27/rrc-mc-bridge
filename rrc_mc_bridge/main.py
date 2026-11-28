"""Entry point: wires the companion client, the RRC client and the bridge core."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import threading

from . import __version__
from .bridge import Bridge
from .config import Config, ConfigError, load, scope_key
from .meshcore_link import ChannelMessage, ChannelSpec, CompanionClient, CompanionError

log = logging.getLogger("rrc_mc_bridge")

BACKOFF_START_S = 10.0
BACKOFF_MAX_S = 300.0
STATS_EVERY_S = 600.0


async def mesh_session(cfg: Config, client: CompanionClient, bridge: Bridge, ready: asyncio.Event) -> None:
    await client.connect()
    node_name = await client.start()
    log.info("Companion connected at %s:%d, node_name %r", cfg.mc_host, cfg.mc_port, node_name)
    bridge.set_mesh_node_name(node_name)

    for m in cfg.mappings:
        await client.set_channel(ChannelSpec(m.slot, m.channel_name, m.secret))
        log.info("Channel slot %d = %s (%s) <-> room %s [%s]", m.slot, m.channel_name,
                 m.channel_type, m.room, m.direction)

    await client.set_path_hash_bytes(cfg.path_hash_bytes)
    log.info("Path hash width set to %d byte(s)", cfg.path_hash_bytes)

    if cfg.scope:
        await client.set_scope(cfg.scope, scope_key(cfg.scope))
        log.info("Flood scope set to %s", cfg.scope)
    elif cfg.require_scope:  # config.parse already refuses this; belt and braces
        raise CompanionError("require_scope is set but no scope configured")

    dropped = await client.drain_backlog()
    if dropped:
        log.info("Discarded %d message(s) queued before connect", dropped)

    async def on_msg(msg: ChannelMessage) -> None:
        bridge.handle_mesh(msg)

    ready.set()
    try:
        await client.receive_loop(on_msg)
    finally:
        ready.clear()


async def mesh_forever(cfg: Config, client: CompanionClient, bridge: Bridge, ready: asyncio.Event,
                       stop: asyncio.Event) -> None:
    delay = BACKOFF_START_S
    while not stop.is_set():
        started = asyncio.get_running_loop().time()
        try:
            await mesh_session(cfg, client, bridge, ready)
        except (CompanionError, OSError, asyncio.TimeoutError) as e:
            log.warning("Companion session ended: %s", e)
        finally:
            ready.clear()
            await client.close()
        if stop.is_set():
            break
        if asyncio.get_running_loop().time() - started > 600:
            delay = BACKOFF_START_S
        log.info("Companion reconnect in %.0f s", delay)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), delay)
        delay = min(delay * 2, BACKOFF_MAX_S)


async def stats_forever(bridge: Bridge, stop: asyncio.Event) -> None:
    while not stop.is_set():
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), STATS_EVERY_S)
        log.info("stats: %s | %s", bridge.status_line(), dict(sorted(bridge.stats.items())))


async def run(cfg: Config, rnsconfig: str | None) -> int:
    import RNS  # imported late so --check works without a Reticulum instance

    from .rrc_link import RrcClient, load_or_create_identity

    # Only ever attach to a running rnsd. Never bring up interfaces of our own:
    # that could start transmitting on whatever the Reticulum config enables.
    try:
        RNS.Reticulum(configdir=rnsconfig, loglevel=RNS.LOG_WARNING, require_shared_instance=True)
    except (SystemExit, Exception) as e:
        log.error("No shared Reticulum instance (is rnsd running?): %s", e)
        return 3
    identity = load_or_create_identity(cfg.identity_path)
    log.info("Bridge RRC identity %s", RNS.prettyhexrep(identity.hash))

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    mesh_ready = asyncio.Event()
    client = CompanionClient(cfg.mc_host, cfg.mc_port)

    async def mesh_send(slot: int, text: str) -> bool:
        if not mesh_ready.is_set():
            return False
        try:
            await client.send_channel_text(slot, text)
            return True
        except (CompanionError, OSError, asyncio.TimeoutError) as e:
            log.warning("Mesh send failed: %s", e)
            return False

    bridge: Bridge | None = None

    def on_rrc_message(env: dict) -> None:  # RNS thread
        def schedule() -> None:
            if bridge is not None:
                asyncio.ensure_future(bridge.handle_rrc(env))
        loop.call_soon_threadsafe(schedule)

    rrc = RrcClient(identity=identity, hub_hash=cfg.hub_hash, rooms=[m.room for m in cfg.mappings],
                    nick=cfg.nick, on_message=on_rrc_message)
    bridge = Bridge(cfg, mesh_send=mesh_send, rrc_send=rrc.send_msg, own_rrc_hash=identity.hash)

    if cfg.dry_run:
        log.warning("DRY-RUN: nothing will be sent to either network. Set dry_run = false to go live.")

    rrc_thread = threading.Thread(target=rrc.run, name="rrc-client", daemon=True)
    rrc_thread.start()

    with contextlib.suppress(NotImplementedError):  # not available on Windows
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)

    tasks = [
        asyncio.create_task(mesh_forever(cfg, client, bridge, mesh_ready, stop)),
        asyncio.create_task(stats_forever(bridge, stop)),
    ]
    try:
        await stop.wait()
    finally:
        log.info("Shutting down; %s", bridge.status_line())
        rrc.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.close()
        rrc_thread.join(timeout=5)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rrc-mc-bridge", description="MeshCore channel <-> rrcd room chat bridge")
    ap.add_argument("-c", "--config", default="~/.rrc-mc-bridge/config.toml")
    ap.add_argument("--rnsconfig", default=None, help="Reticulum config dir (default: RNS default)")
    ap.add_argument("--log-level", default="INFO")
    ap.add_argument("--check", action="store_true", help="validate the config and exit")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load(args.config)
    except FileNotFoundError:
        log.error("Config file not found: %s", args.config)
        return 2
    except ConfigError as e:
        log.error("Config error: %s", e)
        return 2

    if args.check:
        mode = "dry-run" if cfg.dry_run else "LIVE"
        print(f"Config OK ({mode}); scope={cfg.scope or 'NONE'}; path hash {cfg.path_hash_bytes} byte(s); "
              f"{len(cfg.mappings)} mapping(s):")
        for m in cfg.mappings:
            print(f"  slot {m.slot}: {m.channel_name} ({m.channel_type}) <-> room {m.room} [{m.direction}]")
        return 0
    if not cfg.enabled:
        log.warning("enabled = false in config; exiting without connecting")
        return 0
    if not cfg.mappings:
        log.error("No [[bridge]] mappings configured; nothing to do")
        return 2

    try:
        return asyncio.run(run(cfg, args.rnsconfig))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
