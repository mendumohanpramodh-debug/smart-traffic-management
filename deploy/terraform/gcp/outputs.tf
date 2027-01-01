output "service_url" {
  description = "HTTPS endpoint URL of the deployed Cloud Run v2 service."
  value       = google_cloud_run_v2_service.traffic.uri
}

output "service_name" {
  description = "Name of the Cloud Run v2 service."
  value       = google_cloud_run_v2_service.traffic.name
}

output "service_id" {
  description = "Fully qualified resource ID of the Cloud Run v2 service."
  value       = google_cloud_run_v2_service.traffic.id
}

output "service_account_email" {
  description = "Email address of the dedicated least-privilege Cloud Run runtime service account."
  value       = google_service_account.runtime.email
}

output "artifact_registry_repository_url" {
  description = "Docker push/pull URL prefix for the Artifact Registry repository."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app.repository_id}"
}

output "secret_ids" {
  description = "Map of environment variable names to their Secret Manager secret resource IDs."
  value       = { for k, v in google_secret_manager_secret.app : k => v.secret_id }
}

output "data_bucket_name" {
  description = "Backing GCS bucket name for /app/data when storage_backend is gcs_fuse, otherwise null."
  value       = var.storage_backend == "gcs_fuse" ? local.gcs_data_bucket_name : null
}
