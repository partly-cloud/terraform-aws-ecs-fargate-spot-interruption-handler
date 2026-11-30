"""Fargate Spot interruption handler for one Amazon ECS service.

Invoked by three EventBridge rules:

* ECS Task State Change events of the service's tasks with desiredStatus STOPPED. A Spot interruption
  switches the service to the fallback capacity provider strategy (regular Fargate) and, when the service is
  behind a load balancer, keeps the interrupted task serving until a replacement is healthy.
* {"action": "revert"} on a fixed schedule: switch back to the normal strategy (Fargate Spot).
* {"action": "verify"} on a short schedule: roll a stuck deployment under the normal strategy back to the
  fallback strategy, for example when Fargate Spot has no capacity.

Every load balancer step is best effort: a failure is logged and never blocks the strategy switch.
"""
import json
import os
import time
from datetime import datetime, timezone

import boto3

ecs = boto3.client('ecs')
sns = boto3.client('sns')
elbv2 = boto3.client('elbv2')

CLUSTER = os.environ['CLUSTER_ARN']
SERVICE = os.environ['SERVICE_NAME']
NORMAL = json.loads(os.environ['NORMAL_STRATEGY'])
FALLBACK = json.loads(os.environ['FALLBACK_STRATEGY'])
REVERT_INTERVAL_MINUTES = int(os.environ.get('REVERT_INTERVAL_MINUTES', '60'))
# Minimum age of an unfinished deployment under the normal strategy before it is rolled back
STUCK_DEPLOYMENT_MINUTES = int(os.environ.get('STUCK_DEPLOYMENT_MINUTES', '10'))
SNS_TOPIC_ARN = os.environ.get('SNS_TOPIC_ARN', '')

# Keep the interrupted task in the service's target groups while it still serves. ECS deregisters an
# interrupted task within seconds of the Spot notice, long before the task stops and before its replacement
# is registered. The handler registers the task's IP again once ECS has drained it.
REREGISTER_OLD_TARGET = os.environ.get('REREGISTER_OLD_TARGET', 'true').lower() == 'true'
# Stop delay contract: a container declares with this Docker label how many seconds it keeps serving after
# its stop signal. The handler then keeps the old target registered after the STOPPING event until another
# target is healthy, at most the declared delay minus HOLD_MARGIN_SECONDS. The label is read from the
# interrupted task's own task definition revision. The handler cannot check that the container really
# delays its stop, so the label must match what the image does.
STOP_DELAY_LABEL = os.environ.get('STOP_DELAY_LABEL', 'spot-interruption-handler.stop-delay-seconds')
# Time the server needs after the forwarded stop signal to finish its requests and close its listener
HOLD_MARGIN_SECONDS = int(os.environ.get('HOLD_MARGIN_SECONDS', '8'))

# How long to wait for ECS to deregister the old target before giving up on re-registering it
REREGISTER_WAIT_SECONDS = 20
# Interval of the target health polls
POLL_SECONDS = 1
# Time kept free at the end of the Lambda timeout, so a slow call cannot cause a timeout and a retry
TIMEOUT_MARGIN_MS = 4000

# The only stop code treated as a Spot interruption, as documented by AWS for Fargate Spot
SPOT_STOP_CODE = 'SpotInterruption'

# Task definition ARN -> declared stop delay. A task definition revision never changes, and the value is read
# at the first event of an interruption, so the STOPPING event finds it without an API call.
_STOP_DELAY_CACHE = {}


# ---------------------------------------------------------------------------------------------------------
# Capacity provider strategy
# ---------------------------------------------------------------------------------------------------------

def get_service():
    """The ECS service description."""
    return ecs.describe_services(cluster=CLUSTER, services=[SERVICE])['services'][0]


def strategies_match(current, target):
    """True when two capacity provider strategies are equal, ignoring order and missing zero values."""
    def normalize(strategy):
        return sorted(
            ({'capacityProvider': s['capacityProvider'], 'weight': s.get('weight', 0), 'base': s.get('base', 0)}
             for s in strategy),
            key=lambda s: s['capacityProvider'])
    return normalize(current) == normalize(target)


