variable "project_id" {
  description = "Google Cloud project to deploy into."
  type        = string
}

variable "region" {
  description = "Region for the bucket, BigQuery, Artifact Registry, and the VM."
  type        = string
  default     = "us-central1"
}

variable "zone" {
  description = "Zone for the VM and its data disk."
  type        = string
  default     = "us-central1-a"
}

variable "bucket_name" {
  description = "Artifact store bucket. Globally unique."
  type        = string
}

variable "github_repository" {
  description = "owner/name of the repository whose workflows may deploy and run evals."
  type        = string
  default     = "hrishkul/emergent-semantic-layer"
}

variable "deploy_ref" {
  description = "The only git ref whose workflow runs may deploy."
  type        = string
  default     = "refs/heads/main"
}

variable "machine_type" {
  description = "VM size. e2-standard-2 (8 GB) runs Postgres, the API, Cube, Superset, and the MCP server. Use e2-standard-4 to add Langfuse."
  type        = string
  default     = "e2-standard-2"
}

variable "data_disk_gb" {
  description = "Persistent disk for Postgres and Superset state. It outlives the VM."
  type        = number
  default     = 20
}

variable "ingress_cidrs" {
  description = "CIDRs allowed to reach the service ports directly. Empty means IAP tunnels only."
  type        = list(string)
  default     = []
}

variable "image_tag" {
  description = "Image tag the VM starts with. The deploy workflow moves it after each build."
  type        = string
  default     = "latest"
}

variable "adopt_gcp_setup" {
  description = "true when scripts/gcp_setup.py already ran in this project: Terraform imports the runtime and deployer accounts, the GitHub pool and provider, and the esl repository instead of creating them."
  type        = bool
  default     = false
}

variable "adopt_bucket" {
  description = "true when bucket_name already exists: Terraform imports it instead of creating it."
  type        = bool
  default     = false
}

variable "adopt_datasets" {
  description = "Layers whose BigQuery dataset already exists, e.g. [\"bronze\"] after milestone 1 or [\"bronze\", \"silver\", \"gold\"] after a dbt build."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for layer in var.adopt_datasets : contains(["bronze", "silver", "gold"], layer)])
    error_message = "adopt_datasets holds bronze, silver, or gold."
  }
}
