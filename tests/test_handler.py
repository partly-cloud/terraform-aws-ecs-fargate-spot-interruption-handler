import pytest

from datetime import datetime, timezone

from conftest import (FALLBACK, LABEL, NEW_IP, NORMAL, OLD_IP, OTHER_IP, PLACEHOLDER, REVERT_RULE,
                      TG_A, TG_B, placement_failure_event, task_event)

FIRED_AT = 'cron(30 11 30 11 ? 2026)'  # before NOW
REVERT_AT = 'cron(35 12 30 11 ? 2026)'  # NOW (11:34:10) + 60 minutes, rounded up to the minute


# ---------------------------------------------------------------------------------------------------------
# Which task stops count
# ---------------------------------------------------------------------------------------------------------

def test_ignores_tasks_of_other_services(make):
    h = make()
    assert h.run(task_event('DEACTIVATING', group='service:other')) == {'action': 'ignored'}
    h.ecs.update_service.assert_not_called()


def test_ignores_standalone_tasks(make):
    h = make()
    assert h.run(task_event('DEACTIVATING', group='family:web')) == {'action': 'ignored'}
    h.ecs.update_service.assert_not_called()


def test_ignores_stops_that_are_not_spot_interruptions(make):
    h = make(describe_tasks_stop_code='ServiceSchedulerInitiated')
    assert h.run(task_event('DEACTIVATING', stop_code='ServiceSchedulerInitiated')) == {'action': 'ignored'}
    h.ecs.update_service.assert_not_called()


def test_reads_the_stop_code_from_the_api_when_the_event_lacks_it(make):
    h = make(describe_tasks_stop_code='SpotInterruption')
    assert h.run(task_event('DEACTIVATING', stop_code=None)) == {'action': 'switched_to_fallback'}


# ---------------------------------------------------------------------------------------------------------
# Strategy switches and notifications
# ---------------------------------------------------------------------------------------------------------

def test_interruption_switches_to_fallback_and_notifies_once(make):
    h = make()
    assert h.run(task_event('DEACTIVATING')) == {'action': 'switched_to_fallback'}
    h.ecs.update_service.assert_called_once()
    assert h.ecs.update_service.call_args.kwargs['capacityProviderStrategy'] == FALLBACK
    assert h.ecs.update_service.call_args.kwargs['forceNewDeployment'] is True
    for status in ('STOPPING', 'DEPROVISIONING', 'STOPPED'):
        assert h.run(task_event(status))['action'] == 'no_change'
    h.ecs.update_service.assert_called_once()
    h.sns.publish.assert_called_once()
    assert 'Fargate Spot interruption' in h.sns.publish.call_args.kwargs['Subject']


def test_no_notification_without_topic(make):
    h = make(env={'SNS_TOPIC_ARN': ''})
    h.run(task_event('DEACTIVATING'))
    h.sns.publish.assert_not_called()


def test_a_failing_notification_does_not_fail_the_switch(make):
    h = make()
    h.sns.publish.side_effect = RuntimeError('denied')
    assert h.run(task_event('DEACTIVATING')) == {'action': 'switched_to_fallback'}


def test_strategy_order_does_not_matter(make):
    h = make(strategy=list(reversed(FALLBACK)))
    assert h.run(task_event('DEACTIVATING'))['action'] == 'no_change'


# ---------------------------------------------------------------------------------------------------------
# One-time revert schedule
# ---------------------------------------------------------------------------------------------------------

def test_interruption_schedules_a_one_time_revert(make):
    h = make()
    h.run(task_event('DEACTIVATING'))
    assert h.rule['ScheduleExpression'] == REVERT_AT
    assert h.rule['State'] == 'ENABLED'
    assert REVERT_AT in h.sns.publish.call_args.kwargs['Message']


