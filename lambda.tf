# Lambda function that handles the task stop events and the scheduled revert and verify runs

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
