#!/usr/bin/env bash
# Install (or update) camwatch on a Raspberry Pi / Debian machine:
#   sudo ./install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo ./install.sh" >&2
    exit 1
fi
cd "$(dirname "$0")"
owner="${SUDO_USER:-root}"

apt-get install -y python3 python3-opencv ffmpeg curl

# The detection model: YOLOX-Nano (Apache 2.0), 3.7 MB.
model=/usr/local/share/camwatch/yolox_nano.onnx
sum=c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d
if ! echo "$sum  $model" | sha256sum --check --status 2>/dev/null; then
    mkdir -p "$(dirname "$model")"
    curl -fsSL --retry 3 -o "$model.new" \
        https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx
    echo "$sum  $model.new" | sha256sum --check --status ||
        { rm -f "$model.new"; echo "The model download is damaged. Try again." >&2; exit 1; }
    mv "$model.new" "$model"
    chmod 644 "$model"
fi

install -m 755 camwatch.py /usr/local/bin/camwatch

# Holds the camera passwords, so only you can read it.
[ -e /etc/camwatch.ini ] ||
    install -m 600 -o "$owner" camwatch.example.ini /etc/camwatch.ini

cat > /etc/systemd/system/camwatch.service <<UNIT
[Unit]
Description=Record home cameras and keep the relevant clips
Wants=network-online.target
After=network-online.target time-sync.target local-fs.target
StartLimitIntervalSec=0

[Service]
User=$owner
ExecStart=/usr/bin/python3 /usr/local/bin/camwatch run
Restart=always
RestartSec=30
TimeoutStopSec=60
StateDirectory=camwatch
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
ProtectSystem=full
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
if systemctl is-enabled --quiet camwatch 2>/dev/null; then
    systemctl restart camwatch
    echo "Updated and restarted."
else
    echo
    echo "Installed, not started yet. Next:"
    echo "  1. nano /etc/camwatch.ini                  add your cameras"
    echo "  2. camwatch test                           check them, and the speed"
    echo "  3. sudo systemctl enable --now camwatch    start"
fi