def test_put_rule_keeps_the_description_and_event_bus(make):
    h = make()
    h.run(task_event('DEACTIVATING'))
    assert h.events.put_rule.call_args.kwargs == {
        'Name': REVERT_RULE, 'ScheduleExpression': REVERT_AT, 'State': 'ENABLED',
        'Description': 'Revert ECS service web', 'EventBusName': 'default'}


def test_later_events_of_the_interruption_keep_the_revert_time(make):
    h = make()
    h.run(task_event('DEACTIVATING'))
    h.index.utcnow = lambda: datetime(2026, 11, 30, 11, 36, 0, tzinfo=timezone.utc)
    for status in ('STOPPING', 'DEPROVISIONING', 'STOPPED'):
        h.run(task_event(status))
    h.events.put_rule.assert_called_once()
    assert h.rule['ScheduleExpression'] == REVERT_AT


def test_a_later_event_schedules_a_revert_that_the_first_event_failed_to_set(make):
    h = make(strategy=FALLBACK)
    h.run(task_event('STOPPING'))
    assert h.rule['State'] == 'ENABLED'
    assert h.rule['ScheduleExpression'] == REVERT_AT


def test_a_new_interruption_during_the_fallback_restarts_the_fallback_period(make):
    h = make(strategy=FALLBACK, rule_state='ENABLED')
    h.run(task_event('DEACTIVATING'))
    assert h.rule['ScheduleExpression'] == REVERT_AT
    h.sns.publish.assert_not_called()


@pytest.mark.parametrize('now, expected', [
    (datetime(2026, 11, 30, 11, 34, 0, tzinfo=timezone.utc), 'cron(34 12 30 11 ? 2026)'),
    (datetime(2026, 12, 31, 23, 30, 5, tzinfo=timezone.utc), 'cron(31 0 1 1 ? 2027)'),
])
def test_revert_cron_is_rounded_up_to_a_whole_minute(make, now, expected):
    h = make()
    assert h.index.revert_cron(now) == expected


def test_failing_to_schedule_the_revert_keeps_the_fallback_and_notifies(make):
    h = make(put_rule_error=RuntimeError('AccessDenied'))
    assert h.run(task_event('DEACTIVATING')) == {'action': 'switched_to_fallback'}
    assert any('Spot revert not scheduled' in subject for subject in h.subjects())
    assert any('Fargate Spot interruption' in subject for subject in h.subjects())


def test_revert_switches_to_normal_disables_the_rule_and_notifies(make):
    h = make(strategy=FALLBACK, rule_state='ENABLED')
    h.rule['ScheduleExpression'] = FIRED_AT
    assert h.run({'action': 'revert'}) == {'action': 'switched_to_normal'}
    assert h.ecs.update_service.call_args.kwargs['capacityProviderStrategy'] == NORMAL
    assert h.rule['State'] == 'DISABLED'
    assert 'Reverting to Fargate Spot' in h.sns.publish.call_args.kwargs['Subject']


def test_revert_on_the_normal_strategy_only_disables_the_rule(make):
    h = make(strategy=NORMAL, rule_state='ENABLED')
    h.rule['ScheduleExpression'] = FIRED_AT
    assert h.run({'action': 'revert'}) == {'action': 'no_change', 'strategy': 'normal'}
    h.ecs.update_service.assert_not_called()
    assert h.rule['State'] == 'DISABLED'


def test_a_revert_leaves_a_newer_schedule_alone(make):
    h = make(strategy=FALLBACK, rule_state='ENABLED')
    h.rule['ScheduleExpression'] = REVERT_AT  # rescheduled after the rule fired
    assert h.run({'action': 'revert'}) == {'action': 'switched_to_normal'}
    h.events.disable_rule.assert_not_called()
    assert h.rule['State'] == 'ENABLED'


