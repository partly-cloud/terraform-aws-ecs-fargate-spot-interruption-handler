# Lambda function that handles the task stop events, the Fargate Spot placement failures and the revert

resource "aws_cloudwatch_log_group" "handler" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = var.log_retention_in_days
  kms_key_id        = var.log_kms_key_id
  tags              = var.tags
}

# The package is prebuilt and committed (scripts/build-handler-zip.py), so a saved plan can be applied in
# another job or on another machine, where a zip built at plan time would be missing
resource "aws_lambda_function" "handler" {
  function_name    = local.name
  description      = "Fargate Spot interruption handler for ECS service ${var.service_name}"
  role             = aws_iam_role.handler.arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  memory_size      = 128
  timeout          = var.lambda_timeout
  filename         = "${path.module}/dist/handler.zip"
  source_code_hash = filebase64sha256("${path.module}/dist/handler.zip")

  environment {
    variables = {
      CLUSTER_ARN               = var.cluster_arn
      SERVICE_NAME              = var.service_name
      NORMAL_STRATEGY           = jsonencode(local.normal_strategy)
      FALLBACK_STRATEGY         = jsonencode(local.fallback_strategy)
      FALLBACK_DURATION_MINUTES = tostring(var.fallback_duration_minutes)
      REVERT_RULE_NAME          = aws_cloudwatch_event_rule.revert.name
      SNS_TOPIC_ARN             = var.sns_topic_arn != null ? var.sns_topic_arn : ""
      REREGISTER_OLD_TARGET     = tostring(var.reregister_old_target)
      STOP_DELAY_LABEL          = var.stop_delay_label
      HOLD_MARGIN_SECONDS       = tostring(var.hold_margin_seconds)
    }
  }

  # Without the log group first, the first invocation creates it and the log group resource then fails
  depends_on = [aws_cloudwatch_log_group.handler, aws_iam_role_policy.handler]

  tags = var.tags
}