def apply_strategy(target, label, service):
    """Set a capacity provider strategy with a forced new deployment, unless it is already set."""
    if strategies_match(service.get('capacityProviderStrategy', []), target):
        print(f"Strategy already set to {label}. No change needed.")
        return {'action': 'no_change', 'strategy': label}
    print(f"Switching to {label} strategy: {json.dumps(target)}")
    ecs.update_service(cluster=CLUSTER, service=SERVICE, capacityProviderStrategy=target, forceNewDeployment=True)
    return {'action': f'switched_to_{label}'}


def deployment_is_stuck(service):
    """True when the PRIMARY deployment is IN_PROGRESS or FAILED and at least STUCK_DEPLOYMENT_MINUTES old."""
    primary = next((d for d in service.get('deployments', []) if d.get('status') == 'PRIMARY'), None)
    if primary is None or primary.get('rolloutState') not in ('IN_PROGRESS', 'FAILED'):
        return False
    age_minutes = (datetime.now(timezone.utc) - primary['createdAt']).total_seconds() / 60
    return age_minutes >= STUCK_DEPLOYMENT_MINUTES


def notify(subject, message):
    """Publish to the SNS topic when one is configured. Failures are logged only."""
    if not SNS_TOPIC_ARN:
        return
    try:
        sns.publish(TopicArn=SNS_TOPIC_ARN, Subject=subject[:100], Message=message)
    except Exception as error:
        print(f"SNS publish failed: {error}")


def rollback_if_stuck(service):
    """Switch back to the fallback strategy when the deployment under the normal strategy is stuck."""
    if not deployment_is_stuck(service):
        return None
    print(f"Deployment under the normal strategy has not completed after {STUCK_DEPLOYMENT_MINUTES} minutes. "
          f"Switching back to fallback.")
    result = apply_strategy(FALLBACK, 'fallback', service)
    notify(
        f"{SERVICE}: Spot revert rolled back",
        f"A deployment of {SERVICE} under the normal (Fargate Spot) strategy had not completed after at least "
        f"{STUCK_DEPLOYMENT_MINUTES} minutes, so the service was switched back to the fallback strategy. The "
        f"handler does not determine the cause; check the ECS service events. The next scheduled revert run "
        f"tries again.")
    return result


# ---------------------------------------------------------------------------------------------------------
# Task stop events
# ---------------------------------------------------------------------------------------------------------

def is_service_task(detail):
    """True when the task belongs to this service (task group service:<name>)."""
    return detail.get('group') == f'service:{SERVICE}'


def is_spot_interruption(detail):
    """True when the stop code is SpotInterruption, on the event or, when the event lacks it, in the ECS API."""
    if detail.get('stopCode') == SPOT_STOP_CODE:
        return True
    task_arn = detail.get('taskArn')
    if not task_arn:
        return False
    try:
        tasks = ecs.describe_tasks(cluster=CLUSTER, tasks=[task_arn]).get('tasks', [])
    except Exception as error:
        print(f"describe_tasks failed for {task_arn}: {error}")
        return False
    return bool(tasks) and tasks[0].get('stopCode') == SPOT_STOP_CODE


def task_ip(detail):
    """Private IPv4 address of the task from the event's ENI attachment, or None."""
    for attachment in detail.get('attachments', []):
        for item in attachment.get('details', []):
            if item.get('name') == 'privateIPv4Address':
                return item.get('value')
    return None


def eni_attached(detail):
    """True while the event shows the task's ENI as ATTACHED, so its IP cannot belong to another task yet."""
    return any(a.get('type') == 'eni' and a.get('status') == 'ATTACHED' for a in detail.get('attachments', []))


def container_stop_delay(task_definition_arn):
    """Seconds the task's containers declare they keep serving after the stop signal (STOP_DELAY_LABEL).

    The largest declared value over the containers, 0 when no container declares a valid whole number or the
    task definition cannot be read.
    """
    if not task_definition_arn:
        return 0
    if task_definition_arn in _STOP_DELAY_CACHE:
        return _STOP_DELAY_CACHE[task_definition_arn]
    try:
        definition = ecs.describe_task_definition(taskDefinition=task_definition_arn)['taskDefinition']
    except Exception as error:
        print(f"Stop delay could not be read for {task_definition_arn}: {error}")
        return 0
    delay = 0
    for container in definition.get('containerDefinitions', []):
        value = (container.get('dockerLabels') or {}).get(STOP_DELAY_LABEL)
        if value is None:
            continue
        if not str(value).strip().isdigit():
            print(f"Ignoring label {STOP_DELAY_LABEL}={value!r} on container {container.get('name')}: "
                  f"not a whole number")
            continue
        delay = max(delay, int(value))
    _STOP_DELAY_CACHE[task_definition_arn] = delay
    print(f"Stop delay of {task_definition_arn}: {delay}s")
    return delay