def test_a_failed_service_lookup_on_a_revert_is_tried_again_later(make):
    h = make(strategy=FALLBACK, rule_state='ENABLED')
    h.rule['ScheduleExpression'] = FIRED_AT
    h.ecs.describe_services.side_effect = RuntimeError('throttled')
    assert h.run({'action': 'revert'}) == {'action': 'revert_failed'}
    assert h.rule['State'] == 'ENABLED'
    assert h.rule['ScheduleExpression'] == REVERT_AT
    assert 'Spot revert failed' in h.sns.publish.call_args.kwargs['Subject']


def test_a_failed_revert_is_tried_again_later(make):
    h = make(strategy=FALLBACK, rule_state='ENABLED', update_service_error=RuntimeError('throttled'))
    assert h.run({'action': 'revert'}) == {'action': 'revert_failed'}
    assert h.rule['State'] == 'ENABLED'
    assert h.rule['ScheduleExpression'] == REVERT_AT
    assert 'Spot revert failed' in h.sns.publish.call_args.kwargs['Subject']


def test_the_placeholder_is_the_rule_before_the_first_fallback(make):
    h = make()
    assert h.rule['ScheduleExpression'] == PLACEHOLDER
    assert h.rule['State'] == 'DISABLED'


# ---------------------------------------------------------------------------------------------------------
# Fargate Spot placement failures
# ---------------------------------------------------------------------------------------------------------

def test_placement_failure_on_the_normal_strategy_falls_back(make):
    h = make(strategy=NORMAL)
    assert h.run(placement_failure_event()) == {'action': 'switched_to_fallback'}
    assert h.ecs.update_service.call_args.kwargs['capacityProviderStrategy'] == FALLBACK
    assert h.rule['ScheduleExpression'] == REVERT_AT and h.rule['State'] == 'ENABLED'
    assert h.subjects() == ['web: No Fargate Spot capacity']


def test_placement_failure_on_the_fallback_strategy_restarts_the_fallback_period(make):
    h = make(strategy=FALLBACK, rule_state='ENABLED')
    assert h.run(placement_failure_event()) == {'action': 'no_change', 'strategy': 'fallback'}
    h.ecs.update_service.assert_not_called()
    assert h.rule['ScheduleExpression'] == REVERT_AT
    h.sns.publish.assert_not_called()


@pytest.mark.parametrize('event', [
    placement_failure_event(service_arn='arn:aws:ecs:eu-west-1:123456789012:service/example/other'),
    placement_failure_event(providers=['arn:aws:ecs:eu-west-1:123456789012:capacity-provider/FARGATE']),
    placement_failure_event(event_name='SERVICE_STEADY_STATE'),
], ids=['other service', 'regular Fargate', 'other service action'])
def test_ignores_other_service_actions(make, event):
    h = make(strategy=NORMAL)
    assert h.run(event) == {'action': 'ignored'}
    h.ecs.update_service.assert_not_called()


def test_placement_failure_with_another_strategy_is_ignored(make):
    h = make(strategy=[{'capacityProvider': 'FARGATE', 'weight': 1, 'base': 0}])
    assert h.run(placement_failure_event()) == {'action': 'ignored'}
    h.ecs.update_service.assert_not_called()


def test_the_verify_action_no_longer_exists(make):
    assert make(strategy=NORMAL).run({'action': 'verify'}) == {'action': 'no_op'}


def test_unknown_event(make):
    assert make().run({'foo': 'bar'}) == {'action': 'no_op'}


# ---------------------------------------------------------------------------------------------------------
# Re-registering the old target at the first event
# ---------------------------------------------------------------------------------------------------------

def test_no_target_calls_without_a_load_balancer(make):
    h = make()
    h.run(task_event('DEACTIVATING'))
    h.run(task_event('STOPPING'))
    h.elbv2.describe_target_health.assert_not_called()


def test_no_target_calls_when_disabled(make):
    h = make(targets={TG_A: [{OLD_IP: 'draining'}]}, env={'REREGISTER_OLD_TARGET': 'false'})
    h.run(task_event('DEACTIVATING'))
    h.run(task_event('STOPPING'))
    h.elbv2.describe_target_health.assert_not_called()
    h.ecs.describe_task_definition.assert_not_called()


