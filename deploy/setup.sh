#!/usr/bin/env bash
# Run on the server, from the Jarvis folder:   bash deploy/setup.sh Asia/Hong_Kong   (your own time zone; safe to run again)
set -euo pipefail
cd "$(dirname "$0")/.."

[ -z "${1:-}" ] || sudo timedatectl set-timezone "$1"  # reminders ring by the server's clock
if [ ! -f /swapfile ]; then  # 1 GB of memory is tight while packages install
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv curl >/dev/null
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements-cloud.txt

[ -f .env ] || { umask 077; printf 'DEEPSEEK_API_KEY=\n' > .env; }
chmod 600 .env
sed "s|__USER__|$USER|g; s|__DIR__|$PWD|g" deploy/jarvis-cloud.service | sudo tee /etc/systemd/system/jarvis-cloud.service >/dev/null
sudo systemctl daemon-reload
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sudo sh >/dev/null
echo "ready"
