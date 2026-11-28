#!/usr/bin/env bash
# Poly Desk Signal Lab - one-time installer for an Ubuntu cloud server.
# Run from inside the polydesk folder:   bash install.sh
set -e

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_USER="$(whoami)"

echo ""
echo "== Poly Desk Signal Lab installer =="
echo ""

if ! command -v python3 >/dev/null 2>&1; then
  echo "Installing Python..."
  sudo apt-get update -y && sudo apt-get install -y python3
fi

echo "Checking that this server can reach Polymarket US..."
python3 "$APP_DIR/lab.py" check || {
  echo ""
  echo "Could not read Polymarket US from this server. Copy everything above and send it to Claude."
  exit 1
}

echo ""
read -r -p "Pick a dashboard username: " DUSER
while true; do
  read -r -s -p "Pick a dashboard password (8+ characters): " DPASS; echo ""
  [ ${#DPASS} -ge 8 ] && break
  echo "Too short, try again."
done

DUSER="$DUSER" DPASS="$DPASS" python3 - "$APP_DIR" <<'EOF'
import json, os, sys
path = os.path.join(sys.argv[1], "config.local.json")
json.dump({"dashboard_user": os.environ["DUSER"], "dashboard_password": os.environ["DPASS"]},
          open(path, "w"), indent=2)
os.chmod(path, 0o600)
EOF

PORT="$(python3 -c "import json;print(json.load(open('$APP_DIR/config.json')).get('dashboard_port',8080))")"

sudo tee /etc/systemd/system/polydesk.service >/dev/null <<EOF
[Unit]
Description=Poly Desk Signal Lab
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$APP_DIR
ExecStart=/usr/bin/env python3 $APP_DIR/lab.py run
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now polydesk
sudo systemctl restart polydesk

if command -v ufw >/dev/null 2>&1 && sudo ufw status | grep -q "Status: active"; then
  sudo ufw allow "$PORT"/tcp >/dev/null
fi

IP="$(hostname -I | awk '{print $1}')"
echo ""
echo "Done. The lab is running and will restart by itself if the server reboots."
echo "Open this in your browser:  http://$IP:$PORT"
echo "(If that address doesn't load, use the server's public IP from your provider's dashboard.)"
echo ""
echo "Useful commands:"
echo "  sudo systemctl status polydesk        is it running?"
echo "  sudo journalctl -u polydesk -n 50     last 50 log lines"
echo "  sudo systemctl restart polydesk       restart after changing config.json"
