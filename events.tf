# EventBridge rules that invoke the Lambda function

# Every task of the service that is being stopped. The handler decides whether the stop is a Spot
# interruption. The first event of an interruption has lastStatus DEACTIVATING and is the notice itself.
resource "aws_cloudwatch_event_rule" "task_stop" {
  name        = "${local.name}-task-stop"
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

# Fargate Spot has no capacity for a task of the service, for example after the revert or for a scale-out
resource "aws_cloudwatch_event_rule" "placement" {
  name        = "${local.name}-placement"
  description = "Fargate Spot placement failures of ECS service ${var.service_name}, for the Spot interruption handler"

  event_pattern = jsonencode({
    source      = ["aws.ecs"]
    detail-type = ["ECS Service Action"]
    resources   = [local.service_arn]
    detail = {
      eventName            = ["SERVICE_TASK_PLACEMENT_FAILURE"]
      capacityProviderArns = [local.fargate_spot_capacity_provider_arn]
    }
  })

  tags = var.tags
}

# One-time revert to the normal strategy. Each fallback sets a one-time cron fallback_duration_minutes later and
# enables the rule, and the revert disables it again. Terraform creates the rule disabled with a placeholder
# schedule and ignores the handler's changes to the schedule and state.
resource "aws_cloudwatch_event_rule" "revert" {
  name                = "${local.name}-revert"
  description         = "Revert ECS service ${var.service_name} to its normal capacity provider strategy"
  schedule_expression = "cron(0 0 1 1 ? 2199)"
  state               = "DISABLED"
  tags                = var.tags

  lifecycle {
    ignore_changes = [schedule_expression, state]
  }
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

resource "aws_cloudwatch_event_target" "placement" {
  rule = aws_cloudwatch_event_rule.placement.name
  arn  = aws_lambda_function.handler.arn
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

resource "aws_lambda_permission" "placement" {
  statement_id  = "AllowPlacementRule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.handler.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.placement.arn
}
