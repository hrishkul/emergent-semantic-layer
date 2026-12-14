#!/bin/bash
# Startup script for the ESL control-plane VM. Runs as root at every boot.
#
# Installs Docker once, starts Postgres (pgvector) on the boot disk, and runs a
# small watcher that deploys the API image named in the instance metadata key
# `esl-image`. GitHub Actions deploys by changing that key; it never logs in to
# the VM. The bucket's HMAC key is read from Secret Manager with the VM's own
# identity and written only to a root-only env file. Nothing here prints it.
set -euo pipefail

mkdir -p /opt/esl /var/lib/esl
if ! command -v docker >/dev/null || ! command -v jq >/dev/null; then
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io jq
  systemctl enable --now docker
fi

# An e2-micro has 1 GB of RAM. Swap gives Postgres and the API some room.
if [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
fi
swapon /swapfile 2>/dev/null || true

if [ ! -f /var/lib/esl/pg-password ]; then
  (umask 077 && head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > /var/lib/esl/pg-password)
fi

docker network inspect esl >/dev/null 2>&1 || docker network create esl
if ! docker inspect postgres >/dev/null 2>&1; then
  docker run -d --name postgres --restart unless-stopped --network esl \
    -e POSTGRES_USER=esl -e POSTGRES_DB=esl \
    -e POSTGRES_PASSWORD="$(cat /var/lib/esl/pg-password)" \
    -v /var/lib/esl/postgres:/var/lib/postgresql/data \
    pgvector/pgvector:pg16
fi

cat > /opt/esl/deploy.sh <<'DEPLOY'
#!/bin/bash
# deploy.sh IMAGE: pull IMAGE from this project's Artifact Registry and run the API on it.
set -euo pipefail
IMAGE="$1"
MD=http://metadata.google.internal/computeMetadata/v1
md() { curl -fsS -H 'Metadata-Flavor: Google' "$MD/$1"; }

PROJECT=$(md project/project-id)
REGISTRY=$(md instance/attributes/esl-registry)
case "$IMAGE" in
  "$REGISTRY/$PROJECT/"*) ;;
  *) echo "esl-deploy: refusing an image outside $REGISTRY/$PROJECT: $IMAGE" >&2; exit 1 ;;
esac

current=$(docker inspect -f '{{.Config.Image}}' api 2>/dev/null || true)
running=$(docker inspect -f '{{.State.Running}}' api 2>/dev/null || true)
if [ "$current" = "$IMAGE" ] && [ "$running" = "true" ]; then
  exit 0
fi

TOKEN=$(md instance/service-accounts/default/token | jq -r .access_token)
echo "$TOKEN" | docker login -u oauth2accesstoken --password-stdin "https://$REGISTRY" >/dev/null
docker pull "$IMAGE"

SECRET=$(md instance/attributes/esl-hmac-secret)
HMAC=$(curl -fsS -H "Authorization: Bearer $TOKEN" \
  "https://secretmanager.googleapis.com/v1/projects/$PROJECT/secrets/$SECRET/versions/latest:access" \
  | jq -r .payload.data | base64 -d)
umask 077
{
  echo "DATABASE_URL=postgresql://esl:$(cat /var/lib/esl/pg-password)@postgres:5432/esl"
  echo "ARTIFACT_BACKEND=s3"
  echo "S3_ENDPOINT=https://storage.googleapis.com"
  echo "S3_REGION=$(md instance/attributes/esl-region)"
  echo "S3_BUCKET=$(md instance/attributes/esl-bucket)"
  echo "S3_ACCESS_KEY=$(jq -r .access_key <<<"$HMAC")"
  echo "S3_SECRET_KEY=$(jq -r .secret_key <<<"$HMAC")"
} > /opt/esl/api.env

docker rm -f api >/dev/null 2>&1 || true
docker run -d --name api --restart unless-stopped --network esl -p 8091:8091 \
  --env-file /opt/esl/api.env "$IMAGE" >/dev/null
docker image prune -f >/dev/null
echo "esl-deploy: running $IMAGE"
DEPLOY

cat > /opt/esl/watch.sh <<'WATCH'
#!/bin/bash
# Waits for the esl-image metadata key to change, then deploys it.
URL=http://metadata.google.internal/computeMetadata/v1/instance/attributes/esl-image
etag=0
while true; do
  headers=$(mktemp)
  if image=$(curl -fsS -D "$headers" -H 'Metadata-Flavor: Google' \
      "$URL?wait_for_change=true&timeout_sec=600&last_etag=$etag"); then
    etag=$(awk 'tolower($1)=="etag:" {print $2}' "$headers" | tr -d '\r')
    /opt/esl/deploy.sh "$image" || echo "esl-deploy: deploying $image failed" >&2
  else
    sleep 15  # no esl-image yet: nothing has been deployed
  fi
  rm -f "$headers"
done
WATCH

chmod 700 /opt/esl/deploy.sh /opt/esl/watch.sh

cat > /etc/systemd/system/esl-deploy-watch.service <<'UNIT'
[Unit]
Description=Deploy the ESL API when the esl-image metadata key changes
After=docker.service network-online.target
Wants=network-online.target
Requires=docker.service

[Service]
ExecStart=/opt/esl/watch.sh
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable esl-deploy-watch.service
systemctl restart esl-deploy-watch.service
