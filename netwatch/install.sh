#!/usr/bin/env bash
# Install (or update) netwatch on a Raspberry Pi / Debian machine:
#   sudo ./install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo ./install.sh" >&2
    exit 1
fi
cd "$(dirname "$0")"
owner="${SUDO_USER:-root}"

# Python, and the offline list of which maker owns which MAC prefix.
apt-get install -y python3 ieee-data
# The packaged list can be years old. Refreshing it is optional.
timeout 300 update-ieee-data >/dev/null 2>&1 ||
    echo "Could not refresh the maker list; using the packaged one." >&2

install -m 755 netwatch.py /usr/local/bin/netwatch

# Runs as you, not root, with just the one extra right to see raw packets.
cat > /etc/systemd/system/netwatch.service <<UNIT
[Unit]
Description=Log devices on the home network
Wants=network-online.target
After=network-online.target time-sync.target
StartLimitIntervalSec=0

[Service]
User=$owner
ExecStart=/usr/bin/python3 /usr/local/bin/netwatch run
Restart=always
RestartSec=10
StateDirectory=netwatch
StateDirectoryMode=0700
AmbientCapabilities=CAP_NET_RAW
CapabilityBoundingSet=CAP_NET_RAW
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable netwatch
systemctl restart netwatch
sleep 3
systemctl --no-pager --lines=5 status netwatch
echo
echo "Installed. Give it 15 minutes, then name your own devices with: netwatch review"
echo "Then, for phone alerts about new unknown devices: netwatch alerts on"
