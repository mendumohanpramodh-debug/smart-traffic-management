terraform {
  required_version = ">= 1.5.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.30.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  required_apis = toset([
    "run.googleapis.com",
    "artifactregistry.googleapis.com",
    "secretmanager.googleapis.com",
    "logging.googleapis.com",
    "iam.googleapis.com",
  ])

  secret_env_map = {
    TRAFFIC_SECRET_KEY     = "${var.service_name}-secret-key"
    TRAFFIC_API_KEY        = "${var.service_name}-api-key"
    TRAFFIC_ADMIN_PASSWORD = "${var.service_name}-admin-password"
  }

  common_labels = merge(
    {
      app        = "smart-traffic-management"
      managed_by = "terraform"
    },
    var.labels,
  )

  create_gcs_bucket    = var.storage_backend == "gcs_fuse" && var.create_gcs_data_bucket
  gcs_data_bucket_name = var.storage_backend == "gcs_fuse" ? (var.create_gcs_data_bucket ? google_storage_bucket.data[0].name : var.gcs_data_bucket_name) : ""

  invoker_members = toset(concat(
    var.invoker_members,
    var.allow_unauthenticated ? ["allUsers"] : [],
  ))
}

# ------------------------------------------------------------------------------
# Required Google Cloud APIs
# ------------------------------------------------------------------------------

resource "google_project_service" "required_apis" {
  for_each = var.enable_apis ? local.required_apis : toset([])

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# ------------------------------------------------------------------------------
# Artifact Registry (Docker image repository)
# ------------------------------------------------------------------------------

resource "google_artifact_registry_repository" "app" {
  project       = var.project_id
  location      = var.region
  repository_id = var.artifact_registry_repository_id
  description   = "Container images for Smart Traffic Management"
  format        = "DOCKER"
  labels        = local.common_labels

  depends_on = [google_project_service.required_apis]
}

# ------------------------------------------------------------------------------
# Dedicated Least-Privilege Runtime Service Account
# ------------------------------------------------------------------------------

resource "google_service_account" "runtime" {
  project      = var.project_id
  account_id   = "${var.service_name}-sa"
  display_name = "Smart Traffic Management Cloud Run Runtime SA"
  description  = "Dedicated least-privilege runtime identity for ${var.service_name} on Cloud Run."

  depends_on = [google_project_service.required_apis]
}

# Allow the runtime service account to emit structured logs to Cloud Logging.
resource "google_project_iam_member" "runtime_log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

# Scope Artifact Registry read access to this repository only.
resource "google_artifact_registry_repository_iam_member" "runtime_image_reader" {
  project    = var.project_id
  location   = google_artifact_registry_repository.app.location
  repository = google_artifact_registry_repository.app.name
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.runtime.email}"
}

# ------------------------------------------------------------------------------
# Secret Manager Secrets (values populated out-of-band; never in Terraform state)
# ------------------------------------------------------------------------------

resource "google_secret_manager_secret" "app" {
  for_each = local.secret_env_map

  project   = var.project_id
  secret_id = each.value
  labels    = local.common_labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.required_apis]
}

