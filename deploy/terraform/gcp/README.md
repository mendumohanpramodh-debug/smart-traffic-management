# Smart Traffic Management — GCP Cloud Run & Artifact Registry Terraform Module

Production-ready Infrastructure as Code (IaC) module for deploying **Smart Traffic Management** on Google Cloud Run (v2) with Artifact Registry, Secret Manager, least-privilege IAM, Cloud Logging integration, and optional persistent storage for `/app/data`.

## Architecture Highlights

- **Single-instance safety (`max_instance_count = 1`)**: The live camera capture loop (`LiveWorker`), adaptive signal phase machine, and in-memory rate limiter run in-process. Cloud Run scaling is locked to `max_instance_count = 1` to prevent duplicate camera capture or conflicting signal state.
- **Always-allocated CPU (`cpu_idle = false`)**: Keeps the background detection and signal-control worker running continuously between HTTP requests, paired with `startup_cpu_boost = true` for fast PyTorch/YOLO11 initialization.
- **Health probes on `/healthz`**: Both `startup_probe` and `liveness_probe` target `/healthz` on port `5000` (matching the `Dockerfile`).
- **Zero hardcoded credentials**: `TRAFFIC_SECRET_KEY`, `TRAFFIC_API_KEY`, and `TRAFFIC_ADMIN_PASSWORD` are provisioned as empty Secret Manager secrets and injected via `secret_key_ref`. Secret payloads are added out-of-band via `gcloud` so credentials never appear in Terraform files or `.tfstate`.
- **Dedicated least-privilege Service Account**: Grants only per-secret `roles/secretmanager.secretAccessor`, `roles/logging.logWriter`, repository-scoped `roles/artifactregistry.reader`, and (when GCS FUSE is enabled) bucket-scoped `roles/storage.objectAdmin`.
- **Cloud Logging integration**: Container stdout/stderr and Gunicorn access logs flow automatically to Cloud Logging via `roles/logging.logWriter`, with an optional logs-based metric for `severity>=ERROR`.
- **Optional `/app/data` persistence (Gen2)**: Supports either **Filestore NFS** (`storage_backend = "filestore"`, recommended for SQLite WAL durability) or **GCS FUSE** (`storage_backend = "gcs_fuse"`, suitable for evidence snapshots and non-WAL workloads).

> **Note on SQLite WAL & GCS FUSE**: GCS FUSE does not support full POSIX file locking required by SQLite WAL under heavy concurrent writes. For production persistence of `/app/data/traffic.db`, prefer `storage_backend = "filestore"` (with a Serverless VPC Access connector) or pair GCS FUSE with scheduled logical backups.

## Prerequisites

