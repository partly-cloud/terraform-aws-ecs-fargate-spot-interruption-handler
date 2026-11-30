variable "region" {
  description = "AWS region of the cluster."
  type        = string
}

variable "cluster_arn" {
  description = "ARN of the ECS cluster."
  type        = string
}

variable "service_name" {
  description = "Name of an existing ECS service that uses a capacity provider strategy with FARGATE_SPOT."
  type        = string
}
