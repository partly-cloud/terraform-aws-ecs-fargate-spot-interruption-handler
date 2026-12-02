# terraform-aws-ecs-fargate-spot-interruption-handler

Terraform module that keeps Amazon ECS services on Fargate Spot available during Spot interruptions.

Fargate Spot takes a task back with a two-minute notice. ECS then takes the task out of its load balancer target groups within seconds, and its replacement only starts serving about a minute later. A service with a single task, or one whose tasks are all reclaimed together, answers with `503` in between. A retried Spot task can be reclaimed again soon after.

The module deploys a small Lambda function and three EventBridge rules for one ECS service:

- **Fallback.** On a Spot interruption the service is switched to a fallback capacity provider strategy (regular Fargate by default) with a forced deployment, so its replacement does not run on Spot.
- **No Spot capacity.** When ECS reports that it cannot place a task of the service on Fargate Spot (`SERVICE_TASK_PLACEMENT_FAILURE`), the service is switched to the fallback strategy too, for example after a revert or for a scale-out.
- **Revert.** `fallback_duration_minutes` after the latest interruption or placement failure, the service is switched back to Fargate Spot. The handler sets a one-time schedule on the module's revert rule for this, and disables the rule after the revert. There is no recurring schedule.
- **Keep serving.** The interrupted task is registered again in the service's target groups after ECS drains it, so it keeps serving while its replacement starts.
- **Stop delay (optional).** When the application container keeps serving for a while after its stop signal and declares this with a Docker label, the handler keeps the old target registered until a replacement is healthy. This is what closes the remaining gap, and it depends on the application container, not on the module.

![High-level architecture: Fargate Spot tasks send events to EventBridge, which invokes the Lambda handler. The handler switches the ECS service strategy, registers and deregisters targets, notifies through SNS and sets the one-time revert rule.](docs/architecture.svg)

The diagram source is [docs/architecture.drawio](docs/architecture.drawio).

See [how it works](docs/how-it-works.md) for the sequence of an interruption.

## Usage

```hcl
module "spot_interruption_handler" {
  source  = "partly-cloud/ecs-fargate-spot-interruption-handler/aws"
  version = "~> 0.1"

  cluster_arn  = aws_ecs_cluster.main.arn
  service_name = aws_ecs_service.web.name

  sns_topic_arn = aws_sns_topic.alerts.arn # optional
}
```

The service itself needs:

- A **capacity provider strategy** with `FARGATE_SPOT` and `FARGATE` (not a launch type), equal to the module's `normal_capacity_provider_strategy`.
- For the load balancer steps, **IP target groups** in the service's `load_balancer` blocks. The handler reads them from the service.
- **`lifecycle { ignore_changes = [capacity_provider_strategy] }`** on the `aws_ecs_service`. The handler changes the strategy outside Terraform. Without this, an apply during a fallback switches the service back to Fargate Spot at an arbitrary moment.
- Ideally `deployment_minimum_healthy_percent = 100` and `deployment_maximum_percent = 200`, so the revert starts each Spot task before it stops the regular one.

### Stop delay

Without a stop delay the old task stops serving when ECS stops it, about 20 to 35 seconds after the notice. Its replacement typically registers about a minute after the notice, so a single-task service still has a gap of some 30 seconds. To minimize the gap, the application container must be able to delay its stop:

1. **The container keeps serving after its stop signal** for a number of seconds, then shuts down. This is up to the application and is outside the module: a server's own drain or shutdown-delay setting, or a wrapper in the entrypoint. [examples/delay-stop](examples/delay-stop) shows a small wrapper script for a server that stops at once.
2. **The container definition declares the same number of seconds** in a Docker label, and `stopTimeout` allows for it:

```hcl
container_definitions = jsonencode([{
  name        = "app"
  image       = "example/app:1.4.0" # keeps serving 60 s after its stop signal
  stopTimeout = 120
  dockerLabels = {
    (module.spot_interruption_handler.stop_delay_label) = "60"
  }
  # ...
}])
```

The handler reads the label from the interrupted task's own task definition revision and holds the old target until another target is healthy, at most the declared delay minus `hold_margin_seconds`.

The label must match what the image does. The handler cannot check it: with the label set and an image that stops at once, the handler keeps a target registered whose container no longer answers, and the load balancer returns `502` for up to the declared delay. Change the label and the image together, also when rolling back to an older image.

Fargate Spot ends the task 120 seconds after the notice, whatever the `stopTimeout`. The container must have exited by then: ECS stops the task some 20 to 35 seconds after the notice, so the delay plus the server's graceful shutdown should stay below about 80 seconds. 60 seconds leaves some margin.

