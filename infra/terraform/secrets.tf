# Generated once and kept in Secret Manager. The VM reads them at deploy time.
# Values also sit in Terraform state, which is why state lives in a private bucket.

resource "random_password" "generated" {
  for_each = toset([
    "postgres-password",
    "cube-api-secret",
    "cube-sql-password",
    "superset-secret-key",
    "superset-admin-password",
  ])
  length  = 40
  special = false
}

# The artifact store speaks S3 to Cloud Storage, so the VM account has an HMAC key.
resource "google_storage_hmac_key" "vm" {
  service_account_email = google_service_account.vm.email
}

locals {
  secret_values = merge(
    { for name, password in random_password.generated : name => password.result },
    {
      "s3-access-key" = google_storage_hmac_key.vm.access_id
      "s3-secret-key" = google_storage_hmac_key.vm.secret
    },
  )
}

resource "google_secret_manager_secret" "esl" {
  for_each  = nonsensitive(toset(keys(local.secret_values)))
  secret_id = "esl-${each.value}"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_secret_manager_secret_version" "esl" {
  for_each    = google_secret_manager_secret.esl
  secret      = each.value.id
  secret_data = local.secret_values[each.key]
}

resource "google_secret_manager_secret_iam_member" "vm" {
  for_each  = google_secret_manager_secret.esl
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.vm.member
}
