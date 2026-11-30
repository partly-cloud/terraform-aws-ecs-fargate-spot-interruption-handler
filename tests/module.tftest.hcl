# Checks what the module renders, against a mocked AWS provider (no credentials needed)

mock_provider "aws" {
  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:eu-west-1:123456789012:log-group:/aws/lambda/web-spot"
    }
  }
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/web-spot"
    }
  }
  mock_resource "aws_lambda_function" {
    defaults = {
      arn = "arn:aws:lambda:eu-west-1:123456789012:function:web-spot"
    }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = {
      arn = "arn:aws:events:eu-west-1:123456789012:rule/web-spot"
    }
  }
}

variables {
  name         = "web-spot"
  cluster_arn  = "arn:aws:ecs:eu-west-1:123456789012:cluster/example"
  service_name = "web"
}

run "defaults" {
  command = apply

  assert {
    condition = jsondecode(aws_cloudwatch_event_rule.task_stop.event_pattern).detail == {
      clusterArn    = ["arn:aws:ecs:eu-west-1:123456789012:cluster/example"]
      group         = ["service:web"]
      desiredStatus = ["STOPPED"]
    }
    error_message = "The task stop rule must match the service's stopping tasks only."
  }

  assert {
    condition     = aws_cloudwatch_event_rule.revert.schedule_expression == "rate(60 minutes)" && aws_cloudwatch_event_rule.verify.schedule_expression == "rate(5 minutes)"
    error_message = "Unexpected default schedules."
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_target.revert.input).action == "revert" && jsondecode(aws_cloudwatch_event_target.verify.input).action == "verify"
    error_message = "The scheduled targets must send the revert and verify actions."
  }

  assert {
    condition     = jsondecode(aws_lambda_function.handler.environment[0].variables.NORMAL_STRATEGY) == [{ capacityProvider = "FARGATE_SPOT", weight = 100, base = 1 }, { capacityProvider = "FARGATE", weight = 0, base = 0 }]
    error_message = "The normal strategy must be passed in the ECS API format."
  }

  assert {
    condition     = aws_lambda_function.handler.environment[0].variables.REREGISTER_OLD_TARGET == "true" && aws_lambda_function.handler.environment[0].variables.SNS_TOPIC_ARN == ""
    error_message = "Unexpected default environment."
  }

  assert {
    condition     = aws_lambda_function.handler.timeout == 90 && aws_lambda_function.handler.runtime == "python3.12"
    error_message = "Unexpected Lambda settings."
  }

  assert {
    condition     = contains([for s in jsondecode(aws_iam_role_policy.handler.policy).Statement : s.Sid], "Targets")
    error_message = "Re-registering needs the target permissions."
  }

  assert {
    condition     = !contains([for s in jsondecode(aws_iam_role_policy.handler.policy).Statement : s.Sid], "Notify")
    error_message = "Without a topic there must be no SNS permission."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.handler.policy).Statement : s.Resource if s.Sid == "Service"]) == "arn:aws:ecs:eu-west-1:123456789012:service/example/web"
    error_message = "The service permissions must be scoped to the service."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.handler.policy).Statement : s.Resource if s.Sid == "Targets"]) == ["arn:aws:elasticloadbalancing:eu-west-1:123456789012:targetgroup/*"]
    error_message = "Without target_group_arns the target permissions cover the account's target groups in the region."
  }
}

run "options" {
  command = apply

  variables {
    sns_topic_arn           = "arn:aws:sns:eu-west-1:123456789012:alerts"
    target_group_arns       = ["arn:aws:elasticloadbalancing:eu-west-1:123456789012:targetgroup/web/0123456789abcdef"]
    revert_interval_minutes = 1
    hold_margin_seconds     = 12
    stop_delay_label        = "acme/stop-delay"
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.handler.policy).Statement : s.Resource if s.Sid == "Notify"]) == "arn:aws:sns:eu-west-1:123456789012:alerts"
    error_message = "The SNS permission must be scoped to the topic."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.handler.policy).Statement : s.Resource if s.Sid == "Targets"]) == ["arn:aws:elasticloadbalancing:eu-west-1:123456789012:targetgroup/web/0123456789abcdef"]
    error_message = "target_group_arns must scope the target permissions."
  }

  assert {
    condition     = aws_cloudwatch_event_rule.revert.schedule_expression == "rate(1 minute)"
    error_message = "A one-minute interval needs the singular unit."
  }

  assert {
    condition     = aws_lambda_function.handler.environment[0].variables.HOLD_MARGIN_SECONDS == "12" && aws_lambda_function.handler.environment[0].variables.STOP_DELAY_LABEL == "acme/stop-delay"
    error_message = "The stop delay settings must reach the Lambda."
  }
}

run "without_reregister" {
  command = apply

  variables {
    reregister_old_target = false
  }

  assert {
    condition     = length([for s in jsondecode(aws_iam_role_policy.handler.policy).Statement : s if contains(["Targets", "TargetHealth"], s.Sid)]) == 0
    error_message = "Without re-registering there must be no load balancer permissions."
  }
}

run "rejects_launch_type_capacity_providers" {
  command = plan

  variables {
    fallback_capacity_provider_strategy = [{ capacity_provider = "my-ec2-provider", weight = 1 }]
  }

  expect_failures = [var.fallback_capacity_provider_strategy]
}

run "rejects_an_invalid_cluster_arn" {
  command = plan

  variables {
    cluster_arn = "example"
  }

  expect_failures = [var.cluster_arn]
}
