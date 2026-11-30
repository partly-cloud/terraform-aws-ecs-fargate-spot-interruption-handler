"""Runs container/delay-stop.sh as a real process with a small bash child that reports the signals it gets."""
import os
import signal
import subprocess
import time

import pytest

SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'container', 'delay-stop.sh'))

# Prints "ready", then "got <SIGNAL>" and exits 0 on TERM. Runs until it is stopped.
CHILD = ['bash', '-c', 'trap "echo got TERM; exit 0" TERM; echo ready; while :; do sleep 0.1; done']


def start(delay, command=CHILD):
    process = subprocess.Popen([SCRIPT, str(delay), *command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True)
    # Wait until the child is up, so its trap is installed before the signal is sent
    for line in process.stdout:
        if 'ready' in line:
            break
    return process


def finish(process, timeout=15):
    output, _ = process.communicate(timeout=timeout)
    return process.returncode, output


@pytest.mark.parametrize('stop_signal', [signal.SIGTERM, signal.SIGINT, signal.SIGQUIT, signal.SIGWINCH],
                         ids=lambda s: s.name)
def test_forwards_the_received_signal_after_the_delay(stop_signal):
    name = stop_signal.name[3:]
    child = ['bash', '-c', f'trap "echo got {name}; exit 0" {name}; echo ready; while :; do sleep 0.1; done']
    process = start(2, child)
    sent = time.monotonic()
    process.send_signal(stop_signal)
    code, output = finish(process)
    elapsed = time.monotonic() - sent
    assert code == 0
    assert f'got {stop_signal.name[3:]}' in output
    # At least the delay, and at most about 2 s more (the wrapper counts whole seconds)
    assert 2 <= elapsed < 5, elapsed


def test_a_second_signal_does_not_restart_the_delay():
    # The wrapper counts whole seconds: a delay of 3 s forwards after 4 to 5 s. A restart at the second
    # signal (2.5 s) would forward after at least 6.5 s.
    process = start(3)
    sent = time.monotonic()
    process.send_signal(signal.SIGTERM)
    time.sleep(2.5)
    process.send_signal(signal.SIGTERM)
    finish(process)
    assert time.monotonic() - sent < 6.2


def test_the_command_keeps_running_during_the_delay():
    process = start(2)
    process.send_signal(signal.SIGTERM)
    time.sleep(1)
    assert process.poll() is None
    finish(process)


def test_exits_at_once_with_the_command_status_when_it_ends_during_the_delay():
    process = start(30, ['bash', '-c', 'trap "" TERM; echo ready; sleep 1; exit 3'])
    process.send_signal(signal.SIGTERM)
    started = time.monotonic()
    code, _ = finish(process)
    assert code == 3
    assert time.monotonic() - started < 5


def test_passes_the_exit_status_of_a_command_killed_by_the_forwarded_signal():
    process = start(1, ['bash', '-c', 'echo ready; exec sleep 30'])
    process.send_signal(signal.SIGTERM)
    code, _ = finish(process)
    assert code == 128 + signal.SIGTERM


def test_delay_zero_runs_the_command_directly():
    result = subprocess.run([SCRIPT, '0', 'bash', '-c', 'exit 7'])
    assert result.returncode == 7


@pytest.mark.parametrize('arguments', [[], ['5'], ['5x', 'true'], ['-1', 'true']])
def test_rejects_invalid_arguments(arguments):
    result = subprocess.run([SCRIPT, *arguments], capture_output=True)
    assert result.returncode == 64
