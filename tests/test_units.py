import asyncio
import hashlib

import pytest

from rrc_mc_bridge.bridge import Bridge
from rrc_mc_bridge.config import PUBLIC_CHANNEL_SECRET, ConfigError, parse, scope_key
from rrc_mc_bridge.meshcore_link import ChannelMessage
from rrc_mc_bridge.ratelimit import DailyCap, TokenBucket
from rrc_mc_bridge.rrc_link import K_BODY, K_NICK, K_ROOM, K_SRC, K_T, T_ACTION, T_MSG
from rrc_mc_bridge.text import (
    clean_name,
    clean_text,
    mesh_line,
    rrc_nick,
    split_mesh_text,
    truncate_bytes,
)

HUB = "aa" * 16
OP = "11" * 16
OWN = bytes.fromhex("ee" * 16)


def base(**over):
    d = {
        "dry_run": False,
        "meshcore": {"scope": "#test"},
        "rrc": {"hub_hash": HUB},
        "control": {"operators": [OP]},
        "bridge": [{"channel": {"type": "hashtag", "name": "#rrc-test"}, "room": "MeshCore"}],
    }
    d.update(over)
    return d


# ---- config ---------------------------------------------------------------

def test_config_defaults(tmp_path):
    cfg = parse(base(state_dir=str(tmp_path)))
    m = cfg.mappings[0]
    assert m.slot == 1 and m.room == "meshcore" and m.direction == "both"
    assert m.secret == hashlib.sha256(b"#rrc-test").digest()[:16]
    assert cfg.require_scope and cfg.burst == 4 and cfg.interval_s == 15 and cfg.daily_cap is None
    assert cfg.node_name == "rrc-bridge" and cfg.text_prefix == ""


def test_require_scope_default_refuses_without_scope():
    with pytest.raises(ConfigError, match="require_scope"):
        parse(base(meshcore={}))
    parse(base(meshcore={"require_scope": False}))  # allowed with a warning


@pytest.mark.parametrize("channel", [
    {"type": "public", "name": "x"},
    {"type": "hashtag", "name": "nohash"},
    {"type": "private", "name": "club", "secret": "abcd"},
    {"type": "hashtag", "name": "Public"},
    {"type": "private", "name": "public", "secret": "00" * 16},
])
def test_bad_channels_refused(channel):
    with pytest.raises(ConfigError):
        parse(base(bridge=[{"channel": channel, "room": "r"}]))


def test_public_key_allowed_with_warning(caplog):
    cfg = parse(base(bridge=[{"channel": {"type": "private", "name": "pub",
                                          "secret": PUBLIC_CHANNEL_SECRET.hex()}, "room": "r"}]))
    assert cfg.mappings[0].uses_public_key
    assert "Public channel key" in caplog.text


def test_duplicates_refused():
    m = {"channel": {"type": "hashtag", "name": "#a"}, "room": "r"}
    with pytest.raises(ConfigError, match="twice"):
        parse(base(bridge=[m, {"channel": {"type": "hashtag", "name": "#b"}, "room": "r"}]))


def test_path_hash_bytes():
    assert parse(base()).path_hash_bytes == 2
    assert parse(base(meshcore={"scope": "#t", "path_hash_bytes": 3})).path_hash_bytes == 3
    for bad in (0, 4, "2", True):
        with pytest.raises(ConfigError, match="path_hash_bytes"):
            parse(base(meshcore={"scope": "#t", "path_hash_bytes": bad}))


def test_scope_key_matches_meshcore():
    assert scope_key("au-nsw") == scope_key("#au-nsw") == hashlib.sha256(b"#au-nsw").digest()[:16]


# ---- text -----------------------------------------------------------------

def test_clean_and_names():
    assert clean_text(" hi\n\tthere\x00 ") == "hi there"
    assert clean_name("<evil>: bob") == "_evil__ bob"
    assert split_mesh_text("alice: hello: world") == ("alice", "hello: world")
    assert split_mesh_text("no separator") == ("", "no separator")


def test_nick_fits_32_bytes():
    n = rrc_nick("x" * 40, "~mc")
    assert n.endswith("~mc") and len(n.encode()) <= 32
    assert rrc_nick("", "~mc") == "unknown~mc"


def test_mesh_line_fits_160_with_node_name():
    line = mesh_line("", "bob", "é" * 200, "rrc-bridge")
    assert line.startswith("<bob> ") and line.endswith("…")
    assert len(("rrc-bridge: " + line).encode()) <= 160
    assert mesh_line("rrc: ", "bob", "hi", "rrc-bridge") == "rrc: <bob> hi"


def test_truncate_on_utf8_boundary():
    s = truncate_bytes("ab😀cd", 6)
    s.encode("utf-8")  # must be valid
    assert len(s.encode()) <= 6


# ---- rate limits ----------------------------------------------------------

