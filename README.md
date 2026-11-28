# rrc-mc-bridge

Relays text chat between a few configured MeshCore channels and rooms on an
[rrcd](https://github.com/kc1awv/rrcd) hub. It is a plain client on both sides:

- **MeshCore:** a dedicated openhop_repeater companion, over the MeshCore frame protocol (TCP, localhost).
- **Reticulum:** one RRC client link to the hub through the local shared rnsd.

Neither rrcd nor openhop_repeater is modified. Every default leans towards sending less:

- Nothing is bridged unless it is mapped.
- Only hashtag (`#name`) or private channels are allowed, never the built-in Public slot.
- Mesh sends are scoped floods (`require_scope` is on by default).
- RRC → mesh is rate limited, and excess is dropped rather than queued.
- The first run is dry-run.

## Install on Linux (systemd)

It needs Python 3.11+ with venv support: Raspberry Pi OS Bookworm or newer (`apt install python3-venv`).
Run the installer from the source directory, as the account that should run the bridge:

```sh
sudo ./install.sh --rns-tcp 192.168.1.20:4242   # Pi with no rnsd: set one up with a TCP uplink
sudo ./install.sh                               # rnsd already set up as rnsd.service
```

The bridge is always a client of rnsd and never starts Reticulum interfaces itself.

**rnsd handling:**

| Situation | What the installer does |
| --- | --- |
| No rnsd installed | Sets one up: `/opt/reticulum`, `rnsd.service` (same user) and `~/.reticulum/config` with no interfaces, or one TCPClientInterface with `--rns-tcp` |
| `rnsd.service` exists | Uses it |
| `rnsd` found but no service | Leaves it alone and warns; `--with-rnsd` sets up the service |
| `--no-rnsd` | Never touches rnsd |

An existing Reticulum config is never changed. With no `--rns-tcp`, add an interface to `~/.reticulum/config` yourself, then run `sudo systemctl restart rnsd`.

**Where things go:**

| Path | Contents |
| --- | --- |
| `/opt/rrc-mc-bridge/venv` | the bridge code |
| `/etc/rrc-mc-bridge/config.toml` | config, written once from the example, starts in dry-run; never overwritten |
| `/var/lib/rrc-mc-bridge` | bridge identity and pause flag |
| `rrc-mc-bridge.service` | systemd unit (wants `rnsd.service`), installed but **not started** |

Then edit the config, check it, and start it:

```sh
sudo runuser -u pi -- /opt/rrc-mc-bridge/venv/bin/rrc-mc-bridge --check -c /etc/rrc-mc-bridge/config.toml
sudo systemctl enable --now rrc-mc-bridge
journalctl -u rrc-mc-bridge -f
```

- **Upgrade:** re-run `sudo ./install.sh`. It keeps the config and state and restarts the service if it's running.
- **Remove:** `sudo ./install.sh --uninstall`. This keeps rnsd. Add `--purge` to also delete the bridge config and identity, and to remove rnsd if this script set it up. The Reticulum config is always kept.

Service behaviour:

- **Config error (exit 2):** the service doesn't restart.
- **rnsd not running (exit 3):** it retries every 30 s.
- **Shared instance only:** it never brings up Reticulum interfaces of its own.

## Install elsewhere (Windows, manual)

```sh
python -m venv .venv
.venv/bin/pip install .            # Windows: .venv\Scripts\pip install .
.venv/bin/rrc-mc-bridge -c ~/.rrc-mc-bridge/config.toml
```

## Set up

1. Add a dedicated companion to the repeater's `config.yaml` (use a new identity key, for nothing else):

   ```yaml
   identities:
     companions:
       - name: "RRCBridge"
         identity_key: "<new key>"
         settings:
           node_name: "rrc-bridge"
           tcp_port: 5060
           bind_address: "127.0.0.1"
           tcp_timeout: 0
   ```

2. Copy `config.example.toml` to `~/.rrc-mc-bridge/config.toml`. Set `hub_hash`, your `scope` region and the `[[bridge]]` mappings.
   `path_hash_bytes` (default 2) sets the per-hop path hash width the companion uses for what it sends. The bridge sets it on every connect and reads it back to check.
3. Check it: `rrc-mc-bridge --check -c ~/.rrc-mc-bridge/config.toml`
4. Run it in dry-run (`dry_run = true`). It logs what it *would* send.
5. Get the bridge's identity hash from the first log lines. On the hub, `/register` the room, and voice the bridge if the room is `+m`.
6. Put the operators' identity hashes in `[control] operators`, then set `dry_run = false`.

## How messages look

| From | To | Example |
| --- | --- | --- |
| mesh user `alice` | RRC room | nick `alice~mc`, body `hello` |
| RRC user `bob` | mesh channel | `rrc-bridge: <bob> hello` (the firmware adds the node name); the optional `text_prefix` gives `rrc-bridge: rrc: <bob> hello` |

Mesh messages are capped at 160 bytes, node name included. Longer RRC messages are truncated with `…` and never split.

## Remote pause

Operators (`[control] operators`, full RRC identity hashes) can send these in any bridged room:

- `!bridge off`: pause both directions. The pause survives restarts; it's stored as `<state_dir>/paused`.
- `!bridge on`: resume.
- `!bridge status`: show counts.

The bridge replies in the room on RRC only, never over the radio. Commands from anyone else are ignored.

## What it drops (never queued, never retried)

- **Mesh side:**
  - unmapped channels, including slot 0 (Public)
  - messages from the bridge's own node name or `peer_bridge_names`
  - duplicates
  - anything queued before the bridge connected
- **RRC side:**
  - its own echo
  - nicks ending in `~mc`
  - `ACTION`, `NOTICE` and hub messages
  - bodies starting with `/` or `!`
  - messages over the rate limit or daily cap
  - senders on the deny list or missing from the allow list
- **Both sides:** everything while paused or in the wrong direction.

## Limits (configurable)

- RRC → mesh: a burst of 4, then 1 every 15 s, per channel. Optional daily cap.
- Mesh → RRC: a burst of 10, then 1 every 3 s, per channel.
- Reconnects back off from 10 s to 300 s. The bridge never announces and never sends adverts.

## Development

```sh
pip install -e ".[dev]"
pytest -q
```

`tests/fake_companion.py` is a small fake frame server that you can also use for bench tests without a radio.
