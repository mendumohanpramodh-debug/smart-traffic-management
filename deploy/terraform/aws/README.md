# AWS ECS Fargate + ALB Terraform Module

Production-ready Terraform Infrastructure-as-Code module for deploying **Smart Traffic Management** on AWS ECS Fargate behind an HTTPS Application Load Balancer with persistent Amazon EFS storage.

## Architecture

- **Application Load Balancer (`aws_lb`)**: Terminates TLS 1.3 (`ELBSecurityPolicy-TLS13-1-2-2021-06`) on port `443` using an ACM certificate, permanently redirects HTTP (`80`) to HTTPS (`443`, `HTTP_301`), drops invalid HTTP headers, and monitors `/healthz` for HTTP `200`.
- **ECS Cluster & Single-Instance Fargate Service (`aws_ecs_cluster`, `aws_ecs_service`)**: Runs a single container task (`desired_count = 1`) in private subnets with `deployment_minimum_healthy_percent = 0` and `deployment_maximum_percent = 100`.
  - **Why single-instance?** Smart Traffic runs an in-process video capture worker, adaptive signal controller, and SQLite database (`/app/data/traffic.db`). Replacing in place (`0%` min / `100%` max) prevents concurrent SQLite write contention and live-camera stream conflicts during rollouts.
- **Persistent EFS Volume (`aws_efs_file_system`, `aws_efs_access_point`)**: Encrypted at rest and in transit, mounted at `/app/data` via an IAM-authenticated access point scoped to POSIX UID/GID `10001` (matching the non-root `traffic` user in `Dockerfile`).
- **Secrets Injection**: `TRAFFIC_SECRET_KEY`, `TRAFFIC_API_KEY`, and `TRAFFIC_ADMIN_PASSWORD` are injected at container startup exclusively from AWS Secrets Manager ARNs—no secrets are stored in Terraform state or task environment variables.
- **Observability & Least Privilege**: Structured container logs stream to CloudWatch Logs (`/ecs/<project>-<env>`), Container Insights is enabled, IAM policies are scoped to exact resource ARNs, and security groups restrict traffic strictly along the `ALB -> ECS (5000) -> EFS (2049)` path.

## Prerequisites

1. **Terraform** `>= 1.5.0` and configured AWS credentials (`aws sts get-caller-identity`).
2. **VPC Networking**:
   - At least two **public subnets** in distinct Availability Zones (for the ALB).
   - One or more **private subnets** with outbound HTTPS access (via NAT Gateway or VPC Endpoints for ECR, Secrets Manager, and CloudWatch Logs).
3. **Container Image**: Build and push the `Dockerfile` image to Amazon ECR.
4. **ACM Certificate**: Provision and validate a TLS certificate in AWS Certificate Manager in the target region.
5. **AWS Secrets Manager Secrets**: Create three secrets before running `terraform apply`:

```bash
aws secretsmanager create-secret \
  --name smart-traffic/prod/secret-key \
  --secret-string "$(python3 -c 'import secrets; print(secrets.token_hex(32))')"

aws secretsmanager create-secret \
  --name smart-traffic/prod/api-key \
  --secret-string "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

aws secretsmanager create-secret \
  --name smart-traffic/prod/admin-password \
  --secret-string "REPLACE-WITH-STRONG-ADMIN-PASSWORD"
```

## Deployment

Create a `terraform.tfvars` file (never commit it to Git):

```hcl
aws_region                 = "us-east-1"
environment                = "prod"
container_image            = "123456789012.dkr.ecr.us-east-1.amazonaws.com/smart-traffic:2.0.0"
vpc_id                     = "vpc-0123456789abcdef0"
public_subnet_ids          = ["subnet-0aaa1111", "subnet-0bbb2222"]
private_subnet_ids         = ["subnet-0ccc3333", "subnet-0ddd4444"]
acm_certificate_arn        = "arn:aws:acm:us-east-1:123456789012:certificate/xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
traffic_secret_key_arn     = "arn:aws:secretsmanager:us-east-1:123456789012:secret:smart-traffic/prod/secret-key-XXXXXX"
traffic_api_key_arn        = "arn:aws:secretsmanager:us-east-1:123456789012:secret:smart-traffic/prod/api-key-XXXXXX"
traffic_admin_password_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:smart-traffic/prod/admin-password-XXXXXX"
```

Initialize, plan, and apply:

```bash
cd deploy/terraform/aws
terraform init
terraform plan -var-file=terraform.tfvars -out=tfplan
terraform apply tfplan
```

To tear down non-production environments (set `enable_deletion_protection = false` first):

```bash
terraform destroy -var-file=terraform.tfvars
```

## Key Inputs

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `container_image` | Yes | — | ECR image URI for Smart Traffic |
| `vpc_id` | Yes | — | Target VPC ID |
| `public_subnet_ids` | Yes | — | >= 2 public subnet IDs for ALB |
| `private_subnet_ids` | Yes | — | Private subnet IDs for ECS tasks & EFS |
| `acm_certificate_arn` | Yes | — | ACM TLS certificate ARN for HTTPS listener |
| `traffic_secret_key_arn` | Yes | — | Secrets Manager ARN for `TRAFFIC_SECRET_KEY` |
| `traffic_api_key_arn` | Yes | — | Secrets Manager ARN for `TRAFFIC_API_KEY` |
| `traffic_admin_password_arn` | Yes | — | Secrets Manager ARN for `TRAFFIC_ADMIN_PASSWORD` |
| `aws_region` | No | `us-east-1` | AWS region for deployment and CloudWatch logs |
| `container_port` | No | `5000` | Application container port |
| `task_cpu` / `task_memory` | No | `2048` / `4096` | Fargate CPU units and MiB memory |
| `alb_ingress_cidrs` | No | `["0.0.0.0/0"]` | Allowed client CIDRs for ALB ports 80/443 |
| `kms_key_arn` | No | `null` | Optional KMS key for EFS, logs, and secrets |

## Key Outputs

| Output | Description |
| --- | --- |
| `service_url` | HTTPS URL of the Application Load Balancer |
| `alb_dns_name` / `alb_zone_id` | ALB DNS name and hosted zone ID for Route 53 alias records |
| `ecs_cluster_name` / `ecs_service_name` | ECS cluster and service names |
| `efs_file_system_id` / `efs_access_point_id` | Persistent EFS file system and access point IDs |
| `cloudwatch_log_group_name` | CloudWatch log group for container logs |
