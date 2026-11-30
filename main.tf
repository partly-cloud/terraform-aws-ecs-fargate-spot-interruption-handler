locals {
  name = coalesce(var.name, "${var.service_name}-spot-interruption-handler")

  # arn:<partition>:ecs:<region>:<account>:cluster/<name>
  cluster_arn_parts = split(":", var.cluster_arn)
  partition         = local.cluster_arn_parts[1]
  region            = local.cluster_arn_parts[3]
  account_id        = local.cluster_arn_parts[4]
  cluster_name      = split("/", var.cluster_arn)[1]

  service_arn = "arn:${local.partition}:ecs:${local.region}:${local.account_id}:service/${local.cluster_name}/${var.service_name}"
  task_arns   = "arn:${local.partition}:ecs:${local.region}:${local.account_id}:task/${local.cluster_name}/*"
  target_group_arns = length(var.target_group_arns) > 0 ? var.target_group_arns : [
    "arn:${local.partition}:elasticloadbalancing:${local.region}:${local.account_id}:targetgroup/*"
  ]

  normal_strategy   = [for s in var.normal_capacity_provider_strategy : { capacityProvider = s.capacity_provider, weight = s.weight, base = s.base }]
  fallback_strategy = [for s in var.fallback_capacity_provider_strategy : { capacityProvider = s.capacity_provider, weight = s.weight, base = s.base }]

  revert_schedule = var.revert_interval_minutes == 1 ? "rate(1 minute)" : "rate(${var.revert_interval_minutes} minutes)"
  verify_schedule = var.verify_interval_minutes == 1 ? "rate(1 minute)" : "rate(${var.verify_interval_minutes} minutes)"
}
