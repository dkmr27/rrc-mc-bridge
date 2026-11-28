#!/usr/bin/env bash
# rrc-mc-bridge installer for Linux (systemd), e.g. Raspberry Pi OS Bookworm.
#
# Run from the unpacked source directory:
#   sudo ./install.sh [--user NAME] [--rns-tcp HOST:PORT] [--enable] [...]
#   sudo ./install.sh --uninstall [--purge]
#
# Installs the bridge into a virtualenv under /opt/rrc-mc-bridge, its config in
# /etc/rrc-mc-bridge, state (identity, pause flag) in /var/lib/rrc-mc-bridge and
# a systemd unit. If no rnsd is installed it also sets one up as its own service
# (/opt/reticulum, rnsd.service) with NO interfaces enabled unless you pass
# --rns-tcp. The bridge never starts unless you pass --enable, and no existing
# config is ever overwritten. Re-running upgrades the bridge and keeps config.

set -euo pipefail

PREFIX=/opt/rrc-mc-bridge
RNS_PREFIX=/opt/reticulum
CONF_DIR=/etc/rrc-mc-bridge
STATE_DIR=/var/lib/rrc-mc-bridge
UNIT=/etc/systemd/system/rrc-mc-bridge.service
RNSD_UNIT=/etc/systemd/system/rnsd.service
RNS_MARKER="$RNS_PREFIX/.installed-by-rrc-mc-bridge"
RUN_USER="${SUDO_USER:-}"
RNSCONFIG=""
RNS_TCP=""
RNSD_MODE=auto  # auto | yes | no
ENABLE=0
UNINSTALL=0
PURGE=0
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
    sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
    cat <<EOF

Options:
  --user NAME         account that runs the bridge and (if installed here) rnsd
                      (default: the sudo user, '${RUN_USER:-none}'). Never root.
  --rnsconfig DIR     Reticulum config dir (default: ~NAME/.reticulum)
  --rns-tcp HOST:PORT add a TCPClientInterface to a new rnsd config, e.g. the
                      rnsd that can reach your rrcd hub (only if the config is new)
  --with-rnsd         set up rnsd.service even if an rnsd binary is found
  --no-rnsd           never set up rnsd; use the one you already run
  --prefix DIR        bridge install location (default: $PREFIX)
  --enable            enable and start the bridge after a successful config check
  --uninstall         remove the bridge service and code (keeps config, state, rnsd)
  --purge             with --uninstall, also delete bridge config and state, and
                      remove rnsd.service + $RNS_PREFIX if this script installed
                      them (the Reticulum config and identity are always kept)
EOF
}

die() { echo "error: $*" >&2; exit 1; }
info() { echo "==> $*"; }
warn() { echo "warning: $*" >&2; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user) RUN_USER="${2:-}"; shift 2 ;;
        --rnsconfig) RNSCONFIG="${2:-}"; shift 2 ;;
        --rns-tcp) RNS_TCP="${2:-}"; shift 2 ;;
        --with-rnsd) RNSD_MODE=yes; shift ;;
        --no-rnsd) RNSD_MODE=no; shift ;;
        --prefix) PREFIX="${2:-}"; shift 2 ;;
        --enable) ENABLE=1; shift ;;
        --uninstall) UNINSTALL=1; shift ;;
        --purge) PURGE=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage; die "unknown option: $1" ;;
    esac
done

[[ $EUID -eq 0 ]] || die "run as root (sudo ./install.sh ...)"
command -v systemctl >/dev/null || die "systemd (systemctl) not found"