### Notifications

With `sns_topic_arn` set, the handler publishes one message when it switches to the fallback strategy, one when it switches back to Spot, and one when it cannot schedule or carry out a revert, because the service then stays on the fallback strategy. A topic encrypted with a customer managed KMS key also needs `kms:GenerateDataKey` and `kms:Decrypt` for the Lambda role (output `lambda_role_arn`).

## Examples

- [minimal](examples/minimal): fallback and revert for an existing service.
- [complete](examples/complete): a service behind a load balancer with the stop delay and notifications.
- [delay-stop](examples/delay-stop): a wrapper script that delays a container's stop, as an example of the container side.

## Inputs

| Name | Description | Type | Default |
| ---- | ----------- | ---- | ------- |
| `name` | Name of the Lambda function, its IAM role and log group, and prefix of the EventBridge rules. Set it when the default is longer than 54 characters (service names over 28 characters) | `string` | `"<service_name>-spot-interruption-handler"` |
| `cluster_arn` | ARN of the ECS cluster | `string` | required |
| `service_name` | Name of the ECS service | `string` | required |
| `normal_capacity_provider_strategy` | Strategy the service normally runs with, restored by the revert | `list(object({ capacity_provider = string, weight = number, base = optional(number, 0) }))` | `FARGATE_SPOT` weight 100 base 1, `FARGATE` weight 0 |
| `fallback_capacity_provider_strategy` | Strategy after a Spot interruption | same as above | `FARGATE` weight 100 base 1, `FARGATE_SPOT` weight 0 |
| `fallback_duration_minutes` | Minutes on the fallback strategy after the latest interruption or placement failure, before the revert | `number` | `60` |
| `sns_topic_arn` | SNS topic for notifications | `string` | `null` |
| `reregister_old_target` | Keep the interrupted task in the service's target groups while it serves | `bool` | `true` |
| `target_group_arns` | Scopes the IAM permissions to register and deregister targets. Empty allows all target groups in the account and region | `list(string)` | `[]` |
| `stop_delay_label` | Docker label that declares a container's stop delay | `string` | `"spot-interruption-handler.stop-delay-seconds"` |
| `hold_margin_seconds` | The old target is deregistered this long before the declared stop delay ends | `number` | `8` |
| `lambda_timeout` | Lambda timeout in seconds. Keep it above the stop delay | `number` | `90` |
| `log_retention_in_days` | Retention of the Lambda log group | `number` | `30` |
| `log_kms_key_id` | KMS key ARN for the log group | `string` | `null` |
| `role_permissions_boundary` | Permissions boundary for the Lambda role | `string` | `null` |
| `tags` | Tags for all resources | `map(string)` | `{}` |

## Outputs

| Name | Description |
| ---- | ----------- |
| `lambda_function_arn` | ARN of the Lambda function |
| `lambda_function_name` | Name of the Lambda function |
| `lambda_role_arn` | ARN of the Lambda role |
| `lambda_role_name` | Name of the Lambda role |
| `log_group_name` | Name of the Lambda log group |
| `event_rule_arns` | ARNs of the `task_stop`, `placement` and `revert` rules |
| `stop_delay_label` | The Docker label to declare a stop delay |

## Limitations

- One service per module instance. Use the module once per service.
- Fargate only. The capacity providers must be `FARGATE` and `FARGATE_SPOT`. EC2 Spot instances and EC2 capacity providers are not handled.
- Only target groups of the service's `load_balancer` blocks are handled. Classic Load Balancers are not.
- Nothing checks a revert after the fact. If Fargate Spot has no capacity, only the placement failure event (best effort, delivered by EventBridge) switches the service back to the fallback strategy. If that event is missed, a deployment can stay in progress on the old tasks, and the module does not notice. Enable the ECS deployment circuit breaker on the service to catch this.
- The fallback lasts `fallback_duration_minutes` after the latest interruption or placement failure. It does not grow with repeated interruptions.
- The revert rule is an EventBridge scheduled rule, which AWS calls a legacy feature in favour of EventBridge Scheduler. Scheduler would need `iam:PassRole` for a scheduler role, which the module avoids.
- The handler cannot verify that an image really delays its stop (see [Stop delay](#stop-delay)).

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests
python3 scripts/build-handler-zip.py   # after every change to src/index.py, commit dist/handler.zip with it
```

The Lambda package `dist/handler.zip` is committed, so the module works when a saved plan is applied in another job. CI rebuilds it and fails when it does not match `src/index.py`.

## License

[MIT](LICENSE)
