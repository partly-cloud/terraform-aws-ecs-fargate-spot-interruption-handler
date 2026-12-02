output "lambda_function_arn" {
  description = "ARN of the handler Lambda function."
  value       = aws_lambda_function.handler.arn
}

output "lambda_function_name" {
  description = "Name of the handler Lambda function."
  value       = aws_lambda_function.handler.function_name
}

output "lambda_role_arn" {
  description = "ARN of the Lambda IAM role, for example to grant KMS access for an encrypted SNS topic."
  value       = aws_iam_role.handler.arn
}

output "lambda_role_name" {
  description = "Name of the Lambda IAM role."
  value       = aws_iam_role.handler.name
}

output "log_group_name" {
  description = "Name of the Lambda log group."
  value       = aws_cloudwatch_log_group.handler.name
}

output "event_rule_arns" {
  description = "ARNs of the EventBridge rules: task_stop, placement and revert."
  value = {
    task_stop = aws_cloudwatch_event_rule.task_stop.arn
    placement = aws_cloudwatch_event_rule.placement.arn
    revert    = aws_cloudwatch_event_rule.revert.arn
  }
}

output "stop_delay_label" {
  description = "Docker label that declares a container's stop delay to the handler. Set it on the container definition together with the delay in the image."
  value       = var.stop_delay_label
}