def test_registers_the_old_target_again_once_ecs_drains_it(make):
    h = make(targets={TG_A: [{OLD_IP: 'healthy'}] * 3 + [{OLD_IP: 'draining'}]})
    assert h.run(task_event('DEACTIVATING')) == {'action': 'switched_to_fallback'}
    assert h.registered() == [{'TargetGroupArn': TG_A, 'Targets': [{'Id': OLD_IP, 'Port': 8080}]}]
    assert h.clock.now == 3


def test_registers_the_old_target_again_when_it_is_gone(make):
    h = make(targets={TG_A: [{}]})
    h.run(task_event('DEACTIVATING'))
    assert h.registered() == [{'TargetGroupArn': TG_A, 'Targets': [{'Id': OLD_IP, 'Port': 8080}]}]


def test_gives_up_when_ecs_never_deregisters(make):
    h = make(targets={TG_A: [{OLD_IP: 'healthy'}]})
    h.run(task_event('DEACTIVATING'))
    assert h.registered() == []
    assert 20 <= h.clock.now <= 22


def test_registers_again_in_every_target_group(make):
    h = make(targets={TG_A: [{OLD_IP: 'healthy'}] * 2 + [{OLD_IP: 'draining'}],
                      TG_B: [{OLD_IP: 'healthy'}] * 4 + [{OLD_IP: 'draining'}]})
    h.run(task_event('DEACTIVATING'))
    assert len(h.registered(TG_A)) == 1
    assert len(h.registered(TG_B)) == 1


def test_a_failing_registration_does_not_fail_the_switch(make):
    h = make(targets={TG_A: [{OLD_IP: 'draining'}]})
    h.elbv2.register_targets.side_effect = RuntimeError('denied')
    assert h.run(task_event('DEACTIVATING')) == {'action': 'switched_to_fallback'}


# ---------------------------------------------------------------------------------------------------------
# Releasing the old target at STOPPING
# ---------------------------------------------------------------------------------------------------------

def test_releases_at_stopping_without_a_stop_delay(make):
    h = make(targets={TG_A: [{OLD_IP: 'healthy'}]})
    h.run(task_event('STOPPING'))
    assert h.deregistered() == [{'TargetGroupArn': TG_A, 'Targets': [{'Id': OLD_IP, 'Port': 8080}]}]
    assert h.clock.now == 0


def test_release_leaves_a_draining_target_alone(make):
    h = make(targets={TG_A: [{OLD_IP: 'draining'}]})
    h.run(task_event('STOPPING'))
    assert h.deregistered() == []


def test_holds_the_old_target_until_a_replacement_is_healthy(make):
    h = make(labels={LABEL: '60'},
             targets={TG_A: [{OLD_IP: 'healthy', NEW_IP: 'initial'}] * 30 + [{OLD_IP: 'healthy', NEW_IP: 'healthy'}]})
    h.run(task_event('STOPPING'))
    assert len(h.deregistered()) == 1
    assert h.clock.now == 30


def test_hold_ends_before_the_declared_stop_delay(make):
    h = make(labels={LABEL: '60'}, targets={TG_A: [{OLD_IP: 'healthy', NEW_IP: 'initial'}]})
    h.run(task_event('STOPPING'))
    assert len(h.deregistered()) == 1
    assert h.clock.now == 52


def test_hold_ends_before_the_lambda_timeout(make):
    h = make(labels={LABEL: '60'}, targets={TG_A: [{OLD_IP: 'healthy'}]}, timeout_seconds=20)
    h.run(task_event('STOPPING'))
    assert len(h.deregistered()) == 1
    assert h.clock.now <= 17


def test_hold_releases_at_once_when_another_target_is_healthy(make):
    h = make(labels={LABEL: '60'}, targets={TG_A: [{OLD_IP: 'healthy', OTHER_IP: 'healthy'}]})
    h.run(task_event('STOPPING'))
    assert len(h.deregistered()) == 1
    assert h.clock.now == 0


