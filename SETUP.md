# Set up Google Cloud

Terraform in [`infra/terraform`](infra/terraform) builds the whole deployment. After that, GitHub Actions deploys with no stored key: it signs in through Workload Identity Federation.

Your credentials never leave your computer. Terraform and `gcloud` run as you, and no service account key is created or downloaded. The design is in [plan/PHASE_1.md](plan/PHASE_1.md#milestone-8-design).

## What gets created

| Piece | Why |
| --- | --- |
| APIs: Compute Engine, Cloud Storage, Secret Manager, Artifact Registry, BigQuery, Vertex AI, IAP, IAM, STS | The VM, the bucket, the warehouse, the deploy, and Gemma for the debate |
| Bucket `bucket_name` | The artifact store. Regional, versioned, uniform access, public access prevented |
| Datasets `bronze_erp_mtdd`, `silver_erp_mtdd`, `gold_erp_mtdd` | The warehouse layers |
| Artifact Registry repository `esl` | The five images: api, pipeline, dbt, cube, superset |
| Service account `esl-runtime` | The VM runs as this: edits the three datasets, runs BigQuery jobs and Gemma, object user on the bucket, reads its secrets and the images |
| Service account `esl-deployer` | GitHub Actions deploys as this: pushes images, sets metadata on `esl-vm` only |
| Service account `esl-eval` | The `eval` workflow runs live debates as this |
| Workload Identity pool `github`, provider `esl-github` | Only this repository; only `main` can act as `esl-deployer` |
| Secrets `esl-*` | Postgres, Cube, and Superset passwords, generated, and the HMAC key the S3 driver uses. Read by the VM at deploy time, never printed |
| VPC `esl`, firewall `esl-vm-allow-iap` | Ingress only from Google's IAP range. Nothing is public |
| VM `esl-vm`, `e2-standard-2`, and disk `esl-data` | Postgres, the API, Cube, Superset, and the MCP server in Docker. The data disk survives the VM and is snapshotted daily |

## Steps

You need the [gcloud CLI](https://cloud.google.com/sdk/docs/install) and [Terraform](https://developer.hashicorp.com/terraform/install) 1.7 or later, logged in as a project owner.

```bash
gcloud auth login
```

```bash
gcloud auth application-default login
```

Write your `.env`. The script asks for each value, keeps what you already have, and saves `.env` readable by you only. Git ignores it, and no value is printed.

```bash
python scripts/gcp_setup.py --init-env
```

Turn it into Terraform's variables (also ignored by git):

```bash
python scripts/gcp_setup.py --tfvars
```

Once per project, make the state bucket:

```bash
infra/bootstrap.sh <project-id>
```

Then build:

```bash
cd infra/terraform && terraform init -backend-config="bucket=<project-id>-tfstate"
```

```bash
terraform plan
```

```bash
terraform apply
```

`terraform output github_variables` prints the repository variables the `deploy` and `eval` workflows read. Add them under Settings, Secrets and variables, Actions, Variables. They are names and ids, not secrets. The VM installs Docker on its first boot, which takes a few minutes. Then run the `deploy` workflow on `main` from the Actions tab; after that every green `ci` run on `main` deploys.

## Moving from gcp_setup.py

If you ran the earlier `scripts/gcp_setup.py` in this project, Terraform adopts what it can instead of failing on it. In `.env`, before `--tfvars`:

| Setting | When |
| --- | --- |
| `ADOPT_GCP_SETUP=1` | `gcp_setup.py` ran. Imports `esl-runtime`, `esl-deployer`, the `github` pool, the `esl-github` provider, and the `esl` repository |
| `ADOPT_BUCKET=1` | The bucket already exists (it does if milestone 1 ran) |
| `ADOPT_DATASETS=bronze` | The datasets that exist: `bronze` after milestone 1, `bronze,silver,gold` after a dbt build |

`terraform plan` then shows imports and in-place updates for those, not creations. The repository variables keep their names, so the ones you already set stay valid; add `GCP_EVAL_SA` from the output.

These `gcp_setup.py` pieces are not adopted. After the first deploy to `esl-vm` works, delete them yourself:

```bash
gcloud compute instances delete esl-control-plane --zone us-central1-a
```

The VM has deletion protection; turn it off first with `gcloud compute instances update esl-control-plane --zone us-central1-a --no-deletion-protection`. Its Postgres held only what you submitted to it; dump it first if that matters.

```bash
gcloud compute firewall-rules delete esl-allow-iap
```

```bash
gcloud secrets delete esl-artifact-store-hmac
```

```bash
gcloud iam roles delete eslVmDeploy --project <project-id>
```

```bash
gcloud iam roles delete eslVmOperations --project <project-id>
```

`gcloud storage hmac list --service-account esl-runtime@<project-id>.iam.gserviceaccount.com` shows the old HMAC key next to the one Terraform made. Deactivate and delete the old one by its access id.

## Reaching the services

Through IAP tunnels, as you. `terraform output tunnel_commands` prints one per service, for example:

```bash
gcloud compute start-iap-tunnel esl-vm 8088 --local-host-port=localhost:8088 --zone us-central1-a
```

Superset is then on `http://localhost:8088`. Its admin password is the secret `esl-superset-admin-password`. Grant `roles/iap.tunnelResourceAccessor` to anyone else who needs a tunnel.

## What costs money

`e2-standard-2` is not in the free tier: about $50 a month running, less when stopped. The 20 GB data disk, its snapshots, the external IP, bucket storage past 5 GB, Artifact Registry past 0.5 GB, and each Gemma debate run (capped at $8 by the code) cost money too.

## Running it again

Safe. `terraform plan` shows what would change; `terraform apply` changes only that. A change to the VM's scripts or the production compose file reaches the VM through metadata, and its deploy timer picks it up within a minute.
