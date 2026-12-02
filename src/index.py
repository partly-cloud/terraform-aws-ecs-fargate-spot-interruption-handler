"""Fargate Spot interruption handler for one Amazon ECS service.

Invoked by three EventBridge rules:

* ECS Task State Change events of the service's tasks with desiredStatus STOPPED. A Spot interruption
  switches the service to the fallback capacity provider strategy (regular Fargate) and, when the service is
  behind a load balancer, keeps the interrupted task serving until a replacement is healthy.
* ECS Service Action events SERVICE_TASK_PLACEMENT_FAILURE of the service on FARGATE_SPOT: Fargate Spot has no
  capacity, so the service is switched to the fallback strategy as well.
* {"action": "revert"} from the revert rule: switch back to the normal strategy (Fargate Spot). The rule is a
  one-time schedule that the handler sets each time it falls back, FALLBACK_DURATION_MINUTES later, and
  disables after the revert. Terraform owns the rule and ignores its schedule and state.

Every load balancer step is best effort: a failure is logged and never blocks the strategy switch.
"""
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import boto3

ecs = boto3.client('ecs')
sns = boto3.client('sns')
elbv2 = boto3.client('elbv2')
events = boto3.client('events')

CLUSTER = os.environ['CLUSTER_ARN']
SERVICE = os.environ['SERVICE_NAME']
NORMAL = json.loads(os.environ['NORMAL_STRATEGY'])
FALLBACK = json.loads(os.environ['FALLBACK_STRATEGY'])
CLUSTER_NAME = CLUSTER.split('/')[-1]
# How long the service stays on the fallback strategy after the last Spot interruption or placement failure
FALLBACK_DURATION_MINUTES = int(os.environ.get('FALLBACK_DURATION_MINUTES', '60'))
# EventBridge rule (default event bus) that invokes the handler with {"action": "revert"}
REVERT_RULE_NAME = os.environ['REVERT_RULE_NAME']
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
# Service action event when ECS cannot place a task, for Fargate Spot with the reason RESOURCE:FARGATE
PLACEMENT_FAILURE = 'SERVICE_TASK_PLACEMENT_FAILURE'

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


def notify(subject, message):
    """Publish to the SNS topic when one is configured. Failures are logged only."""
    if not SNS_TOPIC_ARN:
        return
    try:
        sns.publish(TopicArn=SNS_TOPIC_ARN, Subject=subject[:100], Message=message)
    except Exception as error:
        print(f"SNS publish failed: {error}")


# ---------------------------------------------------------------------------------------------------------
# Revert schedule
# ---------------------------------------------------------------------------------------------------------

def utcnow():
    return datetime.now(timezone.utc)


def revert_cron(now):
    """One-time EventBridge cron expression FALLBACK_DURATION_MINUTES after now, rounded up to a whole minute (UTC)."""
    at = now + timedelta(minutes=FALLBACK_DURATION_MINUTES)
    if at.second or at.microsecond:
        at = at.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return f"cron({at.minute} {at.hour} {at.day} {at.month} ? {at.year})"


def schedule_revert(restart):
    """Enable the revert rule with a one-time schedule FALLBACK_DURATION_MINUTES from now.

    restart=True sets a new time even when a revert is already scheduled, so the fallback lasts
    FALLBACK_DURATION_MINUTES after the latest interruption. restart=False only schedules a revert when none is
    scheduled, which repairs a schedule that an earlier event failed to set. Returns the expression that was
    set, or None.

    PutRule replaces the whole rule, so the description and event bus are read first and written back unchanged.
    Without a revert the service stays on the fallback strategy, so a failure is reported.
    """
    try:
        rule = events.describe_rule(Name=REVERT_RULE_NAME)
        if not restart and rule.get('State') == 'ENABLED':
            return None
        expression = revert_cron(utcnow())
        arguments = {'Name': REVERT_RULE_NAME, 'ScheduleExpression': expression, 'State': 'ENABLED'}
        for key in ('Description', 'EventBusName'):
            if rule.get(key):
                arguments[key] = rule[key]
        events.put_rule(**arguments)
        print(f"Revert to the normal strategy scheduled: {expression} (UTC)")
        return expression
    except Exception as error:
        print(f"ERROR: Scheduling the revert failed: {error}")
        if restart:
            notify(
                f"{SERVICE}: Spot revert not scheduled",
                f"The handler could not schedule the revert of {SERVICE} to the normal (Fargate Spot) capacity "
                f"provider strategy: {error}. The service stays on the fallback strategy until the next Spot "
                f"interruption or placement failure schedules a revert, or until the strategy is changed by hand.")
        return None