1. [Terraform](https://developer.hashicorp.com/terraform/install) `>= 1.5.0`
2. [Google Cloud CLI (`gcloud`)](https://cloud.google.com/sdk/docs/install) authenticated with a principal able to manage Cloud Run, Artifact Registry, Secret Manager, IAM, and Cloud Logging:
   ```bash
   gcloud auth application-default login
   gcloud config set project YOUR_PROJECT_ID
   ```
3. Docker (or Cloud Build) to build and push the container image.

## Step 1: Bootstrap Artifact Registry & Secret Manager

Initialize Terraform and create the Artifact Registry repository and Secret Manager secret shells first so you can push the image and populate secret versions before Cloud Run starts its first revision:

```bash
cd deploy/terraform/gcp
terraform init

terraform apply \
  -target=google_project_service.required_apis \
  -target=google_artifact_registry_repository.app \
  -target=google_secret_manager_secret.app \
  -var="project_id=YOUR_PROJECT_ID" \
  -var="region=us-central1" \
  -var="container_image=us-central1-docker.pkg.dev/YOUR_PROJECT_ID/smart-traffic/app:v1.0.0"
```

## Step 2: Populate Secret Manager Versions (Out-of-Band)

Generate strong random credentials and add them directly to Secret Manager without storing them in Terraform variables or git:

```bash
python3 -c 'import secrets; print(secrets.token_hex(32), end="")' \
  | gcloud secrets versions add smart-traffic-management-secret-key --data-file=-

python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")' \
  | gcloud secrets versions add smart-traffic-management-api-key --data-file=-

# Replace with a strong 16+ character bootstrap admin password (no trailing newline)
printf '%s' 'REPLACE_WITH_STRONG_ADMIN_PASSWORD' \
  | gcloud secrets versions add smart-traffic-management-admin-password --data-file=-
```

## Step 3: Build and Push the Container Image

From the repository root:

```bash
gcloud auth configure-docker us-central1-docker.pkg.dev

docker build \
  --build-arg DOWNLOAD_MODELS=1 \
  -t us-central1-docker.pkg.dev/YOUR_PROJECT_ID/smart-traffic/app:v1.0.0 .

docker push us-central1-docker.pkg.dev/YOUR_PROJECT_ID/smart-traffic/app:v1.0.0
```

## Step 4: Plan and Apply

Create a `terraform.tfvars` file (do **not** commit environment-specific `.tfvars` files or `.tfstate` to git):

```hcl
project_id      = "YOUR_PROJECT_ID"
region          = "us-central1"
service_name    = "smart-traffic-management"
container_image = "us-central1-docker.pkg.dev/YOUR_PROJECT_ID/smart-traffic/app:v1.0.0"

# Recommended defaults for CPU YOLO11m inference
cpu                = "4"
memory             = "6Gi"
min_instance_count = 1
cpu_idle           = false

# Keep private by default; grant explicit principals or place behind IAP/LB
allow_unauthenticated = false
invoker_members = [
  "group:traffic-operators@example.gov",
]
```

Review the execution plan and apply:

```bash
terraform plan -out=tfplan
terraform apply tfplan
```

Retrieve the deployed service URL:

```bash
terraform output service_url
```

## Optional: Mounting Persistent Storage at `/app/data`

### Option A: Filestore NFS (Recommended for SQLite WAL)

```hcl
storage_backend  = "filestore"
filestore_server = "10.0.0.2"
filestore_path   = "/traffic_data"
vpc_connector    = "projects/YOUR_PROJECT_ID/locations/us-central1/connectors/traffic-vpc"
vpc_egress       = "PRIVATE_RANGES_ONLY"
```

### Option B: GCS FUSE Bucket

```hcl
storage_backend        = "gcs_fuse"
create_gcs_data_bucket = true
# Optional custom globally-unique bucket name:
# gcs_data_bucket_name = "my-org-smart-traffic-data"
```

## Key Inputs

| Name | Type | Default | Description |
| --- | --- | --- | --- |
| `project_id` | `string` | *(required)* | Target GCP project ID |
| `region` | `string` | `"us-central1"` | GCP region for Cloud Run and Artifact Registry |
| `service_name` | `string` | `"smart-traffic-management"` | Cloud Run service name and resource prefix |
| `container_image` | `string` | *(required)* | Pinned Artifact Registry image URI |
| `container_port` | `number` | `5000` | Application HTTP port |
| `cpu` / `memory` | `string` | `"4"` / `"6Gi"` | Container compute limits |
| `min_instance_count` | `number` | `1` | Minimum instances (`0` or `1`; `max_instance_count` is locked to `1`) |
| `storage_backend` | `string` | `"none"` | `/app/data` mount backend: `none`, `gcs_fuse`, or `filestore` |
| `allow_unauthenticated` | `bool` | `false` | Whether to grant `roles/run.invoker` to `allUsers` |

## Outputs

| Name | Description |
| --- | --- |
| `service_url` | HTTPS URL of the deployed Cloud Run v2 service |
| `service_name` | Cloud Run v2 service name |
| `service_id` | Cloud Run v2 service resource ID |
| `service_account_email` | Dedicated least-privilege runtime service account email |
| `artifact_registry_repository_url` | Docker URL prefix for pushing images |
| `secret_ids` | Map of env var names to Secret Manager secret IDs |
| `data_bucket_name` | GCS bucket name when `storage_backend = "gcs_fuse"`, else `null` |

## Teardown

```bash
terraform destroy -var-file=terraform.tfvars
```