# Grant least-privilege Secret Accessor strictly on each application secret.
resource "google_secret_manager_secret_iam_member" "runtime_secret_accessor" {
  for_each = google_secret_manager_secret.app

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

# ------------------------------------------------------------------------------
# Optional Persistent Storage for /app/data (GCS FUSE or Filestore NFS)
# ------------------------------------------------------------------------------

resource "google_storage_bucket" "data" {
  count = local.create_gcs_bucket ? 1 : 0

  project                     = var.project_id
  name                        = var.gcs_data_bucket_name != "" ? var.gcs_data_bucket_name : "${var.project_id}-${var.service_name}-data"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  labels                      = local.common_labels

  versioning {
    enabled = true
  }
}

resource "google_storage_bucket_iam_member" "runtime_data_bucket_access" {
  count = var.storage_backend == "gcs_fuse" ? 1 : 0

  bucket = local.gcs_data_bucket_name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

# ------------------------------------------------------------------------------
# Cloud Logging Error Metric
# ------------------------------------------------------------------------------

resource "google_logging_metric" "service_errors" {
  count = var.enable_error_log_metric ? 1 : 0

  project     = var.project_id
  name        = "${replace(var.service_name, "-", "_")}_error_count"
  description = "Count of ERROR or higher Cloud Run logs for ${var.service_name}."
  filter      = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${var.service_name}\" AND severity>=ERROR"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }

  depends_on = [google_project_service.required_apis]
}

# ------------------------------------------------------------------------------
# Cloud Run v2 Service
# ------------------------------------------------------------------------------

resource "google_cloud_run_v2_service" "traffic" {
  project             = var.project_id
  name                = var.service_name
  location            = var.region
  ingress             = var.ingress
  deletion_protection = var.deletion_protection
  labels              = local.common_labels

  template {
    service_account       = google_service_account.runtime.email
    execution_environment = "EXECUTION_ENVIRONMENT_GEN2"
    timeout               = var.request_timeout

    # Single-instance cap is mandatory: the live camera capture worker,
    # adaptive signal state machine, and in-memory rate limiter are in-process.
    scaling {
      min_instance_count = var.min_instance_count
      max_instance_count = 1
    }

    dynamic "vpc_access" {
      for_each = var.vpc_connector != "" ? [1] : []
      content {
        connector = var.vpc_connector
        egress    = var.vpc_egress
      }
    }

    dynamic "volumes" {
      for_each = var.storage_backend == "gcs_fuse" ? [1] : []
      content {
        name = "traffic-data"
        gcs {
          bucket    = local.gcs_data_bucket_name
          read_only = false
        }
      }
    }

    dynamic "volumes" {
      for_each = var.storage_backend == "filestore" ? [1] : []
      content {
        name = "traffic-data"
        nfs {
          server    = var.filestore_server
          path      = var.filestore_path
          read_only = false
        }
      }
    }

    containers {
      name  = var.service_name
      image = var.container_image

      ports {
        name           = "http1"
        container_port = var.container_port
      }

      resources {
        limits = {
          cpu    = var.cpu
          memory = var.memory
        }
        cpu_idle          = var.cpu_idle
        startup_cpu_boost = true
      }

      env {
        name  = "TRAFFIC_DB_PATH"
        value = "/app/data/traffic.db"
      }

      env {
        name  = "TRAFFIC_LOG_LEVEL"
        value = var.log_level
      }

      env {
        name  = "TRAFFIC_COOKIE_SECURE"
        value = "1"
      }

      env {
        name  = "TRAFFIC_TRUST_PROXY"
        value = "1"
      }

      env {
        name  = "TRAFFIC_ADMIN_USER"
        value = var.admin_user
      }

      env {
        name  = "TRAFFIC_CAMERA_SOURCE"
        value = var.camera_source
      }

      env {
        name  = "TRAFFIC_MODEL"
        value = var.detector_model
      }

      env {
        name = "TRAFFIC_SECRET_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.app["TRAFFIC_SECRET_KEY"].secret_id
            version = var.secret_version
          }
        }
      }

      env {
        name = "TRAFFIC_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.app["TRAFFIC_API_KEY"].secret_id
            version = var.secret_version
          }
        }
      }

      env {
        name = "TRAFFIC_ADMIN_PASSWORD"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.app["TRAFFIC_ADMIN_PASSWORD"].secret_id
            version = var.secret_version
          }
        }
      }

      dynamic "volume_mounts" {
        for_each = var.storage_backend != "none" ? [1] : []
        content {
          name       = "traffic-data"
          mount_path = "/app/data"
        }
      }

      startup_probe {
        initial_delay_seconds = 15
        timeout_seconds       = 5
        period_seconds        = 10
        failure_threshold     = 12

        http_get {
          path = "/healthz"
          port = var.container_port
        }
      }

      liveness_probe {
        initial_delay_seconds = 30
        timeout_seconds       = 5
        period_seconds        = 30
        failure_threshold     = 3

        http_get {
          path = "/healthz"
          port = var.container_port
        }
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  depends_on = [
    google_project_service.required_apis,
    google_secret_manager_secret_iam_member.runtime_secret_accessor,
    google_project_iam_member.runtime_log_writer,
    google_artifact_registry_repository_iam_member.runtime_image_reader,
  ]
}

# ------------------------------------------------------------------------------
# Cloud Run Invoker IAM (private by default)
# ------------------------------------------------------------------------------

resource "google_cloud_run_v2_service_iam_member" "invoker" {
  for_each = local.invoker_members

  project  = google_cloud_run_v2_service.traffic.project
  location = google_cloud_run_v2_service.traffic.location
  name     = google_cloud_run_v2_service.traffic.name
  role     = "roles/run.invoker"
  member   = each.value
}
