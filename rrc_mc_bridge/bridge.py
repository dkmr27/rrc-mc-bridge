"""Bridge core: decides what crosses between the networks. No network code here.

Both directions run the same short checks: mapping, filter, loop guard, clean,
format, rate limit, send. Anything that fails a check is dropped and counted,
never queued or retried.
"""

from __future__ import annotations

import logging
import time
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path

from .config import Config, Mapping
from .meshcore_link import ChannelMessage
from .ratelimit import DailyCap, Throttle, TokenBucket
from .rrc_link import K_BODY, K_NICK, K_ROOM, K_SRC, K_T, T_MSG
from .text import clean_text, mesh_line, rrc_nick, split_mesh_text

log = logging.getLogger(__name__)

MeshSend = Callable[[int, str], Awaitable[bool]]
RrcSend = Callable[[str, str, str], bool]

DEDUP_SIZE = 512
DEDUP_TTL_S = 600.0
MC_TO_RRC_BURST = 10
MC_TO_RRC_INTERVAL_S = 3.0
CONTROL_PREFIX = "!bridge"


class Bridge:
    def __init__(
        self,
        cfg: Config,
        *,
        mesh_send: MeshSend,
        rrc_send: RrcSend,
        own_rrc_hash: bytes,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.mesh_send = mesh_send
        self.rrc_send = rrc_send
        self.own_rrc_hash = bytes(own_rrc_hash)
        self.clock = clock
        self.stats: Counter[str] = Counter()
        self._seen: OrderedDict[tuple, float] = OrderedDict()
        self._to_mesh = {m.slot: TokenBucket(cfg.burst, cfg.interval_s, clock) for m in cfg.mappings}
        self._to_mesh_cap = {m.slot: DailyCap(cfg.daily_cap, wall_clock) for m in cfg.mappings}
        self._to_rrc = {m.slot: TokenBucket(MC_TO_RRC_BURST, MC_TO_RRC_INTERVAL_S, clock) for m in cfg.mappings}
        self._drop_log = Throttle(60.0, clock)
        self.mesh_node_name = cfg.node_name
        self._bridge_names = {n.lower() for n in (cfg.node_name, *cfg.peer_bridge_names)}
        self._pause_file = Path(cfg.state_dir) / "paused"
        self.paused = self._pause_file.exists()
        if self.paused:
            log.warning("Bridge is PAUSED (state file %s); send '!bridge on' to resume", self._pause_file)

    # ---- helpers -----------------------------------------------------------

    def set_mesh_node_name(self, name: str) -> None:
        """Called after APP_START with the companion's real node name."""
        if name and name != self.cfg.node_name:
            log.warning("Companion node_name is %r but config says %r; using %r for loop checks",
                        name, self.cfg.node_name, name)
        if name:
            self.mesh_node_name = name
            self._bridge_names.add(name.lower())

    def _drop(self, reason: str, detail: str = "") -> None:
        self.stats[f"dropped_{reason}"] += 1
        if reason in ("rate", "cap", "rrc_down", "mesh_down"):
            if self._drop_log.ready(reason):
                log.info("Dropping messages (%s); %d dropped so far",
                         reason, self.stats[f"dropped_{reason}"])
        else:
            log.debug("drop %s %s", reason, detail)

    def _duplicate(self, key: tuple) -> bool:
        now = self.clock()
        while self._seen and (len(self._seen) > DEDUP_SIZE or next(iter(self._seen.values())) < now - DEDUP_TTL_S):
            self._seen.popitem(last=False)
        if key in self._seen:
            return True
        self._seen[key] = now
        return False

    def _set_paused(self, paused: bool) -> None:
        self.paused = paused
        try:
            if paused:
                self._pause_file.parent.mkdir(parents=True, exist_ok=True)
                self._pause_file.write_text("paused\n")
            else:
                self._pause_file.unlink(missing_ok=True)
        except OSError as e:
            log.error("Could not persist pause state: %s", e)

    # ---- MeshCore -> RRC ---------------------------------------------------

    def handle_mesh(self, msg: ChannelMessage) -> None:
        m = self.cfg.mapping_for_slot(msg.slot)
        if m is None:
            return self._drop("unmapped", f"slot {msg.slot}")
        if self.paused or not self.cfg.enabled:
            return self._drop("paused")
        if not m.mc_to_rrc:
            return self._drop("direction")
        if self.clock() - msg.received_at > self.cfg.backlog_max_age_s:
            return self._drop("stale")
        sender, text = split_mesh_text(msg.raw_text)
        if sender.strip().lower() in self._bridge_names:
            return self._drop("loop", sender)
        if self._duplicate((msg.slot, msg.timestamp, msg.raw_text)):
            return self._drop("duplicate")
        text = clean_text(text)
        if not text:
            return self._drop("empty")
        if not self._to_rrc[m.slot].take():
            return self._drop("rate_mc")
        nick = rrc_nick(sender, self.cfg.nick_suffix)
        if self.cfg.dry_run:
            self.stats["dry_run_to_rrc"] += 1
            log.info("[dry-run] mesh %s -> rrc %s: <%s> %s", m.channel_name, m.room, nick, text)
            return
        if self.rrc_send(m.room, text, nick):
            self.stats["bridged_to_rrc"] += 1
            log.info("mesh %s -> rrc %s: %s (%d bytes)", m.channel_name, m.room, nick, len(text.encode()))
        else:
            self._drop("rrc_down")

    # ---- RRC -> MeshCore ---------------------------------------------------

    async def handle_rrc(self, env: dict) -> None:
        if env.get(K_T) != T_MSG:
            return self._drop("not_msg")
        room = env.get(K_ROOM)
        body = env.get(K_BODY)
        src = env.get(K_SRC)
        if not isinstance(room, str) or not isinstance(body, str) or not isinstance(src, (bytes, bytearray)):
            return self._drop("malformed")
        if bytes(src) == self.own_rrc_hash:
            return self._drop("echo")
        m = self.cfg.mapping_for_room(room)
        if m is None:
            return self._drop("unmapped", room)
        stripped = body.strip()
        if stripped.lower().startswith(CONTROL_PREFIX):
            return self._control(m, bytes(src), stripped)
        if stripped.startswith(("/", "!")):
            return self._drop("command")
        if self.paused or not self.cfg.enabled:
            return self._drop("paused")
        if not m.rrc_to_mc:
            return self._drop("direction")
        src_hex = bytes(src).hex()
        if src_hex in self.cfg.rrc_deny or (self.cfg.rrc_allow and src_hex not in self.cfg.rrc_allow):
            return self._drop("access")
        nick = env.get(K_NICK)
        name = nick.strip() if isinstance(nick, str) and nick.strip() else src_hex[:8]
        if name.lower().endswith(self.cfg.nick_suffix.lower()):
            return self._drop("loop", name)
        text = clean_text(body)
        if not text:
            return self._drop("empty")
        line = mesh_line(self.cfg.text_prefix, name, text, self.mesh_node_name)
        # Cheapest checks first; only spend a token when everything else passed.
        if not self._to_mesh[m.slot].take():
            return self._drop("rate")
        if not self._to_mesh_cap[m.slot].take():
            return self._drop("cap")
        if self.cfg.dry_run:
            self.stats["dry_run_to_mesh"] += 1
            log.info("[dry-run] rrc %s -> mesh %s: %s (%d bytes)", m.room, m.channel_name, line,
                     len(line.encode()))
            return
        if await self.mesh_send(m.slot, line):
            self.stats["bridged_to_mesh"] += 1
            log.info("rrc %s -> mesh %s: %s (%d bytes)", m.room, m.channel_name, name, len(line.encode()))
        else:
            self._drop("mesh_down")

    # ---- !bridge control ---------------------------------------------------

    def _control(self, m: Mapping, src: bytes, body: str) -> None:
        self.stats["control"] += 1
        src_hex = src.hex()
        if src_hex not in self.cfg.operators:
            log.info("Ignoring %r from non-operator %s", body, src_hex)
            return
        parts = body.split()
        cmd = parts[1].lower() if len(parts) > 1 else "status"
        if cmd == "off":
            self._set_paused(True)
            reply = "bridge paused (both directions, survives restart)"
            log.warning("Bridge PAUSED by operator %s", src_hex)
        elif cmd == "on":
            self._set_paused(False)
            reply = "bridge resumed"
            log.warning("Bridge RESUMED by operator %s", src_hex)
        elif cmd == "status":
            reply = self.status_line()
        else:
            reply = "usage: !bridge off | on | status"
        if self.cfg.dry_run:
            log.info("[dry-run] reply in %s: %s", m.room, reply)
        else:
            self.rrc_send(m.room, reply, self.cfg.nick)

    def status_line(self) -> str:
        state = "paused" if self.paused else ("dry-run" if self.cfg.dry_run else "running")
        dropped = sum(v for k, v in self.stats.items() if k.startswith("dropped_"))
        return (f"bridge {state}; to mesh {self.stats['bridged_to_mesh']}, "
                f"to rrc {self.stats['bridged_to_rrc']}, dropped {dropped}")