# ---------------------------------------------------------------------------------------------------------
# Load balancer targets
# ---------------------------------------------------------------------------------------------------------

def service_target_groups(service):
    """(target group ARN, container port) pairs of the service's load balancers."""
    return [(lb['targetGroupArn'], lb.get('containerPort'))
            for lb in service.get('loadBalancers', []) if lb.get('targetGroupArn')]


def target_states(target_group_arn):
    """{target id: (port, state)} of a target group."""
    descriptions = elbv2.describe_target_health(TargetGroupArn=target_group_arn).get('TargetHealthDescriptions', [])
    return {d.get('Target', {}).get('Id'): (d.get('Target', {}).get('Port'), d.get('TargetHealth', {}).get('State'))
            for d in descriptions}


def out_of_time(context):
    return context.get_remaining_time_in_millis() < TIMEOUT_MARGIN_MS


def reregister_old_target(target_groups, ip, context):
    """Register the interrupted task's IP again in each target group once ECS has drained it there.

    Registering before ECS deregisters would be undone by ECS, so the handler waits until the target is
    draining or no longer listed. Gives up after REREGISTER_WAIT_SECONDS.
    """
    pending = dict(target_groups)
    started = time.monotonic()
    try:
        while pending and not out_of_time(context):
            for target_group_arn, container_port in list(pending.items()):
                port, state = target_states(target_group_arn).get(ip, (container_port, None))
                if state in (None, 'draining'):
                    elbv2.register_targets(TargetGroupArn=target_group_arn,
                                           Targets=[{'Id': ip, 'Port': port or container_port}])
                    print(f"Registered the interrupted task {ip}:{port or container_port} again in "
                          f"{target_group_arn} (state before: {state}), {time.monotonic() - started:.1f}s "
                          f"after the start of the wait")
                    del pending[target_group_arn]
            if not pending:
                return
            if time.monotonic() - started > REREGISTER_WAIT_SECONDS:
                print(f"ECS did not deregister {ip} within {REREGISTER_WAIT_SECONDS}s in {sorted(pending)}. "
                      f"Not registering it again there.")
                return
            time.sleep(POLL_SECONDS)
    except Exception as error:
        print(f"Registering the interrupted task again failed: {error}")


def release_old_target(target_group_arn, container_port, ip):
    """Deregister the interrupted task's IP from a target group. A target that is gone or draining is left alone."""
    try:
        port, state = target_states(target_group_arn).get(ip, (None, None))
        if state in (None, 'draining'):
            return
        elbv2.deregister_targets(TargetGroupArn=target_group_arn, Targets=[{'Id': ip, 'Port': port or container_port}])
        print(f"Deregistered the interrupted task {ip} from {target_group_arn} (state before: {state})")
    except Exception as error:
        print(f"Deregistering the interrupted task from {target_group_arn} failed: {error}")


def hold_then_release_old_target(target_groups, ip, hold_seconds, context):
    """Keep the old target registered until another target is healthy, then deregister it, per target group.

    At the latest after hold_seconds or when the Lambda is nearly out of time, so the target is always
    deregistered before the container stops serving.
    """
    pending = dict(target_groups)
    started = time.monotonic()
    reason = 'hold time over'
    try:
        while pending:
            for target_group_arn, container_port in list(pending.items()):
                states = target_states(target_group_arn)
                if any(state == 'healthy' for target, (_, state) in states.items() if target != ip):
                    print(f"Another target is healthy in {target_group_arn} after "
                          f"{time.monotonic() - started:.1f}s of at most {hold_seconds}s")
                    release_old_target(target_group_arn, container_port, ip)
                    del pending[target_group_arn]
            if not pending:
                return
            if time.monotonic() - started >= hold_seconds:
                break
            if out_of_time(context):
                reason = 'out of Lambda time'
                break
            time.sleep(POLL_SECONDS)
    except Exception as error:
        reason = f"error: {error}"
    print(f"Releasing the interrupted task {ip} without a healthy replacement in {sorted(pending)}: {reason}")
    for target_group_arn, container_port in pending.items():
        release_old_target(target_group_arn, container_port, ip)


