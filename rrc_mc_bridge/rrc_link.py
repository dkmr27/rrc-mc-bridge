"""Minimal RRC client: one RNS link to an rrcd hub, joined to the mapped rooms.

Runs in its own thread (RNS is callback/thread based). Incoming room messages are
handed to `on_message(env)`; the caller is responsible for moving them to its own
thread/loop. The client never announces its identity and never sends anything
except HELLO, JOIN, PONG and the MSGs the bridge asks for.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import cbor2
import RNS

from .text import truncate_bytes

log = logging.getLogger(__name__)

# RRC protocol constants (match rrcd/constants.py)
RRC_VERSION = 1
K_V, K_T, K_ID, K_TS, K_SRC, K_ROOM, K_BODY, K_NICK, K_DST = range(9)
T_HELLO, T_WELCOME = 1, 2
T_JOIN, T_JOINED, T_PART, T_PARTED = 10, 11, 12, 13
T_MSG, T_NOTICE, T_ACTION = 20, 21, 22
T_PING, T_PONG = 30, 31
T_ERROR = 40
B_WELCOME_LIMITS = 3
B_LIMIT_MAX_MSG_BODY_BYTES = 2

BACKOFF_START_S = 10.0
BACKOFF_MAX_S = 300.0
BACKOFF_RESET_AFTER_S = 600.0
STEP_TIMEOUT_S = 30.0


def load_or_create_identity(path: Path) -> RNS.Identity:
    path = Path(path)
    if path.exists():
        ident = RNS.Identity.from_file(str(path))
        if ident is None:
            raise RuntimeError(f"could not load identity from {path}")
        return ident
    path.parent.mkdir(parents=True, exist_ok=True)
    ident = RNS.Identity()
    ident.to_file(str(path))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    log.info("Created new bridge identity %s at %s", RNS.prettyhexrep(ident.hash), path)
    return ident


def envelope(msg_type: int, src: bytes, *, room=None, body=None, nick=None) -> dict:
    env = {K_V: RRC_VERSION, K_T: msg_type, K_ID: os.urandom(8), K_TS: int(time.time() * 1000), K_SRC: src}
    if room is not None:
        env[K_ROOM] = room
    if body is not None:
        env[K_BODY] = body
    if nick is not None:
        env[K_NICK] = nick
    return env


class RrcClient:
    def __init__(
        self,
        *,
        identity: RNS.Identity,
        hub_hash: bytes,
        rooms: list[str],
        nick: str,
        on_message: Callable[[dict], None],
        client_name: str = "rrc-mc-bridge",
    ):
        self.identity = identity
        self.hub_hash = hub_hash
        self.rooms = list(rooms)
        self.nick = nick
        self.on_message = on_message
        self.client_name = client_name

        self.max_body_bytes = 350
        self._link: RNS.Link | None = None
        self._welcomed = threading.Event()
        self._established = threading.Event()
        self._closed = threading.Event()
        self._stop = threading.Event()
        self._send_lock = threading.Lock()

    @property
    def own_hash(self) -> bytes:
        return self.identity.hash

    @property
    def ready(self) -> bool:
        link = self._link
        return link is not None and link.status == RNS.Link.ACTIVE and self._welcomed.is_set()

    # ---- lifecycle ---------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()
        link = self._link
        if link is not None:
            try:
                link.teardown()
            except Exception:
                pass

    def run(self) -> None:
        """Connect, stay connected, reconnect with backoff. Blocks until stop()."""
        delay = BACKOFF_START_S
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._session()
            except Exception as e:
                log.warning("RRC session ended: %s", e)
            finally:
                self._teardown()
            if self._stop.is_set():
                break
            if time.monotonic() - started >= BACKOFF_RESET_AFTER_S:
                delay = BACKOFF_START_S
            log.info("RRC reconnect in %.0f s", delay)
            self._stop.wait(delay)
            delay = min(delay * 2, BACKOFF_MAX_S)

    def _session(self) -> None:
        hub = RNS.prettyhexrep(self.hub_hash)
        if not RNS.Transport.has_path(self.hub_hash):
            log.info("Requesting path to hub %s", hub)
            RNS.Transport.request_path(self.hub_hash)
            deadline = time.monotonic() + STEP_TIMEOUT_S
            while not RNS.Transport.has_path(self.hub_hash):
                if self._stop.wait(0.5) or time.monotonic() > deadline:
                    raise RuntimeError(f"no path to hub {hub}")

        hub_identity = RNS.Identity.recall(self.hub_hash)
        if hub_identity is None:
            raise RuntimeError(f"hub identity for {hub} not known yet")
        dest = RNS.Destination(hub_identity, RNS.Destination.OUT, RNS.Destination.SINGLE, "rrc", "hub")
        if dest.hash != self.hub_hash:
            raise RuntimeError(f"{hub} is not an rrc.hub destination; check [rrc] hub_hash")

        self._established.clear()
        self._closed.clear()
        self._welcomed.clear()
        link = RNS.Link(dest, established_callback=self._on_established, closed_callback=self._on_closed)
        self._link = link

        if not self._wait(self._established):
            raise RuntimeError("link not established")
        log.info("Link to hub %s established; identifying", hub)
        link.identify(self.identity)
        link.set_packet_callback(self._on_packet)
        self._send(envelope(T_HELLO, self.own_hash, nick=self.nick,
                            body={0: self.client_name, 1: "0.1.0", 2: {}}))

        if not self._wait(self._welcomed):
            raise RuntimeError("no WELCOME from hub")
        for room in self.rooms:
            self._send(envelope(T_JOIN, self.own_hash, room=room))
            log.info("Joining room %s", room)

        while not self._stop.is_set() and not self._closed.is_set():
            self._closed.wait(1.0)
        if self._closed.is_set():
            raise RuntimeError("link closed")

    def _wait(self, ev: threading.Event) -> bool:
        deadline = time.monotonic() + STEP_TIMEOUT_S
        while not ev.is_set():
            if self._stop.is_set() or self._closed.is_set() or time.monotonic() > deadline:
                return False
            ev.wait(0.5)
        return True

    def _teardown(self) -> None:
        link, self._link = self._link, None
        self._welcomed.clear()
        if link is not None and link.status != RNS.Link.CLOSED:
            try:
                link.teardown()
            except Exception:
                pass

    # ---- RNS callbacks (RNS threads) ---------------------------------------

    def _on_established(self, link: RNS.Link) -> None:
        self._established.set()

    def _on_closed(self, link: RNS.Link) -> None:
        self._closed.set()

    def _on_packet(self, data: bytes, packet) -> None:
        try:
            env = cbor2.loads(data)
        except Exception:
            log.debug("Undecodable packet from hub (%d bytes)", len(data))
            return
        if not isinstance(env, dict):
            return
        t = env.get(K_T)
        if t == T_WELCOME:
            body = env.get(K_BODY)
            if isinstance(body, dict):
                limits = body.get(B_WELCOME_LIMITS)
                if isinstance(limits, dict):
                    mb = limits.get(B_LIMIT_MAX_MSG_BODY_BYTES)
                    if isinstance(mb, int) and mb > 0:
                        self.max_body_bytes = mb
                log.info("WELCOME from hub %r", body.get(0))
            self._welcomed.set()
        elif t == T_PING:
            self._send(envelope(T_PONG, self.own_hash, body=env.get(K_BODY)))
        elif t == T_ERROR:
            log.warning("Hub ERROR room=%r: %r", env.get(K_ROOM), env.get(K_BODY))
        elif t == T_JOINED:
            log.debug("JOINED room %r", env.get(K_ROOM))
        elif t in (T_MSG, T_ACTION, T_NOTICE):
            try:
                self.on_message(env)
            except Exception:
                log.exception("on_message failed")

    # ---- sending -----------------------------------------------------------

    def _send(self, env: dict) -> bool:
        link = self._link
        if link is None or link.status != RNS.Link.ACTIVE:
            return False
        payload = cbor2.dumps(env)
        if len(payload) > link.mdu:
            return False
        with self._send_lock:
            try:
                RNS.Packet(link, payload).send()
                return True
            except Exception as e:
                log.warning("RRC send failed: %s", e)
                return False

    def send_msg(self, room: str, body: str, nick: str) -> bool:
        """Send one MSG. Body is cut to the hub limit and the link MDU."""
        if not self.ready:
            return False
        body = truncate_bytes(body, self.max_body_bytes)
        env = envelope(T_MSG, self.own_hash, room=room, body=body, nick=nick)
        link = self._link
        if link is not None:
            over = len(cbor2.dumps(env)) - link.mdu
            if over > 0:
                env[K_BODY] = truncate_bytes(body, len(body.encode("utf-8")) - over - 4)
        return self._send(env)
