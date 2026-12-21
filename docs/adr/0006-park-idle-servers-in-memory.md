# Park idle Servers in place instead of stopping them

Idle quiescence (ADR-0002) stops an idle Server's processes, so everything it held in
memory is gone and the next request pays a cold start. The `park` idle mode keeps the
processes and takes their memory away instead. `idle_mode` is set per Server (NULL
inherits) with a runtime setting as the default, `stop` unless changed. Like
`idle_timeout_s` it sits outside `config_hash`.

## How a park works

`app.supervisor.park` does it with ptrace on the control plane's own descendants, which
needs no capability, no swap and no host change. When the idle sweep finds a Server
whose window has passed, the effective mode is `park`, and the probe passed, it
parks the whole tree under the bridge, bridge included, so remote, openapi and graphql
Servers benefit too.

1. `PTRACE_SEIZE` with `PTRACE_O_EXITKILL`, then `PTRACE_INTERRUPT`, on every thread
   of every process in the tree (the same tree `resources` measures). It repeats until
   a pass finds no new thread.
2. One list of ranges decides both what is saved and what is dropped: the private
   mappings the process can read itself, minus kernel mappings, I/O and PFN maps, and
   the pages holding any thread's rseq area. The kernel writes a thread's CPU and
   concurrency ids there on every return to user space, the injected call's included,
   so a copy written back on wake would disagree with the kernel, and newer kernels
   kill the thread for that. For each range, `/proc/<pid>/pagemap` says which pages
   are present or swapped and not file pages (guard pages from `MADV_GUARD_INSTALL`
   read as swapped and are skipped: they hold nothing and survive the drop). Those are read from `/proc/<pid>/mem` and appended to
   `<data_dir>/parked/<id>.mem` (0600, in a 0700 directory). All-zero pages of
   anonymous mappings are skipped. In file-backed private mappings they're kept,
   because dropping one brings back the file's bytes.
3. One stopped thread per process is pointed at a `syscall` instruction in that
   process's own vDSO with `madvise(start, len, MADV_DONTNEED)` for each of those
   ranges and single-stepped through it. Its registers are saved first and put back
   after. `orig_rax` is set to -1 for the injected call so the kernel won't treat it as
   an interrupted syscall to restart.
4. The tree stays stopped. The unit stays registered (its port and PID are still real)
   and reads `idle`, and the id is in the supervisor's idle set, so the proxy wakes it
   exactly as it wakes a stopped one.

A wake writes every dumped page back through `/proc/<pid>/mem`, detaches every thread,
re-sends any signal the park held back, and deletes the dump. Signals that arrive while
parked stay pending and are delivered when the threads resume. The reconcile pass that
consumes the wake's activation request does it in place of a fresh activation, so the
PID, pipes, listening socket and the bridge's upstream session all survive.

ptrace binds a tracee to the thread that attached it, so every ptrace call runs on one
dedicated tracer thread. `PTRACE_O_EXITKILL` makes the kernel kill the tree if that
thread or the control plane dies, so a tree can never run on with its memory gone. A
real parent's wait sees its traced child's ptrace stops on Linux, which would break a
thread-based asyncio child watcher, so the probe also requires the pidfd watcher. For
the same reason the control plane must run on the stdlib asyncio loop: uvloop (uvicorn's
`--loop auto` pick whenever it is installed) reaps its subprocesses with `waitpid` on
every SIGCHLD, so it takes the bridge's stop (the park times out) and records the bridge
as exited (the stop that follows never signals it, leaking the tree). The image runs
`--loop asyncio`, and the probe refuses any loop that isn't asyncio's own.

## Failing closed

- The probe fails: every Server set to park stops instead, and the reason is logged
  once. It runs the first time a Server would park (never at boot, so an instance that
  doesn't park never traces anything) and checks x86-64, Yama `ptrace_scope` below 2
  the pidfd watcher and the stdlib event loop, then parks and wakes a throwaway child three times (run as the
  child user under `MCPE_CHILD_UID`). The child holds known bytes and a thread, and it
  must answer with the same digest after every wake, so a host where a park kills or
  corrupts a process never parks. Under `MCPE_CHILD_UID` the control plane runs as root
  and its children as another user, so tracing them needs `CAP_SYS_PTRACE`, which
  Docker leaves out by default. Without it the probe's seize is refused and its reason
  names `--cap-add=SYS_PTRACE`.
- A docker Server always stops. Its memory lives in a container under the Docker
  daemon, not under the bridge.
- A park fails at any step: the engine writes back whatever it dropped, restores
  registers and detaches, so the tree runs on untouched. If it can't, it kills the tree.
  Either way the sweep then stops the Server as `stop` would.
- A wake fails (a parked process died, a page can't be written back): the whole tree
  is killed and the Server cold starts, with the reason in the log.
- A launch-config change, restart, disable, delete, cache clear or shutdown discards
  the parked tree (kill, reap, delete the dump) before anything else touches the unit.
  A config change on a Server nobody woke leaves it idle; the next wake cold starts.
- A request accounted to a parked Server (a group's member call reaches the frozen
  bridge's backlog without the proxy's wake) asks for a wake. A request already in
  flight, or an open MCP session, keeps the sweep from parking at all.
- Dumps hold whatever the Server had in RAM, secrets included. They're root-only, never
  under `cache/`, never exported or logged, deleted after every wake and discard, and
  swept at boot, since a parked tree can't outlive the process that traced it.
- Periodic health checks are cancelled before the park and never run on an idle unit.

## Limits

- x86-64 only. arm64 needs `PTRACE_GETREGSET` and the `svc #0` in its vDSO.
- Shared memory (`MAP_SHARED`, shmem, memfd regions) is left alone and stays resident.
  Pages a forked child still shared copy-on-write with its parent come back as two
  private copies.
- Clocks jump. Timers fire late after a long park and a parked Server sends no
  heartbeats, so an upstream that expects them may drop the connection and the Server
  has to reconnect on wake, like a laptop after sleep.
- Each park writes about the tree's anonymous memory to disk, and a wake reads it back.
  The win is state and slow warm-ups (indexes, model loads), not light servers that
  cold start in a second.
- Asynchronous I/O the kernel completes into a parked process's memory (io_uring, AIO)
  would be overwritten by the wake. Servers that keep such I/O in flight while idle
  should use `stop`.
