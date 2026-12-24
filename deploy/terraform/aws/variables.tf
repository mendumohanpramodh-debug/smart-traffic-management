variable "aws_region" {
  description = "AWS region where the ECS Fargate stack and CloudWatch logs are deployed."
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Short project identifier used as a prefix for AWS resource names."
  type        = string
  default     = "smart-traffic"

  validation {
    condition     = can(regex("^[a-z0-9-]+$", var.project_name)) && length(var.project_name) <= 20
    error_message = "project_name must be lowercase alphanumeric/hyphens and at most 20 characters."
  }
}

variable "environment" {
  description = "Deployment environment label (e.g., staging, prod)."
  type        = string
  default     = "prod"

  validation {
    condition     = can(regex("^[a-z0-9-]+$", var.environment)) && length(var.environment) <= 12
    error_message = "environment must be lowercase alphanumeric/hyphens and at most 12 characters."
  }
}

variable "container_image" {
  description = "Full container image URI (e.g., <account>.dkr.ecr.<region>.amazonaws.com/smart-traffic:2.0.0)."
  type        = string

  validation {
    condition     = length(trimspace(var.container_image)) > 0
    error_message = "container_image must be a non-empty image URI."
  }
}

variable "container_port" {
  description = "TCP port exposed by the Smart Traffic Gunicorn server inside the container."
  type        = number
  default     = 5000

  validation {
    condition     = var.container_port >= 1 && var.container_port <= 65535
    error_message = "container_port must be a valid TCP port between 1 and 65535."
  }
}

variable "task_cpu" {
  description = "Fargate task CPU units (e.g., 1024 = 1 vCPU, 2048 = 2 vCPU)."
  type        = number
  default     = 2048

  validation {
    condition     = contains([512, 1024, 2048, 4096, 8192, 16384], var.task_cpu)
    error_message = "task_cpu must be a supported Fargate CPU value (512, 1024, 2048, 4096, 8192, or 16384)."
  }
}

variable "task_memory" {
  description = "Fargate task memory in MiB (must be compatible with task_cpu)."
  type        = number
  default     = 4096

  validation {
    condition     = var.task_memory >= 1024
    error_message = "task_memory must be at least 1024 MiB to run YOLO inference safely."
  }
}

variable "vpc_id" {
  description = "ID of the target VPC where the ALB, ECS service, and EFS mount targets run."
  type        = string

  validation {
    condition     = startswith(var.vpc_id, "vpc-")
    error_message = "vpc_id must start with 'vpc-'."
  }
}

variable "public_subnet_ids" {
  description = "List of at least two public subnet IDs across distinct AZs for the ALB."
  type        = list(string)

  validation {
    condition     = length(var.public_subnet_ids) >= 2
    error_message = "Provide at least two public_subnet_ids in different availability zones for the ALB."
  }
}

variable "private_subnet_ids" {
  description = "List of private subnet IDs for the ECS Fargate task and EFS mount targets."
  type        = list(string)

  validation {
    condition     = length(var.private_subnet_ids) >= 1
    error_message = "Provide at least one private_subnet_id for ECS tasks and EFS mount targets."
  }
}

variable "acm_certificate_arn" {
  description = "ARN of the AWS Certificate Manager (ACM) TLS certificate attached to the HTTPS ALB listener."
  type        = string

  validation {
    condition     = startswith(var.acm_certificate_arn, "arn:aws:acm:")
    error_message = "acm_certificate_arn must be a valid ACM certificate ARN."
  }
}

variable "traffic_secret_key_arn" {
  description = "AWS Secrets Manager ARN providing the TRAFFIC_SECRET_KEY session signing secret."
  type        = string

  validation {
    condition     = startswith(var.traffic_secret_key_arn, "arn:aws:secretsmanager:")
    error_message = "traffic_secret_key_arn must be a valid AWS Secrets Manager ARN."
  }
}

variable "traffic_api_key_arn" {
  description = "AWS Secrets Manager ARN providing the TRAFFIC_API_KEY machine API key."
  type        = string

  validation {
    condition     = startswith(var.traffic_api_key_arn, "arn:aws:secretsmanager:")
    error_message = "traffic_api_key_arn must be a valid AWS Secrets Manager ARN."
  }
}

variable "traffic_admin_password_arn" {
  description = "AWS Secrets Manager ARN providing the TRAFFIC_ADMIN_PASSWORD bootstrap admin password."
  type        = string

  validation {
    condition     = startswith(var.traffic_admin_password_arn, "arn:aws:secretsmanager:")
    error_message = "traffic_admin_password_arn must be a valid AWS Secrets Manager ARN."
  }
}

variable "alb_ingress_cidrs" {
  description = "CIDR blocks permitted to reach the ALB on TCP ports 80 and 443."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "alb_internal" {
  description = "Set to true to provision an internal-only ALB instead of an internet-facing ALB."
  type        = bool
  default     = false
}

variable "enable_deletion_protection" {
  description = "Enable AWS deletion protection on the Application Load Balancer."
  type        = bool
  default     = true
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention period in days for ECS container logs."
  type        = number
  default     = 30
}

variable "kms_key_arn" {
  description = "Optional customer-managed KMS key ARN used to encrypt EFS, CloudWatch Logs, and Secrets Manager secrets."
  type        = string
  default     = null
}

variable "admin_username" {
  description = "Bootstrap admin username passed via TRAFFIC_ADMIN_USER."
  type        = string
  default     = "admin"
}

variable "log_level" {
  description = "Application log level passed via TRAFFIC_LOG_LEVEL."
  type        = string
  default     = "INFO"
}

variable "camera_source" {
  description = "Video capture source passed via TRAFFIC_CAMERA_SOURCE (video path or RTSP URL)."
  type        = string
  default     = "data/demo.mp4"
}

variable "model_path" {
  description = "YOLO model weights path inside the container passed via TRAFFIC_MODEL."
  type        = string
  default     = "models/yolo11m.pt"
}

variable "tags" {
  description = "Additional AWS resource tags merged onto all taggable resources."
  type        = map(string)
  default     = {}
}
