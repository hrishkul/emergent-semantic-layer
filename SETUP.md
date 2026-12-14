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

Then write your `.env`. The script asks for each value, shows the default in brackets, and saves `.env` at the root of your local clone, readable by you only. Git ignores it, and no value is ever committed or printed. If you already have a `.env` there, its values become the defaults and any other lines in it are kept. Hidden values, such as your own HMAC key for local runs, are typed without echo.

```bash
python scripts/gcp_setup.py --init-env
```

```bash
python scripts/gcp_setup.py --dry-run   # prints every command, runs nothing
python scripts/gcp_setup.py             # creates what is missing, skips what exists
```

The setup run ends by printing the GitHub repository variables the deploy needs. Add them under Settings, Secrets and variables, Actions, Variables, or set `SET_GITHUB_VARIABLES=1` in `.env` and it sets them with `gh`. They are names and ids, not secrets.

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

## Running it again

Safe. Each step checks before it creates. The provider's condition and the VM's startup script are brought in step with `.env` and the repository on every run; a new startup script applies at the VM's next boot.
