"""Test fixtures: the handler with fake AWS clients and a fake clock.

boto3 is provided by the Lambda runtime and is not needed for the tests: every client is a mock.
"""
import importlib
import json
import os
import sys
import types
from datetime import datetime, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'src')))

CLUSTER_ARN = 'arn:aws:ecs:eu-west-1:123456789012:cluster/example'
SERVICE = 'web'
TASK_DEFINITION = 'arn:aws:ecs:eu-west-1:123456789012:task-definition/web:7'
TG_A = 'arn:aws:elasticloadbalancing:eu-west-1:123456789012:targetgroup/web-a/1111111111111111'
TG_B = 'arn:aws:elasticloadbalancing:eu-west-1:123456789012:targetgroup/web-b/2222222222222222'
OLD_IP = '10.0.1.10'
NEW_IP = '10.0.1.20'
OTHER_IP = '10.0.1.30'
LABEL = 'spot-interruption-handler.stop-delay-seconds'
REVERT_RULE = 'web-spot-interruption-handler-revert'
SERVICE_ARN = 'arn:aws:ecs:eu-west-1:123456789012:service/example/web'
SPOT_PROVIDER = 'arn:aws:ecs:eu-west-1:123456789012:capacity-provider/FARGATE_SPOT'
# The time the handler sees. 60 minutes later, rounded up to the minute, is 12:35 on 30 Nov 2026.
NOW = datetime(2026, 11, 30, 11, 34, 10, tzinfo=timezone.utc)
PLACEHOLDER = 'cron(0 0 1 1 ? 2199)'

NORMAL = [{'capacityProvider': 'FARGATE_SPOT', 'weight': 100, 'base': 1},
          {'capacityProvider': 'FARGATE', 'weight': 0, 'base': 0}]
FALLBACK = [{'capacityProvider': 'FARGATE', 'weight': 100, 'base': 1},
            {'capacityProvider': 'FARGATE_SPOT', 'weight': 0, 'base': 0}]


class Clock:
    """Replaces the time module of the handler: sleep advances the clock without waiting."""

    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


class Context:
    """Lambda context whose remaining time follows the fake clock."""

    def __init__(self, clock, timeout_seconds):
        self.clock = clock
        self.timeout_seconds = timeout_seconds

    def get_remaining_time_in_millis(self):
        return int((self.timeout_seconds - self.clock.now) * 1000)


class Harness:
    def __init__(self, index, clock, ecs, elbv2, sns, events, rule, timeout_seconds):
        self.index = index
        self.clock = clock
        self.ecs = ecs
        self.elbv2 = elbv2
        self.sns = sns
        self.events = events
        self.rule = rule  # the revert rule as the fake EventBridge sees it
        self.context = Context(clock, timeout_seconds)

    def subjects(self):
        return [c.kwargs['Subject'] for c in self.sns.publish.call_args_list]

    def run(self, event):
        return self.index.handler(event, self.context)

    def registered(self, target_group=None):
        return [c.kwargs for c in self.elbv2.register_targets.call_args_list
                if target_group is None or c.kwargs['TargetGroupArn'] == target_group]

    def deregistered(self, target_group=None):
        return [c.kwargs for c in self.elbv2.deregister_targets.call_args_list
                if target_group is None or c.kwargs['TargetGroupArn'] == target_group]


def task_event(status, *, group=f'service:{SERVICE}', stop_code='SpotInterruption', eni_status='ATTACHED',
               ip=OLD_IP, task_definition=TASK_DEFINITION):
    detail = {
        'clusterArn': CLUSTER_ARN, 'taskArn': f'{CLUSTER_ARN.replace(":cluster/", ":task/")}/0123abcd',
        'group': group, 'lastStatus': status, 'desiredStatus': 'STOPPED', 'taskDefinitionArn': task_definition,
        'attachments': [{'type': 'eni', 'status': eni_status,
                         'details': [{'name': 'privateIPv4Address', 'value': ip}]}],
    }
    if stop_code is not None:
        detail['stopCode'] = stop_code
    return {'source': 'aws.ecs', 'detail-type': 'ECS Task State Change', 'detail': detail}


