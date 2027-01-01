# Concurrency and stability

Stability under concurrent use and CPU pressure is a design requirement at
every public boundary. Startup latency, background preparation and lazy loading
preserve the same correctness contract as an uncontended invocation.

## Design rules

| Rule | Failure class prevented |
| --- | --- |
| Give every lazy or once-only initialization one owner at the scope of the resource, including imports, provider/Plugin preparation and caches. All concurrent callers join the same in-flight attempt and observe its completed result or failure. Define whether a later call may retry a failed attempt; do not publish a partial result. | Duplicate initialization, circular imports and poisoned caches; a Host-local lock cannot protect a process-global import shared by other Hosts. |
| Publish an object only after all required fields, dependencies and lifecycle hooks are constructed. Do not register callbacks or start consumers that can observe it earlier. | First-use attribute failures and callbacks into partially constructed services. |
| For background work introduced to reduce latency, trace every foreground path using the same resource. State how it joins preparation, observes failure and behaves if cancellation or shutdown wins. | A first execution racing warm-up, independent import paths and detached preparation. |
| A deadline measures only the operation it bounds. Start it at that operation's acknowledged start; exclude queueing, admission and unrelated initialization. Give those waits their own explicit bounds and cancellation policy. | Provider ceilings consumed by admission, and child-operation timeouts expiring before the child acts. |
| Synchronize ordering through events, handshakes or committed public state. Register a listener before releasing its producer; elapsed wall-clock time and sleeps establish no ordering. | Missed notifications, premature release and scheduler-dependent assertions. |
| Own resources at acquisition: bind port zero and retain the bound socket, retain the spawned process handle, and allocate unique per-invocation/per-process scratch and report paths. Release only resources that owner acquired. | Port pick-then-bind races, unrelated children treated as owned processes and concurrent report overwrites. |
| Retain stable identities across observation and release: volume UUIDs and owned handles, rather than recyclable device numbers, process numbers or names alone. | Cleanup or assertions targeting a replacement resource after identity reuse. |
| Scope shared mutable state to its execution context and lifetime. Distinguish task, thread, Context, Host and process scope; aggregate explicitly when a global value is required. Observation helpers obey the same rule. | Another task's work charged to this task, environment interference and cross-test observation contamination. |
| Wait on a Host descriptor through a selector, `poll` or the event loop, never `select()`, and raise the Host's soft open-file limit at start toward its hard limit. Every open Context holds descriptors, so a busy Host numbers them past 1024. | A CodeRun or shell failing once a Host holds more than `FD_SETSIZE` descriptors, and a launchd-started Host running out at 256. |
| Hold a cache entry's lease lock once per process and key, counting holders in the process; never one descriptor per Context or caller. A sandbox launch pins each Host-owned source, such as a Plugin package root or its lock, through one anchor per process and path that every resident process shares and that is replaced when the source is. | Descriptors growing as Contexts times Plugin packages until the Host exhausts its open-file limit. |
| Make cancellation and shutdown ordering explicit: stop admission, preserve or settle accepted work, await owned children/preparation, then release their dependencies. State who handles partial acquisition and replacement handoff. | Lost dispatch to a stopping child, orphaned work, teardown using closed stores and leaked resources. |

## Tests and acceptance

- Make overlap deterministic with injected gates at the contested boundary.
  Hold one caller in flight, enter the competing public path, then release it.
  Cover success, initialization failure and cancellation without using sleeps
  to make the race likely.
- Wait for public readiness, terminal events or committed observations. Reuse
  the public observation helpers; an intermediate snapshot or an unrelated
  child process is not evidence of completion or ownership.
- Wait for the observation that ends the scenario, such as a WorkItem's
  terminal state or a CodeRun's settlement, not for the first snapshot whose
  CodeRun count matches. A scripted CodeRun that reads an Operation's result
  awaits its Handle; the `code` tool's wait window is not an ordering.
- A browser frame attached before its first document commits has an empty URL.
  Code that inspects a page's frames treats it as holding no document; a loaded
  machine shows that state to an Agent acting right after `goto`.
- An idle resident process is reclaimed in the background, and its release
  closes the browser the Agent left open. A test finishes that release, by
  archiving the workspace or joining the reclaim, before it stops the Host, so
  the short test stop deadline does not absorb a loaded browser exit.
- An event handoff between a test thread and the product is bounded by the
  shared observation backstop. A wake that starts a sandbox process takes as
  long as the machine makes a process launch take.
- Isolate ports, scratch/report paths and environment changes between concurrent
  tests and invocations. Keep process-global import/environment mutation under
  its one owner, or use an isolated process when that is the tested boundary.
- Before review, a change adding background, concurrent or lazily initialized
  paths proves the affected public boundaries under contention through
  `uv run python tools/perdura_development/scripts/validation/test_gate.py targeted <nodes-or-paths>`.
  Use an explicit high worker width through `PYTEST_ADDOPTS` and bounded
  synthetic CPU pressure; record the actual width, pressure setup, targets and
  outcome as delivery evidence. A serial pass alone is insufficient. Use the
  existing allocator and selector; this is no new permanent width or timing
  budget and introduces no host lock or load admission.
- Inspect recovered nodes and their first-failure evidence. Before review,
  root-cause each recovered failure and fix it or identify the cause, evidence
  and follow-up in the issue or pull request. A solo retry is diagnostic
  evidence; a passing gate does not discharge the defect.

[Validation](validation-and-receipts.md) owns selection and evidence;
[Runtime model](runtime-model.md), [Startup and configuration](startup-and-configuration.md)
and [Plugin system](plugin-system.md) own the resource-specific lifecycles.


CodeRuns of one Agent run concurrently as tasks on one event loop and switch
only at `await`. Each fact has one consumer, chosen by one atomic Inbox claim
in a fixed order: a live awaiting coroutine, a matching message subscription,
then the wake table. A fact delivered twice is deduplicated by its identity;
a consumer lost to a restart passes the fact to the next consumer in that
order.

Neither a killed process nor a power loss loses a committed fact: the drive holds
each commit before it is answered, and so before code, a call or a send begins,
a permission counts, a sender is told that its input arrived, another store
hears of it, or a file is deleted. What had begun and had not committed its end
reads as unknown and is not repeated.
