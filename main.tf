locals {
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

# -----------------------------------------------------------------------------------------------------------
# Lambda function
# -----------------------------------------------------------------------------------------------------------

data "archive_file" "handler" {
  type             = "zip"
  source_file      = "${path.module}/src/index.py"
  output_path      = "${path.module}/.build/${var.name}.zip"
  output_file_mode = "0644"
}

resource "aws_cloudwatch_log_group" "handler" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = var.log_retention_in_days
  kms_key_id        = var.log_kms_key_id
  tags              = var.tags
}

resource "aws_lambda_function" "handler" {
  function_name    = var.name
  description      = "Fargate Spot interruption handler for ECS service ${var.service_name}"
  role             = aws_iam_role.handler.arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 128
  timeout          = var.lambda_timeout
  filename         = data.archive_file.handler.output_path
  source_code_hash = data.archive_file.handler.output_base64sha256

  environment {
    variables = {
      CLUSTER_ARN              = var.cluster_arn
      SERVICE_NAME             = var.service_name
      NORMAL_STRATEGY          = jsonencode(local.normal_strategy)
      FALLBACK_STRATEGY        = jsonencode(local.fallback_strategy)
      REVERT_INTERVAL_MINUTES  = tostring(var.revert_interval_minutes)
      STUCK_DEPLOYMENT_MINUTES = tostring(var.stuck_deployment_minutes)
      SNS_TOPIC_ARN            = var.sns_topic_arn != null ? var.sns_topic_arn : ""
      REREGISTER_OLD_TARGET    = tostring(var.reregister_old_target)
      STOP_DELAY_LABEL         = var.stop_delay_label
      HOLD_MARGIN_SECONDS      = tostring(var.hold_margin_seconds)
    }
  }

  # Without the log group first, the first invocation creates it and the log group resource then fails
  depends_on = [aws_cloudwatch_log_group.handler, aws_iam_role_policy.handler]

  tags = var.tags
}

# -----------------------------------------------------------------------------------------------------------
# IAM
# -----------------------------------------------------------------------------------------------------------

resource "aws_iam_role" "handler" {
  name                 = var.name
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

# -----------------------------------------------------------------------------------------------------------
# EventBridge rules
# -----------------------------------------------------------------------------------------------------------

# Every task of the service that is being stopped. The handler decides whether the stop is a Spot
# interruption. The first event of an interruption has lastStatus DEACTIVATING and is the notice itself.
resource "aws_cloudwatch_event_rule" "task_stop" {
  name        = "${var.name}-task-stop"
  description = "Task stops of ECS service ${var.service_name}, for the Spot interruption handler"

  event_pattern = jsonencode({
    source      = ["aws.ecs"]
    detail-type = ["ECS Task State Change"]
    detail = {
      clusterArn    = [var.cluster_arn]
      group         = ["service:${var.service_name}"]
      desiredStatus = ["STOPPED"]
    }
  })

  tags = var.tags
}

resource "aws_cloudwatch_event_rule" "revert" {
  name                = "${var.name}-revert"
  description         = "Revert ECS service ${var.service_name} to its normal capacity provider strategy"
  schedule_expression = local.revert_schedule
  tags                = var.tags
}

resource "aws_cloudwatch_event_rule" "verify" {
  name                = "${var.name}-verify"
  description         = "Roll a stuck deployment of ECS service ${var.service_name} back to the fallback strategy"
  schedule_expression = local.verify_schedule
  tags                = var.tags
}

resource "aws_cloudwatch_event_target" "task_stop" {
  rule = aws_cloudwatch_event_rule.task_stop.name
  arn  = aws_lambda_function.handler.arn
}

resource "aws_cloudwatch_event_target" "revert" {
  rule  = aws_cloudwatch_event_rule.revert.name
  arn   = aws_lambda_function.handler.arn
  input = jsonencode({ action = "revert" })
}

resource "aws_cloudwatch_event_target" "verify" {
  rule  = aws_cloudwatch_event_rule.verify.name
  arn   = aws_lambda_function.handler.arn
  input = jsonencode({ action = "verify" })
}

resource "aws_lambda_permission" "task_stop" {
  statement_id  = "AllowTaskStopRule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.handler.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.task_stop.arn
}

resource "aws_lambda_permission" "revert" {
  statement_id  = "AllowRevertRule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.handler.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.revert.arn
}

resource "aws_lambda_permission" "verify" {
  statement_id  = "AllowVerifyRule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.handler.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.verify.arn
}
