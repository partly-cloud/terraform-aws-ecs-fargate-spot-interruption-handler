# An ECS service on Fargate Spot behind a load balancer, with the stop delay and notifications.
#
# The cluster, network and target group are inputs. The container image must run its server under
# delay-stop.sh (see container/README.md in this module), for example on the nginx image, in front of its
# own entrypoint:
#
#   FROM nginx:1.29
#   COPY delay-stop.sh /usr/local/bin/delay-stop.sh
#   ENTRYPOINT ["/usr/local/bin/delay-stop.sh", "60", "/docker-entrypoint.sh"]
#   CMD ["nginx", "-g", "daemon off;"]

provider "aws" {
  region = var.region
}

locals {
  # Seconds the container keeps serving after its stop signal. Must match the image (delay-stop.sh argument).
  stop_delay_seconds = 60
}

resource "aws_sns_topic" "alerts" {
  name = "${var.service_name}-spot-interruptions"
}

resource "aws_ecs_task_definition" "app" {
  family                   = var.service_name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"
  execution_role_arn       = var.execution_role_arn

  container_definitions = jsonencode([{
    name         = "app"
    image        = var.image
    essential    = true
    portMappings = [{ containerPort = var.container_port, protocol = "tcp" }]

    # Fargate Spot gives a task 120 s from the notice. The stop timeout must cover the stop delay plus the
    # server's own graceful stop.
    stopTimeout = 120

    # Declares the stop delay to the handler, which then keeps the old target registered until a
    # replacement is healthy
    dockerLabels = {
      (module.spot_interruption_handler.stop_delay_label) = tostring(local.stop_delay_seconds)
    }
  }])
}

resource "aws_ecs_service" "app" {
  name            = var.service_name
  cluster         = var.cluster_arn
  task_definition = aws_ecs_task_definition.app.arn
  desired_count   = 1

  # Must match the module's normal_capacity_provider_strategy
  capacity_provider_strategy {
    capacity_provider = "FARGATE_SPOT"
    weight            = 100
    base              = 1
  }
  capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 0
    base              = 0
  }

  # Start the replacement before the old task is stopped during a deployment
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  network_configuration {
    subnets         = var.subnet_ids
    security_groups = var.security_group_ids
  }

  load_balancer {
    target_group_arn = var.target_group_arn
    container_name   = "app"
    container_port   = var.container_port
  }

  # The handler changes the strategy outside Terraform. Without this, an apply during a fallback switches the
  # service back to Fargate Spot at an arbitrary moment.
  lifecycle {
    ignore_changes = [capacity_provider_strategy]
  }
}

module "spot_interruption_handler" {
  source = "../.."

  name         = "${var.service_name}-spot-interruption"
  cluster_arn  = var.cluster_arn
  service_name = var.service_name

  sns_topic_arn     = aws_sns_topic.alerts.arn
  target_group_arns = [var.target_group_arn]

  revert_interval_minutes = 60
  hold_margin_seconds     = 8

  tags = {
    Service = var.service_name
  }
}
