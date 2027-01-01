output "alb_dns_name" {
  description = "DNS name of the Application Load Balancer."
  value       = aws_lb.app.dns_name
}

output "alb_zone_id" {
  description = "Canonical hosted zone ID of the ALB (for Route 53 alias records)."
  value       = aws_lb.app.zone_id
}

output "alb_arn" {
  description = "ARN of the Application Load Balancer."
  value       = aws_lb.app.arn
}

output "service_url" {
  description = "HTTPS endpoint URL served by the Application Load Balancer."
  value       = "https://${aws_lb.app.dns_name}"
}

output "ecs_cluster_name" {
  description = "Name of the ECS cluster."
  value       = aws_ecs_cluster.main.name
}

output "ecs_cluster_arn" {
  description = "ARN of the ECS cluster."
  value       = aws_ecs_cluster.main.arn
}

output "ecs_service_name" {
  description = "Name of the single-instance ECS Fargate service."
  value       = aws_ecs_service.app.name
}

output "ecs_task_definition_arn" {
  description = "ARN of the active ECS task definition revision."
  value       = aws_ecs_task_definition.app.arn
}

output "efs_file_system_id" {
  description = "ID of the encrypted EFS file system backing /app/data."
  value       = aws_efs_file_system.data.id
}

output "efs_access_point_id" {
  description = "ID of the EFS access point enforcing UID/GID 10001 on /data."
  value       = aws_efs_access_point.data.id
}

output "cloudwatch_log_group_name" {
  description = "Name of the CloudWatch Logs group capturing container stdout/stderr."
  value       = aws_cloudwatch_log_group.app.name
}

output "alb_security_group_id" {
  description = "Security group ID attached to the ALB."
  value       = aws_security_group.alb.id
}

output "ecs_tasks_security_group_id" {
  description = "Security group ID attached to the ECS Fargate tasks."
  value       = aws_security_group.ecs_tasks.id
}

output "efs_security_group_id" {
  description = "Security group ID attached to the EFS mount targets."
  value       = aws_security_group.efs.id
}

output "ecs_execution_role_arn" {
  description = "ARN of the ECS task execution IAM role."
  value       = aws_iam_role.ecs_execution.arn
}

output "ecs_task_role_arn" {
  description = "ARN of the ECS task IAM role."
  value       = aws_iam_role.ecs_task.arn
}
