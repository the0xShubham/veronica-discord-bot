#!/usr/bin/env bash
set -euo pipefail

# Bootstrap Veronica Discord Bot + Dashboard on AWS EC2 (Ubuntu 22.04/24.04 or Amazon Linux 2023).
# Run from inside the cloned repo directory, e.g. /opt/veronica:
#   chmod +x deploy/ec2-setup.sh
#   ./deploy/ec2-setup.sh

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$USER}"

echo "==> Installing system packages (Python, venv, ffmpeg)..."
if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -y
    sudo apt-get install -y python3 python3-venv python3-pip ffmpeg git
elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y python3 python3-pip git
    # ffmpeg on Amazon Linux 2023 may require rpmfusion or static build if not in base repos
    if ! command -v ffmpeg >/dev/null 2>&1; then
        sudo dnf install -y ffmpeg || echo "WARN: Install ffmpeg manually if you need yt-dlp video compression."
    fi
else
    echo "Unsupported package manager. Ensure python3, python3-venv, and ffmpeg are installed."
fi

cd "$APP_DIR"

echo "==> Creating virtual environment and installing requirements..."
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

if [ ! -f .env ]; then
    cp .env.example .env
    echo "==> Created .env from .env.example (edit it before starting the service!)"
fi

# Restrict permissions on secrets, database, and cookie files
chmod 600 .env
for f in *.db *.db-wal *.db-shm *cookies*.txt; do
    [ -e "$f" ] && chmod 600 "$f"
done

echo "==> Installing systemd service (veronica.service) for user '$RUN_USER'..."
TMP_UNIT="$(mktemp)"
sed -e "s|User=EC2_USER|User=${RUN_USER}|g" \
    -e "s|/opt/veronica|${APP_DIR}|g" \
    deploy/veronica.service > "$TMP_UNIT"

sudo install -m 644 -o root -g root "$TMP_UNIT" /etc/systemd/system/veronica.service
sudo systemctl daemon-reload

echo ""
echo "Setup complete! Security & launch checklist:"
echo "  1. Edit $APP_DIR/.env:"
echo "     - Set DISCORD_TOKEN, ADMIN_USER_IDS, ALLOWED_GUILD_IDS, GROQ_API_KEY, GEMINI_API_KEY"
echo "     - Set AUTO_LEAVE_UNALLOWED_GUILDS=true and DASHBOARD_HOST=127.0.0.1"
echo "     - Set 3 DIFFERENT 20+ char random secrets for:"
echo "       DASHBOARD_PASSWORD, ADMIN_DASHBOARD_PASSWORD, DASHBOARD_SESSION_SECRET"
echo "       (Generate random secrets with: python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
echo "  2. In Discord Developer Portal -> Bot, turn OFF 'Public Bot'."
echo "  3. In AWS EC2: do NOT open port 8080 in your Security Group; encrypt your EBS volume & backups."
echo "     Access the dashboard via SSH tunnel: ssh -N -L 8080:127.0.0.1:8080 <user>@<ec2-ip>"
echo "  4. Start and enable the bot:"
echo "       sudo systemctl enable --now veronica"
echo "  5. Watch logs & keep ffmpeg/OS packages updated:"
echo "       journalctl -u veronica -f"
