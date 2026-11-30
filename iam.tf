# IAM role of the Lambda function, scoped to the service, its tasks, the log group, the revert rule, the target
# groups and the SNS topic

resource "aws_iam_role" "handler" {
  name                 = local.name
  permissions_boundary = var.role_permissions_boundary

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })

  tags = var.tags

  lifecycle {
    precondition {
      condition     = can(regex("^[A-Za-z0-9_-]{1,54}$", local.name))
      error_message = "The default name \"${local.name}\" is longer than 54 characters or has characters other than letters, digits, hyphens and underscores. Set name explicitly."
    }
  }
}

resource "aws_iam_role_policy" "handler" {
  name = "spot-interruption-handler"
  role = aws_iam_role.handler.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid      = "Logs"
          Effect   = "Allow"
          Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
          Resource = "${aws_cloudwatch_log_group.handler.arn}:*"
        },
        {
          Sid      = "Service"
          Effect   = "Allow"
          Action   = ["ecs:DescribeServices", "ecs:UpdateService"]
          Resource = local.service_arn
        },
        {
          Sid      = "Tasks"
          Effect   = "Allow"
          Action   = ["ecs:DescribeTasks"]
          Resource = local.task_arns
        },
        {
          # Sets the one-time schedule of the revert rule, and disables it after the revert
          Sid      = "RevertSchedule"
          Effect   = "Allow"
          Action   = ["events:DescribeRule", "events:PutRule", "events:DisableRule"]
          Resource = aws_cloudwatch_event_rule.revert.arn
        },
        {
          # Reads the stop delay label. The action does not support resource-level permissions.
          Sid      = "TaskDefinitions"
          Effect   = "Allow"
          Action   = ["ecs:DescribeTaskDefinition"]
          Resource = "*"
        },
      ],
      [for statement in [
        {
          # The action does not support resource-level permissions
          Sid      = "TargetHealth"
          Effect   = "Allow"
          Action   = ["elasticloadbalancing:DescribeTargetHealth"]
          Resource = "*"
        },
        {
          Sid      = "Targets"
          Effect   = "Allow"
          Action   = ["elasticloadbalancing:RegisterTargets", "elasticloadbalancing:DeregisterTargets"]
          Resource = local.target_group_arns
        },
      ] : statement if var.reregister_old_target],
      [for statement in [
        {
          Sid      = "Notify"
          Effect   = "Allow"
          Action   = ["sns:Publish"]
          Resource = var.sns_topic_arn
        },
      ] : statement if var.sns_topic_arn != null],
    )
  })
}
