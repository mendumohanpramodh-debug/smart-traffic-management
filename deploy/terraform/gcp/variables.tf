variable "project_id" {
  description = "GCP project ID where Cloud Run, Artifact Registry, and Secret Manager resources are deployed."
  type        = string

  validation {
    condition     = length(trimspace(var.project_id)) > 0
    error_message = "project_id must be a non-empty GCP project ID."
  }
}

variable "region" {
  description = "GCP region for Cloud Run, Artifact Registry, and optional GCS data bucket."
  type        = string
  default     = "us-central1"
}

variable "service_name" {
  description = "Cloud Run v2 service name and prefix for associated IAM/Secret Manager resources."
  type        = string
  default     = "smart-traffic-management"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,48}[a-z0-9]$", var.service_name))
    error_message = "service_name must be lowercase alphanumeric with hyphens, 2-50 characters."
  }
}

variable "artifact_registry_repository_id" {
  description = "Repository ID for the Docker Artifact Registry repository."
  type        = string
  default     = "smart-traffic"
}

variable "container_image" {
  description = "Fully qualified container image URI (prefer pinned digest or release tag in Artifact Registry)."
  type        = string

  validation {
    condition     = length(trimspace(var.container_image)) > 0
    error_message = "container_image must be a non-empty container image URI."
  }
}

variable "container_port" {
  description = "HTTP port exposed by the application container (matches Dockerfile EXPOSE 5000)."
  type        = number
  default     = 5000

  validation {
    condition     = var.container_port >= 1 && var.container_port <= 65535
    error_message = "container_port must be between 1 and 65535."
  }
}

variable "cpu" {
  description = "CPU limit for the Cloud Run container (4 vCPU recommended for CPU YOLO11 inference)."
  type        = string
  default     = "4"
}

variable "memory" {
  description = "Memory limit for the Cloud Run container (6Gi-8Gi recommended for PyTorch/YOLO11)."
  type        = string
  default     = "6Gi"
}

variable "cpu_idle" {
  description = "Whether CPU is throttled outside requests. Keep false so the background LiveWorker thread continues processing frames."
  type        = bool
  default     = false
}

variable "min_instance_count" {
  description = "Minimum Cloud Run instances (0 or 1). Set to 1 to keep the live traffic worker running continuously."
  type        = number
  default     = 1

  validation {
    condition     = var.min_instance_count == 0 || var.min_instance_count == 1
    error_message = "min_instance_count must be 0 or 1 because max_instance_count is locked to 1 for single-worker safety."
  }
}

variable "request_timeout" {
  description = "Cloud Run request timeout (e.g., 300s for video analysis uploads and MJPEG streaming)."
  type        = string
  default     = "300s"
}

variable "ingress" {
  description = "Cloud Run ingress policy (INGRESS_TRAFFIC_ALL, INGRESS_TRAFFIC_INTERNAL_ONLY, or INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER)."
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"

  validation {
    condition = contains([
      "INGRESS_TRAFFIC_ALL",
      "INGRESS_TRAFFIC_INTERNAL_ONLY",
      "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER",
    ], var.ingress)
    error_message = "ingress must be a valid Cloud Run v2 ingress setting."
  }
}

variable "deletion_protection" {
  description = "Whether to enable Cloud Run deletion protection."
  type        = bool
  default     = false
}

variable "allow_unauthenticated" {
  description = "If true, grants roles/run.invoker to allUsers. Keep false behind IAP or authenticated gateways."
  type        = bool
  default     = false
}

variable "invoker_members" {
  description = "Additional IAM principals (e.g., serviceAccount:..., group:...) granted roles/run.invoker."
  type        = list(string)
  default     = []
}

variable "secret_version" {
  description = "Secret Manager version identifier referenced by Cloud Run (e.g., latest or a pinned version number)."
  type        = string
  default     = "latest"
}

variable "storage_backend" {
  description = "Persistent volume backend mounted at /app/data: none, gcs_fuse, or filestore (Filestore NFS recommended for SQLite WAL)."
  type        = string
  default     = "none"

  validation {
    condition     = contains(["none", "gcs_fuse", "filestore"], var.storage_backend)
    error_message = "storage_backend must be one of: none, gcs_fuse, filestore."
  }
}

variable "create_gcs_data_bucket" {
  description = "When storage_backend is gcs_fuse, whether Terraform creates and manages the backing GCS bucket."
  type        = bool
  default     = true
}

variable "gcs_data_bucket_name" {
  description = "GCS bucket name for /app/data when storage_backend is gcs_fuse. Defaults to <project_id>-<service_name>-data if created by Terraform."
  type        = string
  default     = ""
}

variable "filestore_server" {
  description = "Filestore NFS server IP address (required when storage_backend is filestore)."
  type        = string
  default     = ""
}

variable "filestore_path" {
  description = "Filestore NFS export path (e.g., /traffic_data) when storage_backend is filestore."
  type        = string
  default     = "/traffic_data"
}

variable "vpc_connector" {
  description = "Optional Serverless VPC Access connector resource path (required for Filestore NFS or private RTSP camera feeds)."
  type        = string
  default     = ""
}

variable "vpc_egress" {
  description = "VPC egress routing mode when vpc_connector is set (PRIVATE_RANGES_ONLY or ALL_TRAFFIC)."
  type        = string
  default     = "PRIVATE_RANGES_ONLY"

  validation {
    condition     = contains(["PRIVATE_RANGES_ONLY", "ALL_TRAFFIC"], var.vpc_egress)
    error_message = "vpc_egress must be PRIVATE_RANGES_ONLY or ALL_TRAFFIC."
  }
}

variable "enable_apis" {
  description = "Whether Terraform enables required GCP APIs (Cloud Run, Artifact Registry, Secret Manager, Cloud Logging, IAM)."
  type        = bool
  default     = true
}

variable "enable_error_log_metric" {
  description = "Whether to create a Cloud Logging logs-based metric counting ERROR+ entries from the service."
  type        = bool
  default     = true
}

variable "admin_user" {
  description = "Bootstrap administrator username (password is injected exclusively via Secret Manager)."
  type        = string
  default     = "admin"
}

variable "camera_source" {
  description = "Camera or video path passed to TRAFFIC_CAMERA_SOURCE (use Secret Manager or private network for authenticated RTSP URLs)."
  type        = string
  default     = "data/demo.mp4"
}

variable "detector_model" {
  description = "Path to YOLO weights inside the container image."
  type        = string
  default     = "models/yolo11m.pt"
}

variable "log_level" {
  description = "Application log level emitted to Cloud Logging (DEBUG, INFO, WARNING, ERROR)."
  type        = string
  default     = "INFO"

  validation {
    condition     = contains(["DEBUG", "INFO", "WARNING", "ERROR"], var.log_level)
    error_message = "log_level must be one of DEBUG, INFO, WARNING, ERROR."
  }
}

variable "labels" {
  description = "Additional GCP resource labels applied to created resources."
  type        = map(string)
  default     = {}
}
