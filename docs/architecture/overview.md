# Architecture

mirror.py maintains local copies of remote package repositories on Linux. Its
normal service mode separates scheduling and state management from subprocess
execution. It also offers foreground commands for one-off synchronization.

## Design principles

A sync method can check a local directory, run a single command, or rebuild
and verify disk images. All three fit the same job lifecycle. The complexity
of a repository protocol should stay within the method that implements it.

### Keep sync methods independent

The core defines the plug-in interface. Each method owns its options, validation,
discovery, transfer strategy, verification, recovery rules, and cleanup. Methods
may use shared utilities but must not depend on one another's implementations.

The registry maps method names to plug-ins. Outside registration, shared code
must call the registered hooks without importing a specific method or branching
on its name. Keep method-specific CLI options, RPCs, environment variables, and
state fields out of shared interfaces.

Adding a method should not require a worker upgrade or a socket protocol
change. As a design check, remove the method and its registration. The other
methods should still work without changes to the scheduler, configuration
loader, or clients. Existing exceptions do not justify new ones.

### Justify changes to the core

Use the existing plug-in interface first. Extend the core only for a concrete
runtime responsibility that can be described and tested independently of the
method that needs it. Jobs that do not use an optional capability should
require no extra state, threads, or communication channels.

For example, a method that needs checkpoints owns their format, validation,
acknowledgement rules, and recovery logic. Keep that protocol inside the
method. Renaming a method-specific RPC does not make it reusable. If the core
needs to store or transport private state, it must treat the contents as opaque.

### Separate scheduling from execution

The master owns scheduling and package state. Scheduled, manual, and
push-triggered syncs share a limit of one active job per package. Duplicate
requests must leave the running job and its log intact. A failure in one job,
event handler, or optional status output must leave unrelated jobs running.

Keep command construction free of network and filesystem operations. Run
long-lived workflows in a worker-managed subprocess, including any discovery
that requires the job's identity or environment. The worker supervises
processes without interpreting repository data. The method keeps temporary
resources available throughout the run and cleans them up when it ends.

Standalone execution reuses the method's implementation and returns the
result to the caller without updating daemon state.

### Preserve running work across changes

Restarting the master must leave jobs already running under the worker intact.
On reconnect, the master reconciles recorded state with the worker's active
jobs. If the worker is unreachable, the outcome is unknown. Mark a missing
job as `ERROR` only after preparation ends and the worker consistently reports
its absence beyond the grace periods. The worker limits retries for completion
notifications. The master ignores duplicates for resolved jobs.

Validate a configuration reload before applying it. If a package changes sync
methods during a run, let the original method complete its cleanup before the
replacement takes effect. Report changes that require a service restart.

### Separate configuration, recovery state, and public status

Operators own `config.json`. The master and worker treat it as read-only.
The master saves private runtime state in `stat.json` under the state lock
and replaces the file atomically. Derive `status.json` and status RPC responses
from the fields their readers need. Keep credentials and private recovery data
out of both.

Clients should be able to inspect and control jobs through the master API
without installing the corresponding sync plug-in.

### Protect the published repository

Each method defines what makes a repository usable. Verify required content
before publishing metadata that refers to it. A failed request or partial
listing cannot establish that an upstream file was removed. Preserve existing
data until the method can confirm that deletion is safe. Report success only
after the required checks pass.

### Keep deployment simple

Prefer the host's filesystem, Unix sockets, and existing tools. Keep optional
dependencies local to the methods that need them. Operators should be able
to serve repository files directly from disk even when both mirror.py
services are stopped.

## Runtime modes

```
                         master.sock
mirror tui/push/reload ───────────────▶ MasterServer
                                          │
mirror daemon                              │ schedules and tracks
  ├─ MasterServer                          ▼
  └─ WorkerClientSupervisor ─────────▶ sync plug-in
              ▲                           │ execute_command RPC
              │ job_finished              ▼
              └────────────────────── WorkerServer ──▶ subprocess
                                      mirror worker

mirror standalone ──▶ sync plug-in ──▶ foreground subprocess

mirror worker-execute ubuntu/jigdo ──▶ specialized foreground workflow
```

The master owns configuration, scheduling, package state, per-run logging, and
the client-facing RPC API. The worker owns subprocess lifetimes. If the master
restarts, a running subprocess remains under the worker. A supervised
`WorkerClient` reconnects with exponential backoff, and the worker retries
completion notifications for finished jobs.

`mirror standalone` activates the same sync plug-ins without either socket
server. Calls that would normally delegate to the worker instead use the
foreground process runner, and completion is returned to the CLI without
persisting daemon status files.

The `worker-execute` commands are another foreground path. They expose the
specialized Ubuntu and jigdo workflows used as subprocess entry points by those
daemon sync methods. The apt-mirror2 and debmirror methods use private Python
wrapper entry points instead, allowing repository discovery and native tool
execution to happen under the worker's identity and environment.

## Master-worker flow

1. The daemon loads the main configuration and runtime state, registers enabled
   plug-ins, initializes logging, and starts `MasterServer`.
2. Starting the master also starts `WorkerClientSupervisor`, which maintains a
   persistent connection to `worker.sock`.
3. Once per second, the daemon skips disabled and running packages, then checks
   `lastsync`, `syncrate`, and the error retry interval to decide what is due.
4. `mirror.sync.start()` records the running log and `SYNC` status, then invokes
   the selected sync plug-in in a daemon thread.
5. The plug-in validates settings, builds its command, and calls
   `mirror.socket.worker.execute_command()`. The worker starts the process with
   the configured UID, GID, environment, and log destination.
6. When the process exits, the worker broadcasts `job_finished`. The master
   calls `mirror.sync.on_sync_done()`, runs the plug-in completion hook when
   present, finalizes the log, changes the status to `ACTIVE` or `ERROR`, and
   persists state.

