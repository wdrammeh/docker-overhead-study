#!/usr/bin/env bash
# One-time setup for a fresh Ubuntu 24.04 droplet. Run as root: bash scripts/setup.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run as root (sudo bash scripts/setup.sh)"; exit 1
fi

export DEBIAN_FRONTEND=noninteractive

# A fresh droplet often runs cloud-init / unattended-upgrades at first boot, which
# holds the apt/dpkg locks. Make apt wait for dpkg locks (also covers the Docker
# install script's own apt calls) and retry commands that still hit a lock.
echo 'DPkg::Lock::Timeout "300";' > /etc/apt/apt.conf.d/99-lock-timeout

retry() {
  local n=0
  until "$@"; do
    n=$((n + 1))
    if [[ $n -ge 30 ]]; then echo "FAILED after $n attempts: $*"; exit 1; fi
    echo "retrying in ${RETRY_SLEEP:-10}s ($n/30): $*"
    sleep "${RETRY_SLEEP:-10}"
  done
}

retry apt-get update
retry apt-get install -y wrk curl ca-certificates python3 util-linux procps iproute2 tmux lsb-release

# Docker Engine (official convenience script)
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sh
fi

# Go toolchain
if ! command -v go >/dev/null && [[ ! -x /snap/bin/go ]]; then
  snap install go --classic
fi
export PATH="$PATH:/snap/bin"

# Keep background package updates from disturbing the measurements
systemctl stop unattended-upgrades 2>/dev/null || true

# Identical network tuning for ALL modes (needed for the Connection: close tests,
# which open tens of thousands of short-lived connections). Not persistent across reboot.
sysctl -w net.ipv4.ip_local_port_range="10000 65535"
sysctl -w net.ipv4.tcp_tw_reuse=1

echo
echo "=== versions ==="
docker --version
go version
wrk --version 2>&1 | head -n1 || true
python3 --version
echo "nproc: $(nproc)"
echo
echo "Setup complete. Run: export PATH=\$PATH:/snap/bin"
