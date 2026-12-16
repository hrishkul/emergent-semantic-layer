resource "google_compute_network" "esl" {
  name                    = "esl"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.enabled]
}

resource "google_compute_subnetwork" "esl" {
  name          = "esl-${var.region}"
  network       = google_compute_network.esl.id
  region        = var.region
  ip_cidr_range = "10.10.0.0/24"
}

locals {
  # API, Superset, Cube REST, Cube SQL, MCP over HTTP.
  service_ports = ["8091", "8088", "4000", "15432", "8765"]
}

# Not "esl-allow-iap": scripts/gcp_setup.py made a rule by that name on the default network.
# Identity-Aware Proxy tunnels: SSH and the service ports, for people with IAP access.
resource "google_compute_firewall" "iap" {
  name          = "esl-vm-allow-iap"
  network       = google_compute_network.esl.id
  direction     = "INGRESS"
  source_ranges = ["35.235.240.0/20"]
  target_tags   = ["esl-vm"]

  allow {
    protocol = "tcp"
    ports    = concat(["22"], local.service_ports)
  }
}

# Off unless ingress_cidrs is set.
resource "google_compute_firewall" "direct" {
  count         = length(var.ingress_cidrs) > 0 ? 1 : 0
  name          = "esl-vm-allow-direct"
  network       = google_compute_network.esl.id
  direction     = "INGRESS"
  source_ranges = var.ingress_cidrs
  target_tags   = ["esl-vm"]

  allow {
    protocol = "tcp"
    ports    = local.service_ports
  }
}
