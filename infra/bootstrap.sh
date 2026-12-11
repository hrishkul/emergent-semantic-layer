#!/usr/bin/env bash
# Once per project, before the first terraform init: the APIs Terraform itself
# needs, and a private, versioned bucket for Terraform state.
#
#   infra/bootstrap.sh <project-id> [region]
set -euo pipefail

PROJECT=${1:?usage: infra/bootstrap.sh <project-id> [region]}
REGION=${2:-us-central1}
STATE="gs://${PROJECT}-tfstate"

gcloud services enable \
  cloudresourcemanager.googleapis.com \
  serviceusage.googleapis.com \
  storage.googleapis.com \
  iam.googleapis.com \
  --project "$PROJECT"

if ! gcloud storage buckets describe "$STATE" --project "$PROJECT" >/dev/null 2>&1; then
  gcloud storage buckets create "$STATE" \
    --project "$PROJECT" \
    --location "$REGION" \
    --uniform-bucket-level-access \
    --public-access-prevention
fi
gcloud storage buckets update "$STATE" --versioning

echo "State bucket: $STATE"
echo "Next: cd infra/terraform && terraform init -backend-config=\"bucket=${PROJECT}-tfstate\""