def cron_time(expression):
    """The UTC time of a one-time expression like cron(35 12 30 11 ? 2026), or None for anything else."""
    match = re.fullmatch(r'cron\((\d+) (\d+) (\d+) (\d+) \? (\d+)\)', expression or '')
    if not match:
        return None
    minute, hour, day, month, year = map(int, match.groups())
    try:
        return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
    except ValueError:
        return None


def disable_revert():
    """Disable the revert rule after the revert. Its one-time schedule would not fire again anyway.

    A newer schedule may have replaced the one that fired, so the rule is left alone unless its time has passed.
    shortcut: describe and disable are two calls, so a reschedule in between can still be disabled. The window is
    milliseconds, and the placement failure rule schedules again.
    """
    try:
        at = cron_time(events.describe_rule(Name=REVERT_RULE_NAME).get('ScheduleExpression'))
        if at is None or at > utcnow():
            return
        events.disable_rule(Name=REVERT_RULE_NAME)
    except Exception as error:
        print(f"Disabling the revert rule failed: {error}")


def revert_time(expression):
    return f"at the time of {expression} (UTC)" if expression else "when a revert is scheduled"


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
    switched = result['action'] == 'switched_to_fallback'
    # Every Spot notice (DEACTIVATING) restarts the fallback period. The later events of the same interruption only
    # schedule a revert when none is scheduled.
    expression = schedule_revert(restart=switched or status == 'DEACTIVATING')
    # One interruption produces several stop events. Only the one that switches the strategy notifies.
    if switched:
        notify(
            f"{SERVICE}: Fargate Spot interruption",
            f"Fargate Spot interrupted task {task_arn} of {SERVICE}. The service was switched to the fallback "
            f"capacity provider strategy, and switches back to Fargate Spot {revert_time(expression)}.")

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


def is_spot_placement_failure(event):
    """True for a placement failure of this service on the FARGATE_SPOT capacity provider."""
    detail = event.get('detail', {})
    return (detail.get('eventName') == PLACEMENT_FAILURE
            and any(arn.endswith(f':service/{CLUSTER_NAME}/{SERVICE}') for arn in event.get('resources', []))
            and any(arn.endswith('/FARGATE_SPOT') for arn in detail.get('capacityProviderArns', [])))


def handle_placement_failure(event):
    if not is_spot_placement_failure(event):
        print(f"Service action event is not a Fargate Spot placement failure of {SERVICE}. Ignoring.")
        return {'action': 'ignored'}
    reason = event.get('detail', {}).get('reason')
    print(f"Fargate Spot placement failure of {SERVICE} (reason {reason})")
    service = get_service()
    strategy = service.get('capacityProviderStrategy', [])
    if strategies_match(strategy, NORMAL):
        result = apply_strategy(FALLBACK, 'fallback', service)
        expression = schedule_revert(restart=True)
        notify(
            f"{SERVICE}: No Fargate Spot capacity",
            f"ECS could not place a task of {SERVICE} on Fargate Spot (reason {reason}). The service was switched "
            f"to the fallback capacity provider strategy, and switches back to Fargate Spot {revert_time(expression)}.")
        return result
    if strategies_match(strategy, FALLBACK):
        # A fallback strategy that still uses Fargate Spot: Spot is still short, so the fallback lasts longer
        schedule_revert(restart=True)
        return {'action': 'no_change', 'strategy': 'fallback'}
    print("The service uses neither the normal nor the fallback strategy. Ignoring.")
    return {'action': 'ignored'}


def handle_revert():
    try:
        service = get_service()
        if strategies_match(service.get('capacityProviderStrategy', []), NORMAL):
            disable_revert()
            return {'action': 'no_change', 'strategy': 'normal'}
        result = apply_strategy(NORMAL, 'normal', service)
    except Exception as error:
        # Retry after another fallback period, instead of staying on the fallback strategy
        print(f"ERROR: Switching to the normal strategy failed: {error}")
        expression = schedule_revert(restart=True)
        notify(
            f"{SERVICE}: Spot revert failed",
            f"The handler could not switch {SERVICE} back to the normal (Fargate Spot) capacity provider "
            f"strategy: {error}. It tries again {revert_time(expression)}.")
        return {'action': 'revert_failed'}
    disable_revert()
    notify(
        f"{SERVICE}: Reverting to Fargate Spot",
        f"{SERVICE} was switched back from the fallback to the normal (Fargate Spot) capacity provider strategy, and "
        f"a new deployment replaces its tasks. If Fargate Spot has no capacity, ECS reports a placement failure and "
        f"the handler switches back to the fallback strategy.")
    return result


def handler(event, context):
    if event.get('detail-type') == 'ECS Task State Change':
        return handle_task_stop(event.get('detail', {}), context)
    if event.get('detail-type') == 'ECS Service Action':
        return handle_placement_failure(event)
    if event.get('action') == 'revert':
        return handle_revert()
    print(f"Unknown event: {json.dumps(event, default=str)}")
    return {'action': 'no_op'}
