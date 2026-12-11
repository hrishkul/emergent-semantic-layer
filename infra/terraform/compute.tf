locals {
  registry = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

# Postgres and Superset state. Kept when the VM is replaced.
resource "google_compute_disk" "data" {
  name = "esl-data"
  type = "pd-balanced"
  zone = var.zone
  size = var.data_disk_gb

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.enabled]
}

resource "google_compute_resource_policy" "daily_snapshot" {
  name   = "esl-data-daily"
  region = var.region

  snapshot_schedule_policy {
    schedule {
      daily_schedule {
        days_in_cycle = 1
        start_time    = "04:00"
      }
    }
    retention_policy {
      max_retention_days    = 14
      on_source_disk_delete = "KEEP_AUTO_SNAPSHOTS"
    }
  }
}

resource "google_compute_disk_resource_policy_attachment" "data" {
  name = google_compute_resource_policy.daily_snapshot.name
  disk = google_compute_disk.data.name
  zone = var.zone
}

resource "google_compute_instance" "esl" {
  name                      = "esl-vm"
  machine_type              = var.machine_type
  zone                      = var.zone
  tags                      = ["esl-vm"]
  allow_stopping_for_update = true

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = 30
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.data.id
    device_name = "esl-data"
  }

  network_interface {
    subnetwork = google_compute_subnetwork.esl.id
    # An ephemeral address for egress (image pulls, Kaggle, Vertex). No NAT gateway.
    # Ingress is closed by the firewall except IAP.
    access_config {}
  }

  service_account {
    email  = google_service_account.vm.email
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  metadata = {
    enable-oslogin          = "TRUE"
    enable-guest-attributes = "TRUE"
    startup-script          = file("${path.module}/../vm/startup.sh")
    esl-deploy-script       = file("${path.module}/../vm/deploy.sh")
    esl-compose             = file("${path.module}/../../deploy/compose.prod.yaml")
    esl-image-tag           = var.image_tag
    esl-registry            = local.registry
    esl-project             = var.project_id
    esl-region              = var.region
    esl-bucket              = google_storage_bucket.artifacts.name
  }

  lifecycle {
    # The deploy workflow moves the image tag. Terraform does not move it back.
    ignore_changes = [metadata["esl-image-tag"]]
  }

  depends_on = [
    google_project_iam_member.vm,
    google_secret_manager_secret_version.esl,
    google_secret_manager_secret_iam_member.vm,
    google_artifact_registry_repository_iam_member.vm_reader,
  ]
}
