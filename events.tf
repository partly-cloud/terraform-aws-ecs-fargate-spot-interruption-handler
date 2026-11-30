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

resource "aws_cloudwatch_event_rule" "revert" {
  name                = "${local.name}-revert"
  description         = "Revert ECS service ${var.service_name} to its normal capacity provider strategy"
  schedule_expression = local.revert_schedule
  tags                = var.tags
}

resource "aws_cloudwatch_event_rule" "verify" {
  name                = "${local.name}-verify"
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
