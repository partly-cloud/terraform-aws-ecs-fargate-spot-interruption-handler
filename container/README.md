# delay-stop.sh

`delay-stop.sh` runs a command and forwards a stop signal to it only after a delay, so a container that is being stopped keeps serving for a while. With the Spot interruption handler it keeps an interrupted task serving until its replacement is healthy.

```
delay-stop.sh <seconds> <command> [args...]
```

- The command runs as a child process. When the script receives `SIGTERM`, `SIGINT`, `SIGQUIT` or `SIGWINCH`, the command keeps running for `<seconds>` and then gets the same signal. These cover the usual stop signals: `SIGTERM` by default, `SIGQUIT` for nginx, `SIGWINCH` for Apache httpd.
- The delay is at least `<seconds>` and up to about 2 seconds more, because the script counts whole seconds.
- A second stop signal does not restart the delay.
- The exit status is the command's own. When the command exits during the delay, the script exits at once.
- A delay of `0` runs the command directly with `exec`.
- It needs `bash`. Alpine-based images do not have it by default (`apk add bash`).

## In an image

Put the script in front of the existing entrypoint and keep the image's command:

```dockerfile
FROM nginx:1.29
COPY delay-stop.sh /usr/local/bin/delay-stop.sh
ENTRYPOINT ["/usr/local/bin/delay-stop.sh", "60", "/docker-entrypoint.sh"]
CMD ["nginx", "-g", "daemon off;"]
```

An entrypoint script can also call it as its last step, with the delay from an environment variable:

```sh
exec /usr/local/bin/delay-stop.sh "${STOP_DELAY_SECONDS:-0}" "$@"
```

Then declare the same delay on the container definition with the module's Docker label (`stop_delay_label` output), and keep `stopTimeout` above the delay plus the server's shutdown time. See [Stop delay](../README.md#stop-delay).

## What it affects

- Every stop of the task is delayed, not only Spot interruptions: deployments, scale-in and the handler's scheduled revert too. ECS takes the task out of the target groups before it stops it, so in those cases the delay only adds runtime. A deployment does not wait for the old task to finish stopping.
- The script is PID 1. It ignores signals it does not trap, so an image with another stop signal is stopped only by the stop timeout, and other signals sent to PID 1 (for example `SIGHUP` to reload) do not reach the server.
- The command runs with job control (`set -m`), in its own process group, so it starts with normal signal dispositions.