The daemon also reconciles package state with worker jobs. It repairs a package
whose worker job is running but whose status is stale, and eventually marks a
stale `SYNC` package as `ERROR` when the worker no longer has its job. An
optional global maximum runtime watchdog stops overlong worker jobs.

## Client-facing master RPC

The master socket serves the TUI and command-line control clients. Its handlers
provide health and runtime information, package listing, manual start and stop,
push-triggered synchronization, and configuration reload. The daemon writes the
active master socket path to `/var/run/mirror/master.sock.path`; clients prefer
that metadata when `--socket` is omitted.

`list_packages` returns `{"packages": [...]}` and `get_package` returns one
package status object. Each object contains `id`, `name`, `href`, `synctype`,
`syncrate` (ISO 8601), `link`, `disabled`, `lastsync`, `timestamp`, and the nested
`status`/`statusinfo` state. Package `settings`, source and destination paths,
and options such as credentials are omitted. The TUI consumes these display
fields without requiring the server's sync plug-ins to be installed locally.
This response format uses IPC protocol version 3; master, worker, and clients
must be upgraded together.

The TUI keeps one `MasterClient` connection, polls package state once per
second, and performs manual start/stop RPCs outside the UI event loop. Its log
reader accepts only regular non-symlink files under the configured package log
root, supports plain and gzip files, and keeps bounded disk-backed windows while
paging large logs.

## Socket protocol

Master and worker IPC uses length-prefixed JSON frames over Unix domain
sockets. Every connection completes a three-step handshake—server information,
client information, then confirmation—before application messages are handled.
The framing supports request/response RPCs and asynchronous notifications on
the same persistent connection.

The two sockets have distinct roles:

- `master.sock` accepts control and status RPCs from CLI clients.
- `worker.sock` accepts process-management RPCs from the master and sends
  `job_finished` notifications back over connected clients.

## Plug-in lifecycle

The plug-in framework is active and has two loading phases:

1. Package import registers the built-in sync plug-ins so package validation
   knows every built-in method.
2. Configuration loading applies built-in enable/disable settings and discovers
   third-party entry points from `mirror.sync`, `mirror.event`, and
   `mirror.status`.

External plug-ins declare a `(major, minor)` API version. Incompatible major
versions and plug-ins that require a newer minor version are skipped. Sync
plug-ins supply execution hooks, event plug-ins register event handlers, and
status plug-ins can extend or transform status payloads or write additional
status outputs.

Per-plug-in JSON configuration is stored beside the main configuration and is
read lazily. A plug-in may expose a `create_config` callback, invoked explicitly
with `mirror plugin config create`; normal daemon startup never creates or
rewrites plug-in configuration.

## Module map

| Module | Responsibility |
|--------|----------------|
| `mirror/__main__.py` | Click entry point and top-level command registration. |
| `mirror/command/` | Service, control, TUI, plug-in, standalone, and worker-workflow commands. |
| `mirror/config/` | Main JSON loading, safe runtime reload, state persistence, and web status output. |
| `mirror/structure/` | Configuration, package, settings, and status data structures. |
| `mirror/socket/` | Framed Unix socket protocol plus master and worker clients and servers. |
| `mirror/sync/` | Built-in sync plug-ins, scheduling state, and completion handling. |
| `mirror/worker/` | Foreground and background subprocess lifecycle, log merging, and pruning. |
| `mirror/plugin/` | Built-in registration, external entry-point loading, API compatibility, and status hooks. |
| `mirror/event/` | Priority-based event publication and subscription. |
| `mirror/logger/` | Daemon and package logging, rotation, compression, and ownership. |
| `mirror/toolbox/` | Duration parsing, command lookup, and other shared utilities. |

## Persistence and paths

| Path | Purpose | Written during daemon runtime? |
|------|---------|--------------------------------|
| `/etc/mirror/config.json` | Operator-supplied main configuration | No |
| `/var/lib/mirror/stat.json` | Persistent package runtime state | Yes, by atomic replacement |
| `/var/run/mirror/` | PID, socket, and active socket-path metadata | Yes |
| `/var/log/mirror/` | Daemon and per-package logs | Yes |
| `/var/www/mirror/status.json` | Web-facing package status | Yes, by atomic replacement |

The main configuration is read-only after provisioning. `mirror setup` creates
it only when it is absent. Runtime status, error counts, log paths, and
timestamps belong in `stat.json`; web-facing state belongs in `status.json`.
Plug-in status outputs are separate files owned by their plug-ins.

## Built-in sync methods

| Method | Execution model |
|--------|-----------------|
| `rsync` | Validates rsync options, optionally checks FFTS metadata, then delegates rsync to the worker. |
| `ftpsync` | Creates a temporary archvsync environment, preferring a git clone and falling back to the bundled archive, then delegates `ftpsync` to the worker. |
| `lftp` | Builds a validated lftp mirror script and delegates it to the worker. |
| `bandersnatch` | Runs the PyPI mirror command through the worker. |
| `local` | Verifies that the authoritative local destination exists; no subprocess is needed. |
| `ubuntu` | Delegates the `worker-execute ubuntu` two-stage rsync workflow. |
| `jigdo` | Delegates the `worker-execute jigdo` template sync, image reconstruction, final ISO pull, and trace workflow. |
| `debmirror` | Builds a native debmirror command, discovers omitted distributions, sections, and architectures inside the worker wrapper, and runs with isolated debmirror configuration. |
| `apt-mirror2` | Resolves one or more APT repositories inside the worker wrapper, generates a temporary apt-mirror2 configuration, and runs the optional `apt-mirror==16` implementation. |