def test_hold_releases_each_target_group_on_its_own(make):
    h = make(labels={LABEL: '60'},
             targets={TG_A: [{OLD_IP: 'healthy', NEW_IP: 'initial'}] * 5 + [{OLD_IP: 'healthy', NEW_IP: 'healthy'}],
                      TG_B: [{OLD_IP: 'healthy', NEW_IP: 'initial'}] * 9 + [{OLD_IP: 'healthy', NEW_IP: 'healthy'}]})
    h.run(task_event('STOPPING'))
    assert len(h.deregistered(TG_A)) == 1
    assert len(h.deregistered(TG_B)) == 1
    assert h.clock.now == 9


def test_hold_still_releases_after_an_error(make):
    h = make(labels={LABEL: '60'}, targets={TG_A: [{OLD_IP: 'healthy'}]})
    original = h.elbv2.describe_target_health.side_effect
    calls = {'n': 0}

    def failing_once(**kwargs):
        calls['n'] += 1
        if calls['n'] == 2:
            raise RuntimeError('throttled')
        return original(**kwargs)
    h.elbv2.describe_target_health.side_effect = failing_once
    h.run(task_event('STOPPING'))
    assert len(h.deregistered()) == 1


@pytest.mark.parametrize('value', ['abc', '-5', '60.5', '', '8'])
def test_invalid_or_too_small_stop_delays_release_at_once(make, value):
    h = make(labels={LABEL: value}, targets={TG_A: [{OLD_IP: 'healthy'}]})
    h.run(task_event('STOPPING'))
    assert len(h.deregistered()) == 1
    assert h.clock.now == 0


def test_other_labels_do_not_count(make):
    h = make(labels={'com.example.delay': '60'}, targets={TG_A: [{OLD_IP: 'healthy'}]})
    h.run(task_event('STOPPING'))
    assert h.clock.now == 0


def test_unreadable_task_definition_releases_at_once(make):
    h = make(describe_task_definition_error=RuntimeError('denied'), targets={TG_A: [{OLD_IP: 'healthy'}]})
    h.run(task_event('STOPPING'))
    assert len(h.deregistered()) == 1
    assert h.clock.now == 0


def test_custom_label_and_margin(make):
    h = make(labels={'acme/stop-delay': '30', LABEL: '60'}, targets={TG_A: [{OLD_IP: 'healthy', NEW_IP: 'initial'}]},
             env={'STOP_DELAY_LABEL': 'acme/stop-delay', 'HOLD_MARGIN_SECONDS': '10'})
    h.run(task_event('STOPPING'))
    assert h.clock.now == 20


def test_the_stop_delay_is_read_once_per_task_definition(make):
    h = make(labels={LABEL: '60'},
             targets={TG_A: [{OLD_IP: 'draining'}] + [{OLD_IP: 'healthy', NEW_IP: 'healthy'}]})
    h.run(task_event('DEACTIVATING'))
    h.run(task_event('STOPPING'))
    h.ecs.describe_task_definition.assert_called_once()


# ---------------------------------------------------------------------------------------------------------
# Safety release at DEPROVISIONING
# ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('eni_status, expected', [('ATTACHED', 1), ('DETACHING', 0), ('DELETED', 0)])
def test_deprovisioning_releases_only_while_the_eni_is_attached(make, eni_status, expected):
    h = make(targets={TG_A: [{OLD_IP: 'healthy'}]})
    h.run(task_event('DEPROVISIONING', eni_status=eni_status))
    assert len(h.deregistered()) == expected


def test_stopped_does_not_touch_targets(make):
    h = make(targets={TG_A: [{OLD_IP: 'healthy'}]})
    h.run(task_event('STOPPED', eni_status='DELETED'))
    assert h.deregistered() == []
    assert h.registered() == []