# ---- uninstall -------------------------------------------------------------
if [[ $UNINSTALL -eq 1 ]]; then
    info "Stopping and removing the bridge service"
    systemctl disable --now rrc-mc-bridge.service 2>/dev/null || true
    rm -f "$UNIT"
    rm -rf "$PREFIX"
    if [[ $PURGE -eq 1 ]]; then
        info "Purging $CONF_DIR and $STATE_DIR (bridge identity included)"
        rm -rf "$CONF_DIR" "$STATE_DIR"
        if [[ -f "$RNS_MARKER" ]]; then
            info "Removing rnsd.service and $RNS_PREFIX (installed by this script)"
            systemctl disable --now rnsd.service 2>/dev/null || true
            rm -f "$RNSD_UNIT"
            rm -rf "$RNS_PREFIX"
            info "Kept the Reticulum config and identity (see the user's ~/.reticulum)"
        fi
    else
        info "Kept $CONF_DIR, $STATE_DIR and rnsd (use --purge to remove)"
    fi
    systemctl daemon-reload
    exit 0
fi

# ---- checks ----------------------------------------------------------------
[[ -f "$SRC_DIR/pyproject.toml" && -d "$SRC_DIR/rrc_mc_bridge" ]] \
    || die "run this from the rrc-mc-bridge source directory"
[[ -n "$RUN_USER" ]] || die "no --user given and not run via sudo; pass --user NAME"
id "$RUN_USER" >/dev/null 2>&1 || die "user '$RUN_USER' does not exist"
[[ "$RUN_USER" != "root" ]] || die "refusing to run the bridge as root; pass --user NAME"
RUN_GROUP="$(id -gn "$RUN_USER")"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
RNS_DIR="${RNSCONFIG:-$RUN_HOME/.reticulum}"

if [[ -n "$RNS_TCP" ]]; then
    [[ "$RNS_TCP" =~ ^([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]):([0-9]{1,5})$ ]] \
        || die "--rns-tcp must be HOST:PORT, e.g. 192.168.1.20:4242"
    RNS_TCP_HOST="${BASH_REMATCH[1]#[}"; RNS_TCP_HOST="${RNS_TCP_HOST%]}"
    RNS_TCP_PORT="${BASH_REMATCH[2]}"
fi

PYTHON="$(command -v python3 || true)"
[[ -n "$PYTHON" ]] || die "python3 not found"
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "Python 3.11 or newer is required ($("$PYTHON" --version 2>&1)); Raspberry Pi OS Bookworm or newer"
"$PYTHON" -c 'import venv, ensurepip' 2>/dev/null \
    || die "python3 venv support missing (Debian/Raspberry Pi OS: apt install python3-venv)"

# ---- decide about rnsd -----------------------------------------------------
INSTALL_RNSD=0
if [[ $RNSD_MODE == yes ]]; then
    INSTALL_RNSD=1
elif [[ $RNSD_MODE == auto ]]; then
    if [[ -f "$RNS_MARKER" ]]; then
        INSTALL_RNSD=1  # ours from an earlier run: keep its unit current
    elif systemctl cat rnsd.service >/dev/null 2>&1; then
        info "Found an existing rnsd.service; the bridge will use it"
    elif command -v rnsd >/dev/null || pgrep -f '(^|/)rnsd( |$)' >/dev/null; then
        warn "rnsd is installed or running but has no rnsd.service. Leaving it alone;"
        warn "make sure it runs at boot, or re-run with --with-rnsd to set up the service."
    else
        INSTALL_RNSD=1
    fi
fi
if [[ $INSTALL_RNSD -eq 1 && ! -f "$RNS_MARKER" ]] && systemctl cat rnsd.service >/dev/null 2>&1; then
    die "an rnsd.service already exists and was not set up by this script; use it with --no-rnsd"
fi
if [[ $INSTALL_RNSD -eq 1 ]] && pgrep -f '(^|/)rnsd( |$)' >/dev/null && ! systemctl is-active --quiet rnsd.service; then
    die "an rnsd is already running outside rnsd.service; stop it first, or use --no-rnsd"
fi

