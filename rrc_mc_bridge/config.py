"""Configuration loading and startup checks.

The bridge refuses to start on any config error. Everything that could make it
send traffic nobody intended has to be spelled out in the TOML file.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

# MeshCore's well-known Public channel secret (PUBLIC_GROUP_PSK in openhop_core).
PUBLIC_CHANNEL_SECRET = base64.b64decode("izOH6cXN6mrJ5e26oRXNcg==")

DIRECTIONS = ("both", "mc_to_rrc", "rrc_to_mc")
CHANNEL_NAME_MAX_BYTES = 31  # 32-byte field, keep a NUL
SCOPE_NAME_MAX_CHARS = 30
RRC_NICK_MAX_BYTES = 32
FIRST_SLOT = 1  # slot 0 is normally the companion's Public channel; never used


class ConfigError(ValueError):
    """Raised when the config is unsafe or incomplete."""


def hashtag_secret(name: str) -> bytes:
    """MeshCore hashtag channel secret: first 16 bytes of sha256("#name")."""
    return hashlib.sha256(name.encode("utf-8")).digest()[:16]


def scope_key(region: str) -> bytes:
    """MeshCore transport (scope) key: first 16 bytes of sha256("#region")."""
    canonical = region if region.startswith("#") else f"#{region}"
    return hashlib.sha256(canonical.encode("ascii")).digest()[:16]


@dataclass(frozen=True)
class Mapping:
    slot: int
    channel_type: str  # "hashtag" | "private"
    channel_name: str
    secret: bytes
    room: str
    direction: str

    @property
    def mc_to_rrc(self) -> bool:
        return self.direction in ("both", "mc_to_rrc")

    @property
    def rrc_to_mc(self) -> bool:
        return self.direction in ("both", "rrc_to_mc")

    @property
    def uses_public_key(self) -> bool:
        return self.secret == PUBLIC_CHANNEL_SECRET


@dataclass(frozen=True)
class Config:
    enabled: bool
    dry_run: bool
    state_dir: Path
    # meshcore
    mc_host: str
    mc_port: int
    node_name: str
    scope: str | None
    require_scope: bool
    text_prefix: str
    peer_bridge_names: tuple[str, ...]
    path_hash_bytes: int
    # rrc
    hub_hash: bytes
    identity_path: Path
    nick: str
    nick_suffix: str
    # limits
    burst: int
    interval_s: float
    daily_cap: int | None
    backlog_max_age_s: float
    # control / access
    operators: frozenset[str]
    rrc_allow: frozenset[str]
    rrc_deny: frozenset[str]
    mappings: tuple[Mapping, ...] = field(default_factory=tuple)

    def mapping_for_slot(self, slot: int) -> Mapping | None:
        for m in self.mappings:
            if m.slot == slot:
                return m
        return None

    def mapping_for_room(self, room: str) -> Mapping | None:
        for m in self.mappings:
            if m.room == room:
                return m
        return None


def _hex_hashes(values, what: str) -> frozenset[str]:
    out = set()
    for v in values or []:
        h = str(v).strip().lower()
        try:
            raw = bytes.fromhex(h)
        except ValueError as e:
            raise ConfigError(f"{what}: {v!r} is not hex") from e
        if len(raw) != 16:
            raise ConfigError(f"{what}: {v!r} must be a full 32-hex-character identity hash")
        out.add(h)
    return frozenset(out)


def _parse_mapping(i: int, raw: dict, slot: int) -> Mapping:
    where = f"[[bridge]] #{i + 1}"
    ch = raw.get("channel")
    if not isinstance(ch, dict):
        raise ConfigError(f"{where}: missing channel = {{ type = ..., name = ... }}")
    ctype = ch.get("type")
    name = str(ch.get("name", "")).strip()
    if ctype not in ("hashtag", "private"):
        raise ConfigError(
            f"{where}: channel type must be 'hashtag' or 'private' (there is no 'public' type)"
        )
    if not name:
        raise ConfigError(f"{where}: channel name is empty")
    if len(name.encode("utf-8")) > CHANNEL_NAME_MAX_BYTES:
        raise ConfigError(f"{where}: channel name longer than {CHANNEL_NAME_MAX_BYTES} bytes")
    if name.lower() == "public":
        raise ConfigError(f"{where}: the channel name 'Public' is reserved; pick another name")

    if ctype == "hashtag":
        if not name.startswith("#") or len(name) < 2:
            raise ConfigError(f"{where}: hashtag channel names start with '#', e.g. '#rrc-test'")
        if "secret" in ch:
            raise ConfigError(f"{where}: hashtag channels derive their secret; remove 'secret'")
        secret = hashtag_secret(name)
    else:
        sec = str(ch.get("secret", "")).strip()
        try:
            secret = bytes.fromhex(sec)
        except ValueError as e:
            raise ConfigError(f"{where}: private channel secret is not hex") from e
        if len(secret) != 16:
            raise ConfigError(f"{where}: private channel secret must be 32 hex characters")

    room = str(raw.get("room", "")).strip().lower()
    if not room:
        raise ConfigError(f"{where}: room is empty")
    direction = raw.get("direction", "both")
    if direction not in DIRECTIONS:
        raise ConfigError(f"{where}: direction must be one of {', '.join(DIRECTIONS)}")
    slot = int(raw.get("slot", slot))
    if slot < FIRST_SLOT or slot > 39:
        raise ConfigError(f"{where}: slot must be 1..39 (slot 0 is never used)")
    return Mapping(slot, ctype, name, secret, room, direction)


def parse(data: dict, *, base_dir: Path | None = None) -> Config:
    mc = data.get("meshcore", {})
    rrc = data.get("rrc", {})
    lim = data.get("limits", {})
    ctl = data.get("control", {})
    acc = data.get("access", {})

    node_name = str(mc.get("node_name", "rrc-bridge")).strip()
    if not node_name:
        raise ConfigError("[meshcore] node_name is empty")

    scope = mc.get("scope")
    scope = str(scope).strip() if scope else None
    require_scope = bool(mc.get("require_scope", True))
    if scope:
        if len(scope) > SCOPE_NAME_MAX_CHARS:
            raise ConfigError(f"[meshcore] scope longer than {SCOPE_NAME_MAX_CHARS} characters")
        try:
            scope.encode("ascii")
        except UnicodeEncodeError as e:
            raise ConfigError("[meshcore] scope must be ASCII") from e
    elif require_scope:
        raise ConfigError(
            "[meshcore] require_scope is true but no scope is set. "
            "Set scope = \"#your-region\" (recommended) or require_scope = false."
        )

    path_hash_bytes = mc.get("path_hash_bytes", 2)
    if not isinstance(path_hash_bytes, int) or isinstance(path_hash_bytes, bool) or path_hash_bytes not in (1, 2, 3):
        raise ConfigError("[meshcore] path_hash_bytes must be 1, 2 or 3")

    hub_hex = str(rrc.get("hub_hash", "")).strip().replace("<", "").replace(">", "")
    try:
        hub_hash = bytes.fromhex(hub_hex)
    except ValueError as e:
        raise ConfigError("[rrc] hub_hash is not hex") from e
    if len(hub_hash) != 16:
        raise ConfigError("[rrc] hub_hash must be the hub's 32-hex-character destination hash")

    state_dir = Path(str(data.get("state_dir", "~/.rrc-mc-bridge"))).expanduser()
    identity_path = Path(str(rrc.get("identity", state_dir / "identity"))).expanduser()

    nick = str(rrc.get("nick", "mc-bridge")).strip()
    nick_suffix = str(rrc.get("nick_suffix", "~mc"))
    if not nick or len(nick.encode()) > RRC_NICK_MAX_BYTES:
        raise ConfigError("[rrc] nick must be 1..32 bytes")
    if not nick_suffix.strip():
        raise ConfigError("[rrc] nick_suffix must not be empty (it is the loop guard)")

    burst = int(lim.get("rrc_to_mc_burst", 4))
    interval_s = float(lim.get("rrc_to_mc_interval_s", 15))
    cap = lim.get("rrc_to_mc_daily_cap")
    daily_cap = int(cap) if cap is not None else None
    if burst < 1 or interval_s <= 0 or (daily_cap is not None and daily_cap < 1):
        raise ConfigError("[limits] burst >= 1, interval > 0, daily cap >= 1 when set")

    raw_maps = data.get("bridge", [])
    if not isinstance(raw_maps, list):
        raise ConfigError("[[bridge]] entries must be an array of tables")
    mappings = []
    next_slot = FIRST_SLOT
    for i, raw in enumerate(raw_maps):
        m = _parse_mapping(i, raw, next_slot)
        next_slot = m.slot + 1
        mappings.append(m)

    slots = [m.slot for m in mappings]
    rooms = [m.room for m in mappings]
    names = [m.channel_name.lower() for m in mappings]
    secrets = [m.secret for m in mappings]
    for what, vals in (("slot", slots), ("room", rooms), ("channel name", names), ("channel secret", secrets)):
        if len(vals) != len(set(vals)):
            raise ConfigError(f"a {what} is mapped twice")

    for m in mappings:
        if m.uses_public_key:
            log.warning(
                "Mapping %s -> %s uses the MeshCore Public channel key: bridged chat will "
                "be visible to everyone on Public", m.channel_name, m.room,
            )
    if not require_scope and not scope:
        log.warning("require_scope = false and no scope: mesh sends will be plain (unscoped) floods")

    return Config(
        enabled=bool(data.get("enabled", True)),
        dry_run=bool(data.get("dry_run", True)),
        state_dir=state_dir,
        mc_host=str(mc.get("host", "127.0.0.1")),
        mc_port=int(mc.get("port", 5060)),
        node_name=node_name,
        scope=scope,
        require_scope=require_scope,
        text_prefix=str(mc.get("text_prefix", "")),
        peer_bridge_names=tuple(str(n).strip() for n in mc.get("peer_bridge_names", []) if str(n).strip()),
        path_hash_bytes=path_hash_bytes,
        hub_hash=hub_hash,
        identity_path=identity_path,
        nick=nick,
        nick_suffix=nick_suffix,
        burst=burst,
        interval_s=interval_s,
        daily_cap=daily_cap,
        backlog_max_age_s=float(lim.get("backlog_max_age_s", 60)),
        operators=_hex_hashes(ctl.get("operators"), "[control] operators"),
        rrc_allow=_hex_hashes(acc.get("rrc_allow"), "[access] rrc_allow"),
        rrc_deny=_hex_hashes(acc.get("rrc_deny"), "[access] rrc_deny"),
        mappings=tuple(mappings),
    )


def load(path: str | Path) -> Config:
    p = Path(path).expanduser()
    with open(p, "rb") as f:
        data = tomllib.load(f)
    return parse(data)
