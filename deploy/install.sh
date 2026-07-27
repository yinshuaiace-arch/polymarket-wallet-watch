#!/usr/bin/env bash
# Deploy to VPS. Usage:
#   ./deploy/install.sh /opt/polymarket-wallet-watch ubuntu
set -euo pipefail

DEST="${1:-/opt/polymarket-wallet-watch}"
RUN_USER="${2:-ubuntu}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

echo "Install $ROOT -> $DEST (user=$RUN_USER)"
sudo mkdir -p "$DEST"
sudo rsync -a --delete \
  --exclude 'state/' \
  --exclude 'out/' \
  --exclude '.env' \
  --exclude '.git/' \
  --exclude '__pycache__/' \
  --exclude '.venv/' \
  "$ROOT/" "$DEST/"

sudo mkdir -p "$DEST/state" "$DEST/out"
if [[ ! -f "$DEST/config.json" ]]; then
  sudo cp "$DEST/config.example.json" "$DEST/config.json"
fi
if [[ ! -f "$DEST/.env" ]]; then
  sudo cp "$DEST/.env.example" "$DEST/.env"
  echo "Created $DEST/.env from example — MUST fill real keys before live"
  echo "Do not start live until POLY_PRIVATE_KEY / POLY_FUNDER_ADDRESS / POLY_LIVE_CONFIRM are set"
fi

# venv + deps
if [[ ! -x "$DEST/.venv/bin/python" ]]; then
  sudo -u "$RUN_USER" python3 -m venv "$DEST/.venv"
fi
sudo -u "$RUN_USER" "$DEST/.venv/bin/pip" install -q -U pip
sudo -u "$RUN_USER" "$DEST/.venv/bin/pip" install -q -r "$DEST/requirements.txt"

sudo chown -R "$RUN_USER:$RUN_USER" "$DEST"

sudo cp "$DEST/deploy/polymarket-rotate.service" /etc/systemd/system/
sudo cp "$DEST/deploy/polymarket-rotate.timer" /etc/systemd/system/
sudo cp "$DEST/deploy/polymarket-signal.service" /etc/systemd/system/

sudo sed -i "s|/opt/polymarket-wallet-watch|$DEST|g" /etc/systemd/system/polymarket-rotate.service
sudo sed -i "s|/opt/polymarket-wallet-watch|$DEST|g" /etc/systemd/system/polymarket-signal.service
sudo sed -i "s|User=ubuntu|User=$RUN_USER|g" /etc/systemd/system/polymarket-rotate.service
sudo sed -i "s|Group=ubuntu|Group=$RUN_USER|g" /etc/systemd/system/polymarket-rotate.service
sudo sed -i "s|User=ubuntu|User=$RUN_USER|g" /etc/systemd/system/polymarket-signal.service
sudo sed -i "s|Group=ubuntu|Group=$RUN_USER|g" /etc/systemd/system/polymarket-signal.service

sudo systemctl daemon-reload

# Default: ONLY the signal daemon (includes 6h rotation). Never run timer + daemon together.
sudo systemctl disable --now polymarket-rotate.timer 2>/dev/null || true
sudo systemctl enable polymarket-signal.service

echo
echo "Installed. Default service: polymarket-signal.service (rotate + signals)."
echo "Timer is DISABLED to avoid concurrent state writes."
echo
echo "Next steps (LIVE):"
echo "  1) edit $DEST/.env  — POLY_PRIVATE_KEY / POLY_FUNDER_ADDRESS / POLY_SIGNATURE_TYPE / POLY_LIVE_CONFIRM=YES"
echo "  2) config.json 已是 dry_run=false（演练可临时改 true）"
echo "  3) $DEST/.venv/bin/python $DEST/daily_rotate.py --once"
echo "  4) $DEST/.venv/bin/python $DEST/daily_rotate.py --test-auth"
echo "  5) sudo systemctl start polymarket-signal.service"
echo "  6) journalctl -u polymarket-signal -f"
echo
echo "Safety: without POLY_LIVE_CONFIRM=YES the bot refuses live orders even if dry_run=false."
echo
echo "Optional rotation-only timer (do NOT combine with signal daemon):"
echo "  sudo systemctl disable --now polymarket-signal.service"
echo "  sudo systemctl enable --now polymarket-rotate.timer"
echo
echo "Docs: $DEST/README_LIVE.md"
