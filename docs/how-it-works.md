# How it works

## The events of an interruption

ECS sends four `ECS Task State Change` events for an interrupted Fargate Spot task, all with `desiredStatus` `STOPPED` and stop code `SpotInterruption`:

| `lastStatus` | Meaning | What the handler does |
| ------------ | ------- | --------------------- |
| `DEACTIVATING` | The Spot notice. Its `updatedAt` is the task's `stoppingAt`. No earlier event exists | Switches to the fallback strategy, notifies, then registers the old target again once ECS has drained it |
| `STOPPING` | ECS stops the containers: they get the image's stop signal | Without a stop delay: deregisters the old target at once. With a stop delay: keeps it registered until another target is healthy |
| `DEPROVISIONING` | The containers have exited | Deregisters the old target if it is still registered (safety net), only while the task's network interface is still attached |
| `STOPPED` | The task is gone | Nothing |

The first event already carries the stop code. The handler ignores stops of other services and every stop that is not a Spot interruption.

## Example timeline

How an interruption of a single-task service behind a load balancer may look with a stop delay of 60 seconds. The times are typical values and vary between interruptions. "+" is the time after the notice.

| Time | What happens |
| ---- | ------------ |
| +0 s | Spot notice: `DEACTIVATING` |
| +0.5 s | The handler switches the service to the fallback strategy. ECS starts a new deployment |
| +5 to 15 s | ECS deregisters the old task from the target group. The target group is empty |
| about 1 to 2 s later | The handler registers the old task again. It is `healthy` a few seconds later and serves again |
| about 10 s after ECS's deregistration | ECS creates the replacement task on regular Fargate |
| +20 to 35 s | `STOPPING`. The container receives its stop signal and keeps serving for its stop delay. The handler holds the old target |
| about +60 s | The replacement is registered and becomes `healthy`. The handler deregisters the old target. The load balancer sends all new requests to the replacement |
| +80 to 95 s | The stop delay ends and the server shuts down gracefully |
| below +120 s | The containers have exited. Fargate Spot takes the capacity back at +120 s |
| +`fallback_duration_minutes` | The revert switches the service back to Fargate Spot with a rolling deployment. The new Spot task is registered before the regular one stops |

The only moment without a registered target is the short window between ECS's deregistration and the handler's registration.

### Without a stop delay

The handler deregisters the old target at `STOPPING`, because the server stops accepting connections right after its stop signal. The target group is then empty from `STOPPING` until the replacement is registered, roughly from +25 s to +60 s.

Registering the old target again also makes ECS stop the task sooner than without it, so `STOPPING` comes earlier. The stop delay compensates for that.

### Without the load balancer steps

With `reregister_old_target = false` or a service without target groups, the old target leaves the target group when ECS drains it, within seconds of the notice. The service has no target until the replacement is registered, roughly a minute.

## Strategy cycle

1. **Interruption.** The fallback strategy is set with a forced deployment, unless it is already set. Only the event that changes the strategy notifies, so one interruption sends one message.
2. **Revert scheduled.** The handler sets the module's revert rule to a one-time cron `fallback_duration_minutes` from now (UTC, rounded up to the minute) and enables it. Every Spot notice sets a new time, so the fallback lasts `fallback_duration_minutes` after the latest interruption. The later events of an interruption keep the time and only schedule a revert when none is scheduled.
3. **Revert.** At that time the rule invokes the handler, which sets the normal strategy with a forced deployment and disables the rule. With `deployment_minimum_healthy_percent = 100` the regular Fargate tasks keep serving until the Spot tasks are healthy. When the switch fails, the handler schedules another revert and notifies.
4. **No Spot capacity.** ECS sends `SERVICE_TASK_PLACEMENT_FAILURE` for the service with the `FARGATE_SPOT` capacity provider when it cannot place a task on Fargate Spot ([service action events](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs_service_events.html)). On the normal strategy the handler sets the fallback strategy and schedules a revert, as in steps 1 and 2. This covers a revert that cannot start its Spot tasks and a scale-out that does not get Spot capacity.
5. **Repeated interruptions** after a revert are handled the same way, from step 1.

The revert rule is created disabled, with the placeholder schedule `cron(0 0 1 1 ? 2199)`. Terraform ignores changes to its schedule and state, so an apply does not undo what the handler set. If scheduling the revert fails, the service stays on the fallback strategy until the next interruption or placement failure, and the handler sends a message.

## Terraform and the handler

The handler changes the service's capacity provider strategy outside Terraform. Add `capacity_provider_strategy` to the service's `ignore_changes`, otherwise an apply during a fallback sets the normal strategy again and starts a deployment at that moment.

## Log lines

The Lambda log group has one line per decision, for example:

- `Spot interruption of <task ARN> (lastStatus=DEACTIVATING)`
- `Switching to fallback strategy: [...]` or `Strategy already set to fallback. No change needed.`
- `Registered the interrupted task <ip>:<port> again in <target group> (state before: draining), ...`
- `Stop delay of <task definition>: 60s`
- `Another target is healthy in <target group> after <n>s of at most <m>s`, followed by `Deregistered the interrupted task <ip> from <target group> (state before: healthy)`
- `Releasing the interrupted task <ip> without a healthy replacement in [...]: hold time over`: the replacement was not healthy before the hold had to end. Requests may fail until it is healthy. Whether the load balancer routes to a replacement that is still `initial` is not documented.
- `ECS did not deregister <ip> within 20s ...`: ECS kept the old target registered, nothing was registered again.
- `Revert to the normal strategy scheduled: cron(...) (UTC)`: the time of the revert.
- `Fargate Spot placement failure of <service> (reason RESOURCE:FARGATE)`: ECS could not place a task on Fargate Spot.
- `ERROR: Scheduling the revert failed: ...` or `ERROR: Switching to the normal strategy failed: ...`: see the message the handler sent.

## Checking an interruption

- Count the load balancer's own errors, `HTTPCode_ELB_503_Count` (no registered target) and `HTTPCode_ELB_502_Count` (a registered target that does not answer), per minute around the notice.
- Compare the container's log with the handler's log: the forwarded stop signal must come after the handler deregistered the old target.
- Check that the target group lists only running tasks afterwards. Remove a leftover IP with `aws elbv2 deregister-targets`.