# ---- rnsd ------------------------------------------------------------------
if [[ $INSTALL_RNSD -eq 1 ]]; then
    if [[ ! -x "$RNS_PREFIX/venv/bin/rnsd" ]]; then
        info "Installing Reticulum (rnsd) into $RNS_PREFIX"
        mkdir -p "$RNS_PREFIX"
        "$PYTHON" -m venv "$RNS_PREFIX/venv"
        "$RNS_PREFIX/venv/bin/python" -m pip install --quiet --upgrade pip
        "$RNS_PREFIX/venv/bin/python" -m pip install --quiet rns
        touch "$RNS_MARKER"
    else
        info "Keeping Reticulum in $RNS_PREFIX (upgrade: $RNS_PREFIX/venv/bin/pip install -U rns)"
    fi

    if [[ -f "$RNS_DIR/config" ]]; then
        info "Keeping existing Reticulum config $RNS_DIR/config"
        if [[ -n "$RNS_TCP" ]]; then
            warn "--rns-tcp ignored: $RNS_DIR/config already exists; add the interface there by hand"
        fi
    else
        info "Writing Reticulum config $RNS_DIR/config"
        install -d -m 0700 -o "$RUN_USER" -g "$RUN_GROUP" "$RNS_DIR"
        {
            cat <<EOF
# Reticulum config written by rrc-mc-bridge install.sh.
# Only the interfaces below are active. Add or enable the one that reaches
# your network (and your rrcd hub), then: sudo systemctl restart rnsd

[reticulum]
  enable_transport = No
  share_instance = Yes
  panic_on_interface_error = No

[logging]
  loglevel = 4

[interfaces]
EOF
            if [[ -n "$RNS_TCP" ]]; then
                cat <<EOF
  [[Uplink]]
    type = TCPClientInterface
    enabled = yes
    target_host = $RNS_TCP_HOST
    target_port = $RNS_TCP_PORT
EOF
            else
                cat <<'EOF'
  # Example: connect to another rnsd over TCP
  # [[Uplink]]
  #   type = TCPClientInterface
  #   enabled = yes
  #   target_host = 192.168.1.20
  #   target_port = 4242
EOF
            fi
        } > "$RNS_DIR/config"
        chown "$RUN_USER:$RUN_GROUP" "$RNS_DIR/config"
        chmod 0600 "$RNS_DIR/config"
        if [[ -z "$RNS_TCP" ]]; then
            warn "rnsd has no interfaces enabled yet: edit $RNS_DIR/config"
        fi
    fi

    RNSD_EXEC="$RNS_PREFIX/venv/bin/rnsd"
    if [[ -n "$RNSCONFIG" ]]; then
        RNSD_EXEC="$RNSD_EXEC --config $RNSCONFIG"
    fi
    RNSD_NEW="$(mktemp)"
    cat > "$RNSD_NEW" <<EOF
[Unit]
Description=Reticulum Network Stack daemon (set up by rrc-mc-bridge)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_GROUP
ExecStart=$RNSD_EXEC
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
    RNSD_CHANGED=0
    if ! cmp -s "$RNSD_NEW" "$RNSD_UNIT"; then
        info "Writing $RNSD_UNIT"
        install -m 0644 "$RNSD_NEW" "$RNSD_UNIT"
        RNSD_CHANGED=1
    fi
    rm -f "$RNSD_NEW"
    systemctl daemon-reload
    systemctl enable --quiet rnsd.service
    if ! systemctl is-active --quiet rnsd.service; then
        systemctl start rnsd.service
    elif [[ $RNSD_CHANGED -eq 1 ]]; then
        systemctl restart rnsd.service  # only when its unit changed: keeps links up on upgrades
    fi
    info "rnsd.service enabled and running (logs: journalctl -u rnsd -f)"
elif [[ ! -f "$RNS_DIR/config" ]]; then
    warn "$RNS_DIR/config not found. The bridge only attaches to a running rnsd;"
    warn "make sure '$RUN_USER' can reach it, or pass --rnsconfig."
fi

