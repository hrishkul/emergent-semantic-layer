#!/bin/bash
# Runs on every boot of esl-vm. Idempotent. Values come from instance metadata.
set -euo pipefail

META=http://metadata.google.internal/computeMetadata/v1/instance/attributes
meta() { curl -sf -H "Metadata-Flavor: Google" "$META/$1"; }

# Data disk: Postgres and Superset state. It outlives the VM.
DEV=/dev/disk/by-id/google-esl-data
MNT=/mnt/esl-data
if ! blkid "$DEV" >/dev/null 2>&1; then
  mkfs.ext4 -q -m 0 -E lazy_itable_init=0,lazy_journal_init=0,discard "$DEV"
fi
mkdir -p "$MNT"
grep -q " $MNT " /etc/fstab || echo "$DEV $MNT ext4 discard,defaults,nofail 0 2" >> /etc/fstab
mountpoint -q "$MNT" || mount "$MNT"
mkdir -p "$MNT/postgres" "$MNT/superset"
chown 1000:1000 "$MNT/superset"  # the superset user in its image

# Docker Engine and the Compose plugin, from Docker's Debian repository.
if ! command -v docker >/dev/null 2>&1; then
  apt-get update -q
  apt-get install -y -q ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $VERSION_CODENAME stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi
gcloud auth configure-docker "$(meta esl-region)-docker.pkg.dev" --quiet

# The deploy loop: every minute, start what the metadata names.
mkdir -p /opt/esl
meta esl-deploy-script > /opt/esl/deploy.sh
chmod 0755 /opt/esl/deploy.sh
cat > /etc/systemd/system/esl-deploy.service <<'UNIT'
[Unit]
Description=Start the ESL services named by instance metadata
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=oneshot
ExecStart=/opt/esl/deploy.sh
UNIT
cat > /etc/systemd/system/esl-deploy.timer <<'UNIT'
[Unit]
Description=Check instance metadata for a new ESL deploy every minute

[Timer]
OnBootSec=30s
OnUnitActiveSec=60s

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now esl-deploy.timer
systemctl start esl-deploy.service
