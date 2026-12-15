# The VM: runs the control plane, Cube, Superset, the MCP server, dbt, and Dagster jobs.
# Named as scripts/gcp_setup.py named it, so an existing account is adopted (imports.tf).
resource "google_service_account" "vm" {
  account_id   = "esl-runtime"
  display_name = "ESL VM runtime"
}

# GitHub eval workflow: live debates on Gemma.
resource "google_service_account" "eval" {
  account_id   = "esl-eval"
  display_name = "ESL debate evals from GitHub"
}

# GitHub deploy workflow: pushes images and moves the VM's image tag.
resource "google_service_account" "deployer" {
  account_id   = "esl-deployer"
  display_name = "ESL deploys from GitHub"
}

locals {
  vm_project_roles = [
    "roles/aiplatform.user",
    "roles/bigquery.jobUser",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ]
  eval_project_roles = [
    "roles/aiplatform.user",
    "roles/bigquery.jobUser",
  ]
}

resource "google_project_iam_member" "vm" {
  for_each = toset(local.vm_project_roles)
  project  = var.project_id
  role     = each.value
  member   = google_service_account.vm.member
}

resource "google_project_iam_member" "eval" {
  for_each = toset(local.eval_project_roles)
  project  = var.project_id
  role     = each.value
  member   = google_service_account.eval.member
}

# dbt writes silver and gold, and the bronze job replaces external tables.
resource "google_bigquery_dataset_iam_member" "vm_editor" {
  for_each   = google_bigquery_dataset.layer
  dataset_id = each.value.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = google_service_account.vm.member
}

resource "google_bigquery_dataset_iam_member" "eval_bronze" {
  dataset_id = google_bigquery_dataset.layer["bronze"].dataset_id
  role       = "roles/bigquery.dataViewer"
  member     = google_service_account.eval.member
}

resource "google_storage_bucket_iam_member" "vm_objects" {
  bucket = google_storage_bucket.artifacts.name
  role   = "roles/storage.objectUser"
  member = google_service_account.vm.member
}

# External bronze tables read the landed Parquet.
resource "google_storage_bucket_iam_member" "eval_objects" {
  bucket = google_storage_bucket.artifacts.name
  role   = "roles/storage.objectViewer"
  member = google_service_account.eval.member
}

resource "google_artifact_registry_repository_iam_member" "vm_reader" {
  repository = google_artifact_registry_repository.images.name
  location   = var.region
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.vm.member
}

resource "google_artifact_registry_repository_iam_member" "deployer_writer" {
  repository = google_artifact_registry_repository.images.name
  location   = var.region
  role       = "roles/artifactregistry.writer"
  member     = google_service_account.deployer.member
}

# The deployer sets one metadata key on one instance and reads its guest attributes.
resource "google_compute_instance_iam_member" "deployer_instance" {
  instance_name = google_compute_instance.esl.name
  zone          = var.zone
  role          = "roles/compute.instanceAdmin.v1"
  member        = google_service_account.deployer.member
}

resource "google_service_account_iam_member" "deployer_acts_as_vm" {
  service_account_id = google_service_account.vm.name
  role               = "roles/iam.serviceAccountUser"
  member             = google_service_account.deployer.member
}

# Workload Identity Federation for GitHub Actions. No keys leave Google.
resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github"
  display_name              = "GitHub Actions"
  depends_on                = [google_project_service.enabled]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "esl-github"
  display_name                       = "GitHub OIDC"
  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.repository" = "assertion.repository"
    "attribute.repo_ref"   = "assertion.repository + '@' + assertion.ref"
  }
  attribute_condition = "assertion.repository == '${var.github_repository}'"
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

locals {
  pool = google_iam_workload_identity_pool.github.name
}

# Any workflow run in the repository may run evals.
resource "google_service_account_iam_member" "eval_wif" {
  service_account_id = google_service_account.eval.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${local.pool}/attribute.repository/${var.github_repository}"
}

# Only runs on the deploy ref may deploy.
resource "google_service_account_iam_member" "deployer_wif" {
  service_account_id = google_service_account.deployer.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${local.pool}/attribute.repo_ref/${var.github_repository}@${var.deploy_ref}"
}
