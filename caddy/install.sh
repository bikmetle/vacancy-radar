#!/usr/bin/env bash
# Install or update the server-wide Caddy with this project's site. For Ubuntu / Debian with Docker.
# Run on the server:  sudo caddy/install.sh      Safe to run again.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
bridge_ip=172.17.0.1   # docker0; must match `bind` in sites/opencode-proxy.caddy
port=8787

[ "$(id -u)" -eq 0 ] || { echo "error: run with sudo" >&2; exit 1; }
ip -4 addr show docker0 | grep -qF "inet $bridge_ip/" || {
    echo "error: docker0 is not $bridge_ip; change the address here and in sites/opencode-proxy.caddy" >&2
    exit 1
}

# Configuration first, so a fresh package starts with it instead of its default site on port 80.
mkdir -p /etc/caddy/sites
if [ ! -f /etc/caddy/Caddyfile ]; then
    install -m 644 "$here/Caddyfile" /etc/caddy/Caddyfile
elif ! grep -qF 'import /etc/caddy/sites/*.caddy' /etc/caddy/Caddyfile; then
    cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak.$(date +%s)"   # keep what is there, only add the import
    printf '\nimport /etc/caddy/sites/*.caddy\n' >> /etc/caddy/Caddyfile
fi
install -m 644 "$here"/sites/*.caddy /etc/caddy/sites/

# Start after Docker: the bridge address has to exist before Caddy can bind to it.
mkdir -p /etc/systemd/system/caddy.service.d
cat > /etc/systemd/system/caddy.service.d/after-docker.conf <<'UNIT'
[Unit]
After=docker.service
Wants=docker.service

[Service]
Restart=on-failure
RestartSec=5
UNIT

if ! command -v caddy >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
    curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key |
        gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt -o /etc/apt/sources.list.d/caddy-stable.list
    chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
    apt-get update
    apt-get install -y -o Dpkg::Options::=--force-confold caddy
fi

# Containers reach the host through the firewall's INPUT chain, which ufw closes by default.
if command -v ufw >/dev/null && [[ $(ufw status) == *'Status: active'* ]]; then
    for net in 172.16.0.0/12 192.168.0.0/16; do   # the ranges Docker takes its networks from
        ufw allow proto tcp from "$net" to "$bridge_ip" port "$port" comment 'containers to caddy'
    done
fi

caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl daemon-reload
systemctl enable caddy
systemctl reload-or-restart caddy
systemctl --no-pager --lines=0 status caddy
