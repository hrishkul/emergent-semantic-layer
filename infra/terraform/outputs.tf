output "github_variables" {
  description = "Repository variables for the deploy and eval workflows."
  # The names scripts/gcp_setup.py used, so variables set from it stay valid.
  value = {
    GCP_PROJECT_ID    = var.project_id
    GCP_REGION        = var.region
    GCP_ZONE          = var.zone
    GCP_WIF_PROVIDER  = google_iam_workload_identity_pool_provider.github.name
    GCP_DEPLOY_SA     = google_service_account.deployer.email
    GCP_EVAL_SA       = google_service_account.eval.email
    GCP_AR_REPOSITORY = google_artifact_registry_repository.images.repository_id
    ESL_VM_NAME       = google_compute_instance.esl.name
  }
}

output "bucket" {
  value = google_storage_bucket.artifacts.name
}

output "tunnel_commands" {
  description = "Reach the services through IAP from a workstation."
  value = {
    for name, port in {
      api      = 8091
      superset = 8088
      cube_sql = 15432
      mcp      = 8765
    } : name => "gcloud compute start-iap-tunnel ${google_compute_instance.esl.name} ${port} --local-host-port=localhost:${port} --zone ${var.zone}"
  }
}
