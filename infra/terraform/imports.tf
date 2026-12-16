# Adopt what already exists instead of failing on it. A clean project imports
# nothing: every switch defaults to off. See SETUP.md, "Moving from gcp_setup.py".

locals {
  adopt = var.adopt_gcp_setup ? toset(["adopt"]) : toset([])
}

import {
  for_each = local.adopt
  to       = google_service_account.vm
  id       = "projects/${var.project_id}/serviceAccounts/esl-runtime@${var.project_id}.iam.gserviceaccount.com"
}

import {
  for_each = local.adopt
  to       = google_service_account.deployer
  id       = "projects/${var.project_id}/serviceAccounts/esl-deployer@${var.project_id}.iam.gserviceaccount.com"
}

import {
  for_each = local.adopt
  to       = google_iam_workload_identity_pool.github
  id       = "projects/${var.project_id}/locations/global/workloadIdentityPools/github"
}

import {
  for_each = local.adopt
  to       = google_iam_workload_identity_pool_provider.github
  id       = "projects/${var.project_id}/locations/global/workloadIdentityPools/github/providers/esl-github"
}

import {
  for_each = local.adopt
  to       = google_artifact_registry_repository.images
  id       = "projects/${var.project_id}/locations/${var.region}/repositories/esl"
}

import {
  for_each = var.adopt_bucket ? toset(["adopt"]) : toset([])
  to       = google_storage_bucket.artifacts
  id       = var.bucket_name
}

import {
  for_each = toset(var.adopt_datasets)
  to       = google_bigquery_dataset.layer[each.value]
  id       = "projects/${var.project_id}/datasets/${local.datasets[each.value]}"
}
