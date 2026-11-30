variable "region" {
  description = "AWS region of the cluster."
  type        = string
}

variable "cluster_arn" {
  description = "ARN of an ECS cluster with the FARGATE and FARGATE_SPOT capacity providers."
  type        = string
}

variable "service_name" {
  description = "Name of the ECS service to create."
  type        = string
}

variable "image" {
  description = "Container image that runs its server under delay-stop.sh with a delay of 60 s."
  type        = string
}

variable "container_port" {
  description = "Port the container serves on."
  type        = number
  default     = 80
}

variable "execution_role_arn" {
  description = "ECS task execution role ARN."
  type        = string
}

variable "subnet_ids" {
  description = "Subnets of the service's tasks."
  type        = list(string)
}

variable "security_group_ids" {
  description = "Security groups of the service's tasks."
  type        = list(string)
}

variable "target_group_arn" {
  description = "ARN of an IP target group of the load balancer."
  type        = string
}
