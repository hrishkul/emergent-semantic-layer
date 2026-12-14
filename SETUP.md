# Set up Google Cloud

One command on your own machine creates what the control plane needs on Google Cloud. After that, GitHub Actions deploys the API with no stored key.

Your credentials never leave your computer. The script calls `gcloud` as you, and GitHub signs in through Workload Identity Federation, so no service account key is created or downloaded. This follows the infrastructure row in [plan/DECISIONS.md](plan/DECISIONS.md) (Compute Engine for FastAPI and Postgres, Cloud Storage, Secret Manager, Artifact Registry) ahead of the Terraform in milestone 8.

## What gets created

| Piece | Why |
| --- | --- |
| APIs: Compute Engine, Cloud Storage, Secret Manager, Artifact Registry, BigQuery, Vertex AI, IAP, IAM, STS | The VM, the bucket and the deploy, plus BigQuery for the pipeline and Vertex for the Gemma debate you run locally |
| Bucket `GCS_BUCKET` | The artifact store. Created regional, versioned, uniform access, public access prevented. An existing bucket is left exactly as it is. |
| Artifact Registry repository `esl` | Holds the API image |
| Service account `esl-runtime` | The VM runs as this. Object user on the bucket only, reader on `esl`, its one secret, log and metric writer. |
| Secret `esl-artifact-store-hmac` | An HMAC key for `esl-runtime`, which the S3 driver needs for the bucket. The script puts it straight into Secret Manager and never prints it. |
| Firewall rule `esl-allow-iap` | SSH and port 8091 only from Google's IAP range. The API has no login, so it is never public. |
| VM `esl-control-plane`, `e2-micro`, Debian 12, 30 GB | Postgres (pgvector) and the API in Docker. Deletion protection on, since Postgres lives on its disk. |
| Service account `esl-deployer` | GitHub Actions deploys as this. Push to `esl`, and change metadata on this one VM. |
| Workload Identity pool `github`, provider `esl-github` | Only `hrishkul/emergent-semantic-layer` on `main` can act as `esl-deployer` |

The BigQuery dataset is not created here: the pipeline creates `bronze_erp_mtdd` itself, as before. Your existing `agent-bucket-access` account and its HMAC key are not touched.

## Steps

