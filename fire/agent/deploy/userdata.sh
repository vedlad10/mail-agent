#!/bin/bash
# Bharati Fire mail agent — first-boot setup on Ubuntu 22.04 ARM (t4g.nano OK).
# Pulls code from S3, secrets from Secrets Manager, installs Python 3.13 via uv,
# CloudWatch agent, systemd unit. Runs in shadow mode by default.
#
# ALL FIXES from the first deploy round are baked in:
#   - create/chown /opt/uv-python before the unprivileged uv install, then
#     keep it world-readable so the service user can exec it
#   - chown .env + secrets to ubuntu after writing
#   - use `uv pip install` (the venv from `uv venv` doesn't seed a pip binary)
#   - install reportlab (was missing from the older requirements.txt)
#   - PYTHONUNBUFFERED=1 so logs flush

set -eux
exec > >(tee -a /var/log/bfa-userdata.log) 2>&1
echo "[$(date)] BFA setup start"

REGION=ap-south-1
BUCKET=bharati-fire-agent-991850589981
APP_DIR=/opt/bharati-fire-agent
LOG_DIR=/var/log/bharati-fire-agent
SVC=bharati-fire-agent

apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates curl unzip jq awscli build-essential rsync

mkdir -p "$APP_DIR" "$APP_DIR/data" "$APP_DIR/secrets" "$LOG_DIR" /opt/uv-python
chown -R ubuntu:ubuntu /opt/uv-python

# 1. uv (Python manager) — install system-wide.
curl -LsSf https://astral.sh/uv/install.sh | env HOME=/root sh
install -m 0755 /root/.local/bin/uv /usr/local/bin/uv

# 2. Install Python 3.13 *to a non-/root path* (so service user can exec it).
sudo -u ubuntu env UV_PYTHON_INSTALL_DIR=/opt/uv-python uv python install 3.13
PY=$(find /opt/uv-python -maxdepth 4 -name python3.13 -type f -executable | head -1)
echo "uv-managed python: $PY"
chmod -R a+rX /opt/uv-python

# 3. Fetch agent tarball + unpack.
aws s3 cp "s3://${BUCKET}/agent-latest.tar.gz" /tmp/agent.tar.gz --region "$REGION"
tar -xzf /tmp/agent.tar.gz -C "$APP_DIR"

# 4. Pull secrets → write .env + secrets/*.json (owned by ubuntu).
ANTHROPIC_KEY=$(aws secretsmanager get-secret-value \
    --secret-id bharati-fire/anthropic-api-key \
    --region "$REGION" --query SecretString --output text)
aws secretsmanager get-secret-value \
    --secret-id bharati-fire/gmail-credentials \
    --region "$REGION" --query SecretString --output text > "$APP_DIR/secrets/credentials.json"
aws secretsmanager get-secret-value \
    --secret-id bharati-fire/gmail-token \
    --region "$REGION" --query SecretString --output text > "$APP_DIR/secrets/token.json"

cat > "$APP_DIR/.env" <<ENV
ANTHROPIC_API_KEY=$ANTHROPIC_KEY
GMAIL_CREDENTIALS_PATH=$APP_DIR/secrets/credentials.json
GMAIL_TOKEN_PATH=$APP_DIR/secrets/token.json
GMAIL_ACCOUNT=arnav@metronis.space
DATA_DIR=$APP_DIR/data
SOURCE_DIR=$APP_DIR/data
PYTHONUNBUFFERED=1
ENV

chown -R ubuntu:ubuntu "$APP_DIR" "$LOG_DIR"
chmod 640 "$APP_DIR/.env" "$APP_DIR/secrets"/*.json

# 5. Create venv + install requirements.
cd "$APP_DIR"
sudo -u ubuntu uv venv --python "$PY" .venv
sudo -u ubuntu uv pip install --python .venv/bin/python -r requirements.txt

# 6. systemd unit (use the unit shipped in the tarball; --shadow by default).
cp deploy/bharati-fire-agent.service /etc/systemd/system/${SVC}.service
systemctl daemon-reload
systemctl enable "$SVC"

# 7. CloudWatch agent.
curl -sSL -o /tmp/cw.deb \
    "https://amazoncloudwatch-agent-${REGION}.s3.${REGION}.amazonaws.com/ubuntu/arm64/latest/amazon-cloudwatch-agent.deb"
DEBIAN_FRONTEND=noninteractive dpkg -i /tmp/cw.deb || apt-get -f install -y
mkdir -p /opt/aws/amazon-cloudwatch-agent/etc
cat > /opt/aws/amazon-cloudwatch-agent/etc/bharati-fire.json <<'CW'
{
  "logs": {
    "logs_collected": {
      "files": {
        "collect_list": [
          {"file_path": "/var/log/bharati-fire-agent/watcher.log", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-out"},
          {"file_path": "/var/log/bharati-fire-agent/watcher.err", "log_group_name": "/bharati-fire/watcher", "log_stream_name": "{instance_id}-err"},
          {"file_path": "/var/log/bfa-userdata.log",                "log_group_name": "/bharati-fire/userdata", "log_stream_name": "{instance_id}"}
        ]
      }
    }
  }
}
CW
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a fetch-config -c file:/opt/aws/amazon-cloudwatch-agent/etc/bharati-fire.json -s

# 8. Heartbeat: CloudWatch's silence alarm needs log traffic even on quiet inbox days.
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

# 9. Start the service.
systemctl start "$SVC"
sleep 5
/usr/local/bin/bfa-heartbeat.sh || true
systemctl status "$SVC" --no-pager
echo "[$(date)] BFA setup complete"