def placement_failure_event(*, service_arn=SERVICE_ARN, providers=(SPOT_PROVIDER,),
                            event_name='SERVICE_TASK_PLACEMENT_FAILURE'):
    """As documented for a FARGATE_SPOT placement failure (Amazon ECS service action events)."""
    return {'source': 'aws.ecs', 'detail-type': 'ECS Service Action', 'resources': [service_arn],
            'detail': {'eventType': 'ERROR', 'eventName': event_name, 'clusterArn': CLUSTER_ARN,
                       'capacityProviderArns': list(providers), 'reason': 'RESOURCE:FARGATE'}}


@pytest.fixture
def make(monkeypatch):
    """Build a handler.

    targets: {target group ARN: [ {ip: state}, ... ]}, one entry per describe_target_health call of that target
             group, the last entry repeats. A target group listed here is attached to the service.
    """
    def build(*, targets=None, strategy=None, labels=None, env=None, timeout_seconds=90,
              describe_task_definition_error=None, describe_tasks_stop_code=None, rule_state='DISABLED',
              put_rule_error=None, update_service_error=None):
        targets = targets or {}
        values = {
            'CLUSTER_ARN': CLUSTER_ARN, 'SERVICE_NAME': SERVICE,
            'NORMAL_STRATEGY': json.dumps(NORMAL), 'FALLBACK_STRATEGY': json.dumps(FALLBACK),
            'FALLBACK_DURATION_MINUTES': '60', 'REVERT_RULE_NAME': REVERT_RULE,
            'SNS_TOPIC_ARN': 'arn:aws:sns:eu-west-1:123456789012:alerts',
            'REREGISTER_OLD_TARGET': 'true', 'STOP_DELAY_LABEL': LABEL, 'HOLD_MARGIN_SECONDS': '8',
        }
        values.update(env or {})
        for key, value in values.items():
            monkeypatch.setenv(key, value)

        service = {
            'serviceName': SERVICE,
            'capacityProviderStrategy': strategy if strategy is not None else NORMAL,
            'loadBalancers': [{'targetGroupArn': arn, 'containerName': 'app', 'containerPort': 8080}
                              for arn in targets],
        }
        ecs, elbv2, sns, events = mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock()
        ecs.describe_services.side_effect = lambda **_: {'services': [service]}

        def update_service(**kwargs):
            if update_service_error:
                raise update_service_error
            service['capacityProviderStrategy'] = kwargs['capacityProviderStrategy']
        ecs.update_service.side_effect = update_service
        ecs.describe_tasks.return_value = {'tasks': [{'stopCode': describe_tasks_stop_code}]
                                           if describe_tasks_stop_code else []}
        if describe_task_definition_error:
            ecs.describe_task_definition.side_effect = describe_task_definition_error
        else:
            ecs.describe_task_definition.return_value = {'taskDefinition': {'containerDefinitions': [
                {'name': 'app', **({'dockerLabels': labels} if labels is not None else {})}]}}

        calls = {arn: 0 for arn in targets}

        def describe_target_health(TargetGroupArn):
            sequence = targets[TargetGroupArn]
            state = sequence[min(calls[TargetGroupArn], len(sequence) - 1)]
            calls[TargetGroupArn] += 1
            return {'TargetHealthDescriptions': [
                {'Target': {'Id': ip, 'Port': 8080}, 'TargetHealth': {'State': s}} for ip, s in state.items()]}
        elbv2.describe_target_health.side_effect = describe_target_health

        # The revert rule as Terraform creates it. PutRule replaces it, as EventBridge does.
        rule = {'Name': REVERT_RULE, 'Description': 'Revert ECS service web', 'EventBusName': 'default',
                'ScheduleExpression': PLACEHOLDER, 'State': rule_state}
        events.describe_rule.side_effect = lambda Name: dict(rule)

        def put_rule(**kwargs):
            if put_rule_error:
                raise put_rule_error
            rule.clear()
            rule.update(kwargs)
        events.put_rule.side_effect = put_rule
        events.disable_rule.side_effect = lambda Name: rule.update(State='DISABLED')

        clients = {'ecs': ecs, 'elbv2': elbv2, 'sns': sns, 'events': events}
        monkeypatch.setitem(sys.modules, 'boto3', types.SimpleNamespace(client=lambda name, **_: clients[name]))
        sys.modules.pop('index', None)
        index = importlib.import_module('index')
        clock = Clock()
        index.time = clock
        index.utcnow = lambda: NOW
        return Harness(index, clock, ecs, elbv2, sns, events, rule, timeout_seconds)

    return build
