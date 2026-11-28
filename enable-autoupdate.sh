#!/usr/bin/env bash
# Makes the server check GitHub every 5 minutes and install new versions by itself.
# Run once from inside the polydesk folder:   bash enable-autoupdate.sh
set -e
APP_DIR="$(cd "$(dirname "$0")" && pwd)"

sudo tee /usr/local/bin/polydesk-update >/dev/null <<EOF
#!/usr/bin/env bash
cd "$APP_DIR" || exit 0
git fetch --quiet origin main || exit 0
if [ "\$(git rev-parse HEAD)" != "\$(git rev-parse origin/main)" ]; then
  git pull --ff-only --quiet origin main && systemctl restart polydesk
  echo "polydesk updated to \$(git rev-parse --short HEAD)"
fi
EOF
sudo chmod +x /usr/local/bin/polydesk-update

sudo tee /etc/systemd/system/polydesk-update.service >/dev/null <<EOF
[Unit]
Description=Poly Desk auto-update from GitHub

[Service]
Type=oneshot
ExecStart=/usr/local/bin/polydesk-update
EOF

sudo tee /etc/systemd/system/polydesk-update.timer >/dev/null <<EOF
[Unit]
Description=Check GitHub for Poly Desk updates every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now polydesk-update.timer
echo ""
echo "Auto-update is on. The server checks GitHub every 5 minutes."
echo "See update history:  sudo journalctl -u polydesk-update -n 20"
