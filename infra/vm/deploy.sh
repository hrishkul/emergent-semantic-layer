#!/bin/bash
# Pull and start the images and compose file named by instance metadata.
# Run every minute by esl-deploy.timer. Does nothing when nothing changed.
set -euo pipefail

META=http://metadata.google.internal/computeMetadata/v1/instance
meta() { curl -sf -H "Metadata-Flavor: Google" "$META/attributes/$1"; }
cd /opt/esl

# A new deploy script arrives through metadata too.
meta esl-deploy-script > deploy.sh.new
if ! cmp -s deploy.sh.new /opt/esl/deploy.sh; then
  install -m 0755 deploy.sh.new /opt/esl/deploy.sh
  exec /opt/esl/deploy.sh
fi

TAG=$(meta esl-image-tag)
meta esl-compose > compose.yaml.new
WANT=$( (echo "$TAG"; cat compose.yaml.new) | sha256sum | cut -d' ' -f1)
if [ -f deployed ] && [ "$(cat deployed)" = "$WANT" ] && [ -f .env ]; then
  exit 0
fi

PROJECT=$(meta esl-project)
secret() { gcloud secrets versions access latest --secret="esl-$1" --project "$PROJECT"; }
umask 077
cat > .env.new <<ENV
ESL_TAG=$TAG
ESL_REGISTRY=$(meta esl-registry)
BQ_PROJECT=$PROJECT
BQ_LOCATION=$(meta esl-region)
S3_BUCKET=$(meta esl-bucket)
S3_ACCESS_KEY=$(secret s3-access-key)
S3_SECRET_KEY=$(secret s3-secret-key)
POSTGRES_PASSWORD=$(secret postgres-password)
CUBE_API_SECRET=$(secret cube-api-secret)
CUBE_SQL_PASSWORD=$(secret cube-sql-password)
SUPERSET_SECRET_KEY=$(secret superset-secret-key)
SUPERSET_ADMIN_PASSWORD=$(secret superset-admin-password)
ENV
mv .env.new .env
mv compose.yaml.new compose.yaml

docker compose -p esl -f compose.yaml --env-file .env pull --quiet
docker compose -p esl -f compose.yaml --env-file .env up -d --remove-orphans
echo "$WANT" > deployed
curl -sf -X PUT --data "$TAG" -H "Metadata-Flavor: Google" \
  "$META/guest-attributes/esl/deployed-tag"
echo "deployed $TAG"
