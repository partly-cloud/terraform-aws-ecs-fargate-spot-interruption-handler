# Example: delaying a container's stop

This is an example, not part of the module. The module only needs the application container to keep serving for a while after its stop signal (see [Stop delay](../../README.md#stop-delay)). How a container does that depends on the application, and a server's own drain or shutdown-delay setting is usually the better choice when it has one.

`delay-stop.sh` shows one way to do it for a server that stops at once on its stop signal. It runs the server as a child process and forwards the stop signal only after a delay.

```
delay-stop.sh <seconds> <command> [args...]
```

- When the script receives `SIGTERM`, `SIGINT`, `SIGQUIT` or `SIGWINCH`, the command keeps running for `<seconds>` and then gets the same signal. These cover common stop signals: `SIGTERM` by default, `SIGQUIT` for nginx, `SIGWINCH` for Apache httpd.
- The delay is at least `<seconds>` and up to about 2 seconds more, because the script counts whole seconds.
- A second stop signal does not restart the delay. When the command exits during the delay, the script exits at once with its status.
- A delay of `0` runs the command directly with `exec`.
- It needs `bash`.

For example, in front of the nginx image's own entrypoint:

```dockerfile
FROM nginx:1.29
COPY delay-stop.sh /usr/local/bin/delay-stop.sh
ENTRYPOINT ["/usr/local/bin/delay-stop.sh", "60", "/docker-entrypoint.sh"]
CMD ["nginx", "-g", "daemon off;"]
```

## Things to consider with any delay

- Every stop of the task is delayed, not only Spot interruptions: deployments, scale-in and the handler's scheduled revert too. ECS takes the task out of its target groups before it stops it, so in those cases the delay only adds runtime.
- The delay plus the server's graceful shutdown must fit into the container's `stopTimeout`, and into the 120 seconds Fargate Spot allows after the notice.
- The Docker label on the container definition must declare the same delay, so the handler knows how long it may keep the old target registered.
- A wrapper as PID 1 changes which process receives signals. With this script, signals other than the four stop signals do not reach the server.
