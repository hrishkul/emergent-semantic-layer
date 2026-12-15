terraform {
  required_version = ">= 1.7" # import blocks with for_each

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # State lives in a bucket made once per project by infra/bootstrap.sh:
  #   terraform init -backend-config="bucket=<project>-tfstate"
  backend "gcs" {
    prefix = "esl"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone
}