# ---------------------------------------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------------------------------------

def handle_task_stop(detail, context):
    if not is_service_task(detail):
        print(f"Task {detail.get('taskArn')} is not part of {SERVICE} (group {detail.get('group')}). Ignoring.")
        return {'action': 'ignored'}
    if not is_spot_interruption(detail):
        print(f"Task stop is not a Spot interruption (stopCode={detail.get('stopCode')}, "
              f"lastStatus={detail.get('lastStatus')}). Ignoring.")
        return {'action': 'ignored'}

    task_arn = detail.get('taskArn')
    status = detail.get('lastStatus')
    print(f"Spot interruption of {task_arn} (lastStatus={status})")
    service = get_service()

    ip = task_ip(detail) if REREGISTER_OLD_TARGET else None
    target_groups = service_target_groups(service) if ip else []

    # Without a stop delay the container stops accepting connections right after STOPPING, so the old target
    # is deregistered before anything else. With a delay it is held until a replacement is healthy (below).
    hold_seconds = 0
    if target_groups and status == 'STOPPING':
        hold_seconds = container_stop_delay(detail.get('taskDefinitionArn')) - HOLD_MARGIN_SECONDS
        if hold_seconds <= 0:
            for target_group_arn, container_port in target_groups:
                release_old_target(target_group_arn, container_port, ip)

    result = apply_strategy(FALLBACK, 'fallback', service)
    # One interruption produces several stop events. Only the one that switches the strategy notifies.
    if result['action'] == 'switched_to_fallback':
        notify(
            f"{SERVICE}: Fargate Spot interruption",
            f"Fargate Spot interrupted task {task_arn} of {SERVICE}. The service was switched to the fallback "
            f"capacity provider strategy. The next scheduled revert run (every {REVERT_INTERVAL_MINUTES} "
            f"minutes) switches it back to Fargate Spot.")

    # Last, because these wait
    if target_groups and status == 'DEACTIVATING':
        container_stop_delay(detail.get('taskDefinitionArn'))  # cached for the STOPPING event
        reregister_old_target(target_groups, ip, context)
    elif target_groups and status == 'STOPPING' and hold_seconds > 0:
        hold_then_release_old_target(target_groups, ip, hold_seconds, context)
    elif target_groups and status == 'DEPROVISIONING' and eni_attached(detail):
        # Safety net in case the hold did not run to its end. The container has stopped by now.
        for target_group_arn, container_port in target_groups:
            release_old_target(target_group_arn, container_port, ip)
    return result


def handle_revert():
    service = get_service()
    if strategies_match(service.get('capacityProviderStrategy', []), NORMAL):
        return rollback_if_stuck(service) or {'action': 'no_change', 'strategy': 'normal'}
    result = apply_strategy(NORMAL, 'normal', service)
    if result['action'] == 'switched_to_normal':
        notify(
            f"{SERVICE}: Reverting to Fargate Spot",
            f"{SERVICE} was switched back from the fallback to the normal (Fargate Spot) capacity provider "
            f"strategy, and a new deployment replaces its tasks. If the deployment has not completed after "
            f"{STUCK_DEPLOYMENT_MINUTES} minutes, the handler switches back to the fallback strategy and sends "
            f"another message.")
    return result


def handle_verify():
    service = get_service()
    if strategies_match(service.get('capacityProviderStrategy', []), NORMAL):
        result = rollback_if_stuck(service)
        if result:
            return result
    return {'action': 'no_change', 'run': 'verify'}


def handler(event, context):
    if event.get('detail-type') == 'ECS Task State Change':
        return handle_task_stop(event.get('detail', {}), context)
    if event.get('action') == 'revert':
        return handle_revert()
    if event.get('action') == 'verify':
        return handle_verify()
    print(f"Unknown event: {json.dumps(event, default=str)}")
    return {'action': 'no_op'}