You need the [gcloud CLI](https://cloud.google.com/sdk/docs/install), logged in as an account that owns the project.

```bash
gcloud auth login
```

Create a file named `.env` at the root of your local clone (for example `emergent-semantic-layer/.env`) with the lines in [Your .env](#your-env) below, and fill it in. If you already have a `.env` there with your HMAC key, keep it and add the setup lines you are missing. At least set `GCP_PROJECT_ID` and `GCS_BUCKET` (or `S3_BUCKET`). It is ignored by git and never leaves your computer.

```bash
python scripts/gcp_setup.py --dry-run   # prints every command, runs nothing
python scripts/gcp_setup.py             # creates what is missing, skips what exists
```

It ends by printing the GitHub repository variables the deploy needs. Add them under Settings, Secrets and variables, Actions, Variables, or set `SET_GITHUB_VARIABLES=1` in `.env` and it sets them with `gh`. They are names and ids, not secrets.

The VM installs Docker and starts Postgres on its first boot, which takes a few minutes. Then deploy: Actions, `deploy`, Run workflow on `main`. After that every green CI run on `main` deploys. The deploy sets the VM's `esl-image` metadata key, and a watcher on the VM pulls that image and restarts the API.

## Reaching the API

Through an IAP tunnel, as you:

```bash
gcloud compute start-iap-tunnel esl-control-plane 8091 --local-host-port=localhost:8091 --zone=us-central1-a
curl localhost:8091/health
```

With the tunnel open, `ESL_API_URL=http://localhost:8091` lets the pipeline and the debate submit proposals to it. To look around: `gcloud compute ssh esl-control-plane --zone=us-central1-a --tunnel-through-iap`, then `sudo journalctl -u esl-deploy-watch` or `sudo docker logs api`.

## What costs money

The `e2-micro` and its 30 GB standard disk are inside the always-free limits in `us-central1`, `us-east1` and `us-west1`. The VM's external IP address can be billed by the hour, a few dollars a month. Bucket storage past 5 GB, Artifact Registry past 0.5 GB, and each Gemma debate run on Vertex AI (capped at $8 a run by the code) cost money. Secret Manager stays inside its free tier with one secret.

## Your .env

Copy this into `.env` at the repository root. Every line has a comment. The setup section holds names and settings only. The local-run section has room for your own HMAC key, which stays on your machine like the rest of the file.

```dotenv
# Google Cloud setup for emergent-semantic-layer.
#
# Copy this file to .env in the same folder (the repository root) and fill it
# in. If you already have a .env there, add the lines you are missing instead
# of replacing it. Then run:  python scripts/gcp_setup.py --dry-run
#
# .env stays on your computer and is ignored by git. The setup script reads
# only the first section and uses your own gcloud login; it needs no key.

# ---- Setup (read by scripts/gcp_setup.py) ----

# Your Google Cloud project id (gcloud projects list shows it).
GCP_PROJECT_ID=your-project-id

# Region for the bucket, Artifact Registry and the VM. us-central1 keeps an e2-micro in the free tier.
GCP_REGION=us-central1

# Zone for the VM. Empty means the region plus -a.
GCP_ZONE=us-central1-a

# The only GitHub repository allowed to deploy, as owner/name.
GITHUB_REPO=hrishkul/emergent-semantic-layer

# Optional. Your numeric GitHub user id, so federation also checks the owner.
# Find it with: gh api users/hrishkul --jq .id
GITHUB_OWNER_ID=

# The artifact bucket. Empty means S3_BUCKET below. An existing bucket is left as it is.
GCS_BUCKET=your-bucket-name

# Artifact Registry Docker repository that holds the API image.
AR_REPOSITORY=esl

# Service account the VM runs as (its bucket, its secret, image pulls, logs).
RUNTIME_SA_NAME=esl-runtime

# Service account GitHub Actions deploys as, through federation.
DEPLOY_SA_NAME=esl-deployer

# Secret Manager secret that holds the runtime account's HMAC key for the bucket.
HMAC_SECRET_NAME=esl-artifact-store-hmac

# The VM that runs Postgres and the API.
VM_NAME=esl-control-plane

# e2-micro is always free in us-central1, us-east1 and us-west1. e2-medium for a demo with more room.
VM_MACHINE_TYPE=e2-micro

# Boot disk in GB. 30 GB of standard disk is inside the free tier.
VM_DISK_GB=30

# VPC network for the VM and its firewall rule.
VPC_NETWORK=default

# Workload Identity pool (can be shared with other repos in the same project).
WIF_POOL_ID=github

# Provider for this repository inside that pool.
WIF_PROVIDER_ID=esl-github

# 1 has the script set the GitHub repository variables with gh (needs gh logged in).
# 0 prints them for you to add by hand.
SET_GITHUB_VARIABLES=0

# ---- Local runs (read by esl, not by the setup script) ----
# The app does not load .env by itself: export these, e.g. set -a; . ./.env; set +a

# Control-plane Postgres (docker compose up postgres).
DATABASE_URL=postgresql://esl:esl@127.0.0.1:5432/esl

# dir for a local folder, s3 for the bucket through its XML endpoint.
ARTIFACT_BACKEND=dir
ARTIFACT_DIR=/tmp/esl-artifacts
S3_ENDPOINT=https://storage.googleapis.com
S3_REGION=us-central1
S3_BUCKET=

# HMAC key for your own local runs (plan/CLOUD.md, task P0-7). It stays on this machine.
S3_ACCESS_KEY=
S3_SECRET_KEY=

# BigQuery bronze dataset (Milestone 1).
BQ_PROJECT=
BQ_DATASET=bronze_erp_mtdd
BQ_LOCATION=us-central1

# Where the pipeline and the debate submit proposals.
ESL_API_URL=http://127.0.0.1:8091
ESL_ACTOR=

# Folder with the pinned Kaggle extract, for corpus indexing.
ERP_MTDD_DIR=
```

## Running it again

Safe. Each step checks before it creates. The provider's condition and the VM's startup script are brought in step with `.env` and the repository on every run; a new startup script applies at the VM's next boot.
