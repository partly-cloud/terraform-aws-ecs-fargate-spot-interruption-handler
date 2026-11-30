import pytest

from conftest import (FALLBACK, LABEL, NEW_IP, NORMAL, OLD_IP, OTHER_IP, TG_A, TG_B, stuck_deployment,
                      task_event)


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


def test_revert_switches_to_normal_and_notifies(make):
    h = make(strategy=FALLBACK)
    assert h.run({'action': 'revert'}) == {'action': 'switched_to_normal'}
    assert h.ecs.update_service.call_args.kwargs['capacityProviderStrategy'] == NORMAL
    assert 'Reverting to Fargate Spot' in h.sns.publish.call_args.kwargs['Subject']


def test_revert_changes_nothing_on_the_normal_strategy(make):
    h = make(strategy=NORMAL, deployments=stuck_deployment(2))
    assert h.run({'action': 'revert'}) == {'action': 'no_change', 'strategy': 'normal'}
    h.ecs.update_service.assert_not_called()


@pytest.mark.parametrize('action', ['revert', 'verify'])
def test_stuck_deployment_on_the_normal_strategy_is_rolled_back(make, action):
    h = make(strategy=NORMAL, deployments=stuck_deployment(11))
    assert h.run({'action': action}) == {'action': 'switched_to_fallback'}
    assert 'rolled back' in h.sns.publish.call_args.kwargs['Subject']


def test_failed_deployment_is_rolled_back(make):
    h = make(strategy=NORMAL, deployments=stuck_deployment(11, rollout_state='FAILED'))
    assert h.run({'action': 'verify'}) == {'action': 'switched_to_fallback'}


def test_young_deployment_is_left_alone(make):
    h = make(strategy=NORMAL, deployments=stuck_deployment(9))
    assert h.run({'action': 'verify'}) == {'action': 'no_change', 'run': 'verify'}


def test_verify_never_reverts(make):
    h = make(strategy=FALLBACK)
    assert h.run({'action': 'verify'}) == {'action': 'no_change', 'run': 'verify'}
    h.ecs.update_service.assert_not_called()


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
