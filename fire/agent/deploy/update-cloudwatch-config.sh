#!/bin/bash
set -euo pipefail

LOG_DIR=${LOG_DIR:-/var/log/bharati-fire-agent}
CFG=/opt/aws/amazon-cloudwatch-agent/etc/bharati-fire.json

cat > "$CFG" <<JSON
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
  -a fetch-config -c "file:$CFG" -s
