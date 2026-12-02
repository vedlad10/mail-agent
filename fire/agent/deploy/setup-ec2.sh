#!/bin/bash
# One-shot setup script for a fresh Ubuntu 22.04+ EC2 instance.
# Targets a t4g.nano (2 vCPU ARM, 0.5 GB RAM) — sufficient for the watcher.
#
# Usage:  scp this whole agent/ tree to /opt/bharati-fire-agent/, then:
#           sudo bash /opt/bharati-fire-agent/deploy/setup-ec2.sh
#         then drop your .env, secrets/credentials.json, secrets/token.json in.
#
# What it does:
#   - installs Python 3.13 (or 3.12 fallback), uv, system deps
#   - creates the venv + installs requirements
#   - sets up systemd unit
#   - sets up CloudWatch log forwarding for the watcher logs
#   - sets up a daily metrics report cron (emails to a configured address)

set -euo pipefail

APP_DIR=/opt/bharati-fire-agent
LOG_DIR=/var/log/bharati-fire-agent
SERVICE_NAME=bharati-fire-agent

if [[ "${EUID}" -ne 0 ]]; then
    echo "Run as root (sudo)." >&2
    exit 1
fi

echo "==> Installing system packages"
apt-get update -qq
apt-get install -y --no-install-recommends \
    software-properties-common build-essential ca-certificates curl \
    git python3 python3-pip python3-venv \
    awscli amazon-cloudwatch-agent || true

echo "==> Installing uv (fast Python package manager)"
if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | bash
    cp -f /root/.local/bin/uv /usr/local/bin/uv 2>/dev/null || true
fi

echo "==> Creating venv"
cd "$APP_DIR"
uv venv --python 3.13 .venv 2>/dev/null || python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo "==> Log directory"
mkdir -p "$LOG_DIR"
chown -R ubuntu:ubuntu "$LOG_DIR" "$APP_DIR/data"

echo "==> Installing systemd unit"
cp "$APP_DIR/deploy/${SERVICE_NAME}.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable "$SERVICE_NAME"

echo "==> CloudWatch agent config (watcher logs → CWL)"
cat > /opt/aws/amazon-cloudwatch-agent/etc/bharati-fire.json <<JSON
{
  "logs": {
    "logs_collected": {
      "files": {
        "collect_list": [
          {"file_path": "$LOG_DIR/watcher.log", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-out"},
          {"file_path": "$LOG_DIR/watcher.err", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-err"},
          {"file_path": "$LOG_DIR/nightly.log", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-nightly-out"},
          {"file_path": "$LOG_DIR/nightly.err", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-nightly-err"},
          {"file_path": "$LOG_DIR/digest.log", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-digest-out"},
          {"file_path": "$LOG_DIR/digest.err", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-digest-err"},
          {"file_path": "$LOG_DIR/backup.log", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-backup-out"},
          {"file_path": "$LOG_DIR/backup.err", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-backup-err"},
          {"file_path": "$LOG_DIR/retry.log", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-retry-out"},
          {"file_path": "$LOG_DIR/retry.err", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-retry-err"}
        ]
      }
    }
  }
}
JSON
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a fetch-config -c file:/opt/aws/amazon-cloudwatch-agent/etc/bharati-fire.json -s || true

echo "==> Heartbeat timer (keeps CloudWatch silence alarm meaningful)"
cat > /usr/local/bin/bfa-heartbeat.sh <<'HB'
#!/bin/bash
set -euo pipefail
LOG=/var/log/bharati-fire-agent/watcher.log
if systemctl is-active --quiet bharati-fire-agent; then
  echo "[$(date -Is)] heartbeat service=active" >> "$LOG"
else
  echo "[$(date -Is)] heartbeat service=inactive" >> "$LOG"
  exit 1
fi
HB
chmod 0755 /usr/local/bin/bfa-heartbeat.sh
cat > /etc/systemd/system/bfa-heartbeat.service <<'UNIT'
[Unit]
Description=Bharati Fire watcher heartbeat

[Service]
Type=oneshot
ExecStart=/usr/local/bin/bfa-heartbeat.sh
UNIT
cat > /etc/systemd/system/bfa-heartbeat.timer <<'UNIT'
[Unit]
Description=Emit Bharati Fire watcher heartbeat every minute

[Timer]
OnBootSec=60
OnUnitActiveSec=60
AccuracySec=10
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now bfa-heartbeat.timer

echo "==> Daily metrics cron (00:30 IST)"
cat > /etc/cron.d/bharati-fire-metrics <<'CRON'
# m  h  dom mon dow user  command
30 19  *   *   *   ubuntu  cd /opt/bharati-fire-agent && .venv/bin/python scripts/metrics.py >> /var/log/bharati-fire-agent/metrics.log 2>&1
CRON

echo
echo "==> Setup complete. Final steps (manual):"
echo "    1. Copy your .env and secrets/ into $APP_DIR (with chown ubuntu:ubuntu)."
echo "    2. systemctl start $SERVICE_NAME"
echo "    3. systemctl status $SERVICE_NAME"
echo "    4. tail -f $LOG_DIR/watcher.log"
