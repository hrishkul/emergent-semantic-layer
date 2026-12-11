output "github_variables" {
  description = "Repository variables for the deploy and eval workflows."
  value = {
    GCP_PROJECT                    = var.project_id
    GCP_REGION                     = var.region
    GCP_ZONE                       = var.zone
    GCP_WORKLOAD_IDENTITY_PROVIDER = google_iam_workload_identity_pool_provider.github.name
    GCP_SERVICE_ACCOUNT            = google_service_account.eval.email
    GCP_DEPLOYER_SERVICE_ACCOUNT   = google_service_account.deployer.email
    GCP_ARTIFACT_REGISTRY          = local.registry
    GCP_VM                         = google_compute_instance.esl.name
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
