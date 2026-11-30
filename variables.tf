variable "name" {
  description = "Name of the Lambda function, its IAM role and log group, and prefix of the EventBridge rules. Defaults to \"<service_name>-spot-interruption-handler\"."
  type        = string
  default     = null

  validation {
    condition     = var.name == null || can(regex("^[A-Za-z0-9_-]{1,54}$", var.name))
    error_message = "name must be 1 to 54 letters, digits, hyphens or underscores (EventBridge rule names add up to 10 characters)."
  }
}

variable "cluster_arn" {
  description = "ARN of the ECS cluster that runs the service."
  type        = string

  validation {
    condition     = can(regex("^arn:[^:]+:ecs:[^:]+:[0-9]{12}:cluster/[^/]+$", var.cluster_arn))
    error_message = "cluster_arn must be an ECS cluster ARN, for example arn:aws:ecs:eu-west-1:123456789012:cluster/my-cluster."
  }
}

variable "service_name" {
  description = "Name of the ECS service to handle. The service must use a capacity provider strategy, not a launch type."
  type        = string
}

variable "normal_capacity_provider_strategy" {
  description = "Capacity provider strategy the service runs with normally, and that the scheduled revert switches back to."
  type = list(object({
    capacity_provider = string
    weight            = number
    base              = optional(number, 0)
  }))
  default = [
    { capacity_provider = "FARGATE_SPOT", weight = 100, base = 1 },
    { capacity_provider = "FARGATE", weight = 0, base = 0 },
  ]

  validation {
    condition     = length(var.normal_capacity_provider_strategy) > 0 && alltrue([for s in var.normal_capacity_provider_strategy : contains(["FARGATE", "FARGATE_SPOT"], s.capacity_provider)])
    error_message = "normal_capacity_provider_strategy may only use the capacity providers FARGATE and FARGATE_SPOT."
  }
}

variable "fallback_capacity_provider_strategy" {
  description = "Capacity provider strategy the service is switched to after a Spot interruption."
  type = list(object({
    capacity_provider = string
    weight            = number
    base              = optional(number, 0)
  }))
  default = [
    { capacity_provider = "FARGATE", weight = 100, base = 1 },
    { capacity_provider = "FARGATE_SPOT", weight = 0, base = 0 },
  ]

  validation {
    condition     = length(var.fallback_capacity_provider_strategy) > 0 && alltrue([for s in var.fallback_capacity_provider_strategy : contains(["FARGATE", "FARGATE_SPOT"], s.capacity_provider)])
    error_message = "fallback_capacity_provider_strategy may only use the capacity providers FARGATE and FARGATE_SPOT."
  }
}

variable "revert_interval_minutes" {
  description = "Interval of the scheduled revert to the normal strategy. The schedule is free-running: a fallback lasts between 0 and this many minutes."
  type        = number
  default     = 60

  validation {
    condition     = var.revert_interval_minutes >= 1 && floor(var.revert_interval_minutes) == var.revert_interval_minutes
    error_message = "revert_interval_minutes must be a whole number of at least 1."
  }
}

variable "verify_interval_minutes" {
  description = "Interval of the check that rolls a stuck deployment under the normal strategy back to the fallback strategy."
  type        = number
  default     = 5

  validation {
    condition     = var.verify_interval_minutes >= 1 && floor(var.verify_interval_minutes) == var.verify_interval_minutes
    error_message = "verify_interval_minutes must be a whole number of at least 1."
  }
}

variable "stuck_deployment_minutes" {
  description = "Age after which a deployment under the normal strategy that is still IN_PROGRESS or FAILED counts as stuck, for example when Fargate Spot has no capacity."
  type        = number
  default     = 10

  validation {
    condition     = var.stuck_deployment_minutes >= 1
    error_message = "stuck_deployment_minutes must be at least 1."
  }
}

variable "sns_topic_arn" {
  description = "Optional SNS topic that receives a message when the handler switches the strategy. A topic encrypted with a customer managed KMS key also needs kms:GenerateDataKey and kms:Decrypt for the Lambda role, which this module does not grant."
  type        = string
  default     = null
}

variable "reregister_old_target" {
  description = "Keep an interrupted task in the service's load balancer target groups while it still serves: register its IP again after ECS drains it, and deregister it when it stops. Has no effect on a service without a load balancer."
  type        = bool
  default     = true
}

variable "target_group_arns" {
  description = "Target groups the Lambda may register and deregister targets in. The handler finds the service's target groups itself, this only scopes the IAM policy. Empty allows all target groups in the cluster's account and region."
  type        = list(string)
  default     = []
}

variable "stop_delay_label" {
  description = "Docker label on a container definition that declares how many seconds the container keeps serving after its stop signal. The handler then keeps the old target registered until a replacement is healthy."
  type        = string
  default     = "spot-interruption-handler.stop-delay-seconds"
}

variable "hold_margin_seconds" {
  description = "The old target is deregistered this many seconds before the declared stop delay ends, the time the server needs for its graceful stop."
  type        = number
  default     = 8

  validation {
    condition     = var.hold_margin_seconds >= 0
    error_message = "hold_margin_seconds must not be negative."
  }
}

variable "lambda_timeout" {
  description = "Timeout of the Lambda function in seconds. The invocation for the STOPPING event holds the old target for up to the stop delay minus hold_margin_seconds, so keep it above that."
  type        = number
  default     = 90

  validation {
    condition     = var.lambda_timeout >= 30 && var.lambda_timeout <= 900
    error_message = "lambda_timeout must be between 30 and 900 seconds."
  }
}

variable "log_retention_in_days" {
  description = "Retention of the Lambda log group."
  type        = number
  default     = 30
}

variable "log_kms_key_id" {
  description = "Optional KMS key ARN to encrypt the Lambda log group."
  type        = string
  default     = null
}

variable "role_permissions_boundary" {
  description = "Optional permissions boundary ARN for the Lambda IAM role."
  type        = string
  default     = null
}

variable "tags" {
  description = "Tags for all resources."
  type        = map(string)
  default     = {}
}