def test_token_bucket_4_then_15s():
    t = [0.0]
    b = TokenBucket(4, 15, clock=lambda: t[0])
    assert [b.take() for _ in range(5)] == [True] * 4 + [False]
    t[0] = 14.9
    assert not b.take()
    t[0] = 15.1
    assert b.take() and not b.take()


def test_daily_cap():
    t = [0.0]
    c = DailyCap(2, clock=lambda: t[0])
    assert [c.take() for _ in range(3)] == [True, True, False]
    t[0] = 86400.0
    assert c.take()
    assert all(DailyCap(None).take() for _ in range(1000))


# ---- bridge core ----------------------------------------------------------

class Harness:
    def __init__(self, tmp_path, **over):
        self.t = [1000.0]
        self.cfg = parse(base(state_dir=str(tmp_path), **over))
        self.mesh: list[tuple[int, str]] = []
        self.rrc: list[tuple[str, str, str]] = []

        async def mesh_send(slot, text):
            self.mesh.append((slot, text))
            return True

        def rrc_send(room, body, nick):
            self.rrc.append((room, body, nick))
            return True

        self.b = Bridge(self.cfg, mesh_send=mesh_send, rrc_send=rrc_send, own_rrc_hash=OWN,
                        clock=lambda: self.t[0])

    def from_mesh(self, raw, slot=1, ts=1):
        self.b.handle_mesh(ChannelMessage(slot, raw, ts, 1, self.t[0]))

    def from_rrc(self, body, src="22" * 16, nick="bob", t=T_MSG, room="meshcore"):
        env = {K_T: t, K_ROOM: room, K_BODY: body, K_SRC: bytes.fromhex(src)}
        if nick is not None:
            env[K_NICK] = nick
        asyncio.run(self.b.handle_rrc(env))


def test_mesh_to_rrc(tmp_path):
    h = Harness(tmp_path)
    h.from_mesh("alice: hello there")
    assert h.rrc == [("meshcore", "hello there", "alice~mc")]


def test_mesh_loop_and_dup_guards(tmp_path):
    h = Harness(tmp_path, meshcore={"scope": "#t", "peer_bridge_names": ["other-bridge"]})
    h.from_mesh("rrc-bridge: <bob> hi")
    h.from_mesh("Other-Bridge: <x> hi")
    h.from_mesh("alice: one", ts=5)
    h.from_mesh("alice: one", ts=5)
    h.from_mesh("carol: wrong slot", slot=0)
    assert h.rrc == [("meshcore", "one", "alice~mc")]
    assert h.b.stats["dropped_loop"] == 2 and h.b.stats["dropped_duplicate"] == 1


def test_rrc_to_mesh_format_and_filters(tmp_path):
    h = Harness(tmp_path)
    h.from_rrc("hi")
    h.from_rrc("echo", src=OWN.hex())
    h.from_rrc("/who")
    h.from_rrc("loop", nick="alice~mc")
    h.from_rrc("action", t=T_ACTION)
    h.from_rrc("other room", room="elsewhere")
    h.from_rrc("no nick", nick=None, src="ab" * 16)
    assert h.mesh == [(1, "<bob> hi"), (1, "<abababab> no nick")]


def test_rrc_to_mesh_rate_limit(tmp_path):
    h = Harness(tmp_path)
    for i in range(6):
        h.from_rrc(f"m{i}")
    assert len(h.mesh) == 4
    h.t[0] += 15
    h.from_rrc("later")
    assert h.mesh[-1] == (1, "<bob> later")
    assert h.b.stats["dropped_rate"] == 2


def test_direction_and_dry_run(tmp_path):
    h = Harness(tmp_path, bridge=[{"channel": {"type": "hashtag", "name": "#a"}, "room": "meshcore",
                                   "direction": "mc_to_rrc"}])
    h.from_rrc("should not transmit")
    assert h.mesh == []
    h2 = Harness(tmp_path, dry_run=True)
    h2.from_rrc("hi")
    h2.from_mesh("alice: hi")
    assert h2.mesh == [] and h2.rrc == []
    assert h2.b.stats["dry_run_to_mesh"] == 1 and h2.b.stats["dry_run_to_rrc"] == 1


def test_bridge_control(tmp_path):
    h = Harness(tmp_path)
    h.from_rrc("!bridge off", src="33" * 16)  # not an operator: ignored
    assert not h.b.paused
    h.from_rrc("!bridge off", src=OP)
    assert h.b.paused and (tmp_path / "paused").exists()
    assert h.rrc[-1][0] == "meshcore" and "paused" in h.rrc[-1][1]
    h.from_rrc("hi")
    h.from_mesh("alice: hi")
    assert h.mesh == [] and len(h.rrc) == 1
    # survives a restart
    h2 = Harness(tmp_path)
    assert h2.b.paused
    h2.from_rrc("!bridge on", src=OP)
    assert not h2.b.paused and not (tmp_path / "paused").exists()
    h2.from_rrc("!BRIDGE status", src=OP)
    assert "running" in h2.rrc[-1][1]
    assert h2.mesh == []  # control messages are never bridged