# ---- install bridge code ---------------------------------------------------
info "Installing the bridge to $PREFIX (python: $("$PYTHON" --version 2>&1))"
mkdir -p "$PREFIX"
if [[ ! -x "$PREFIX/venv/bin/python" ]]; then
    "$PYTHON" -m venv "$PREFIX/venv"
fi
"$PREFIX/venv/bin/python" -m pip install --quiet --upgrade pip
"$PREFIX/venv/bin/python" -m pip install --quiet --upgrade "$SRC_DIR"
# Same version number on a re-run still means new code: reinstall the package itself.
"$PREFIX/venv/bin/python" -m pip install --quiet --force-reinstall --no-deps "$SRC_DIR"
VERSION="$("$PREFIX/venv/bin/rrc-mc-bridge" --version)"
info "Installed rrc-mc-bridge $VERSION"

# ---- bridge config and state -----------------------------------------------
install -d -m 0750 -o root -g "$RUN_GROUP" "$CONF_DIR"
install -d -m 0700 -o "$RUN_USER" -g "$RUN_GROUP" "$STATE_DIR"
CONF="$CONF_DIR/config.toml"
if [[ -f "$CONF" ]]; then
    info "Keeping existing $CONF"
else
    info "Writing $CONF from config.example.toml (dry_run = true)"
    sed "s|^# state_dir = .*|state_dir = \"$STATE_DIR\"|" "$SRC_DIR/config.example.toml" > "$CONF"
    chown root:"$RUN_GROUP" "$CONF"
    chmod 0640 "$CONF"
fi

# ---- bridge systemd unit ---------------------------------------------------
EXEC="$PREFIX/venv/bin/rrc-mc-bridge -c $CONF"
RW_PATHS="$STATE_DIR"
if [[ -n "$RNSCONFIG" ]]; then
    EXEC="$EXEC --rnsconfig $RNSCONFIG"
    RW_PATHS="$RW_PATHS $RNSCONFIG"  # RNS clients write to <configdir>/storage
fi
info "Writing $UNIT"
cat > "$UNIT" <<EOF
[Unit]
Description=rrc-mc-bridge (MeshCore channel <-> rrcd room chat bridge)
Documentation=file://$PREFIX
After=network-online.target rnsd.service
Wants=network-online.target rnsd.service

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_GROUP
ExecStart=$EXEC
Restart=on-failure
RestartSec=30
# Config errors (exit 2) need a human; don't restart-loop on them.
RestartPreventExitStatus=2
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=$RW_PATHS
ProtectKernelTunables=true
ProtectControlGroups=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload

if [[ $ENABLE -eq 1 ]]; then
    info "Checking config before enabling"
    runuser -u "$RUN_USER" -- "$PREFIX/venv/bin/rrc-mc-bridge" --check -c "$CONF" \
        || die "config check failed; fix $CONF and run: sudo systemctl enable --now rrc-mc-bridge"
    systemctl enable --now rrc-mc-bridge.service
    info "Bridge enabled and started. Logs: journalctl -u rrc-mc-bridge -f"
elif systemctl is-active --quiet rrc-mc-bridge.service; then
    info "Restarting the running bridge with the new code"
    systemctl restart rrc-mc-bridge.service
else
    cat <<EOF

Next steps:
  1. Reticulum: check rnsd can reach your rrcd hub:
       sudo runuser -u $RUN_USER -- $([[ -x $RNS_PREFIX/venv/bin/rnpath ]] && echo "$RNS_PREFIX/venv/bin/rnpath" || echo rnpath) <hub_hash>
  2. Edit $CONF   (hub_hash, scope, [[bridge]] mappings; it starts in dry_run)
  3. Check it:     sudo runuser -u $RUN_USER -- $PREFIX/venv/bin/rrc-mc-bridge --check -c $CONF
  4. Start it:     sudo systemctl enable --now rrc-mc-bridge
  5. Watch it:     journalctl -u rrc-mc-bridge -f
EOF
fi
