#!/usr/bin/env bash
# delay-stop.sh: run a command and forward a stop signal to it only after a delay.
#
# usage: delay-stop.sh <seconds> <command> [args...]
#
# The command runs as a child process. When this script receives SIGTERM, SIGINT, SIGQUIT or SIGWINCH (one of
# them is normally the image's STOPSIGNAL: SIGTERM by default, SIGQUIT for nginx, SIGWINCH for Apache httpd),
# the command keeps running for <seconds>, and then gets the same signal.
# The exit status is the command's own. A second stop signal does not restart the delay. When the command
# exits by itself during the delay, the script exits at once with its status.
#
# Purpose: a container that is being stopped keeps serving for a while, for example until a replacement has
# registered in a load balancer. The container's stop timeout (ECS stopTimeout, docker stop -t) still applies:
# the platform kills the container when it runs out, delay or not. Keep <seconds> plus the command's own
# shutdown time below it.
#
# Signals other than these four are not forwarded. As PID 1 the script ignores every signal it does not trap, so
# an image with another STOPSIGNAL is stopped only by the stop timeout. A delay of 0 runs the command with exec.
set -e

if [ "$#" -lt 2 ]; then
    echo "usage: $0 <seconds> <command> [args...]" >&2
    exit 64
fi

delay="$1"
shift
case "$delay" in
    ''|*[!0-9]*)
        echo "delay-stop: '${delay}' is not a whole number of seconds" >&2
        exit 64
        ;;
esac

if [ "$delay" = "0" ]; then
    exec "$@"
fi

# Job control, so the command does not start with SIGINT and SIGQUIT ignored, as background jobs of a
# non-interactive shell otherwise do. It then gets every forwarded signal with its normal disposition.
set -m
"$@" &
child=$!
stop_signal=""
stop_deadline=0
stop_forwarded=0

# The traps only record the signal. The countdown runs in the loop below, so the final wait always returns
# the exit status of the command itself.
trap '[ -n "$stop_signal" ] || stop_signal=TERM' TERM
trap '[ -n "$stop_signal" ] || stop_signal=INT' INT
trap '[ -n "$stop_signal" ] || stop_signal=QUIT' QUIT
trap '[ -n "$stop_signal" ] || stop_signal=WINCH' WINCH

echo "delay-stop: started '$1' (pid ${child}), stop signals are forwarded after ${delay}s"

while kill -0 "$child" 2>/dev/null; do
    if [ -n "$stop_signal" ] && [ "$stop_deadline" = "0" ]; then
        # SECONDS counts whole seconds, so one more second guarantees at least the configured delay
        stop_deadline=$((SECONDS + delay + 1))
        echo "delay-stop: received SIG${stop_signal}, forwarding it in ${delay}s"
    fi
    if [ "$stop_deadline" != "0" ] && [ "$stop_forwarded" = "0" ] && [ "$SECONDS" -ge "$stop_deadline" ]; then
        stop_forwarded=1
        echo "delay-stop: forwarding SIG${stop_signal}"
        kill -s "$stop_signal" "$child" 2>/dev/null || true
    fi
    # One second step. A trapped signal ends the wait at once, so a stop signal is noticed immediately.
    sleep 1 &
    wait $! || true
done

status=0
wait "$child" || status=$?
exit "$status"
