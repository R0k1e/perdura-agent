# Perdura plugins

Plugins extend Perdura through immutable declarations loaded by the Host.

A plugin may declare:

- `ToolSpec` and `HandleSpec` callables with providers on the same tool surface;
- typed Plugin-owned RPC ports;
- namespaced MessageDefinitions, MessagePresentations and
  MessageGuideContributions, which the Plugin page lists and no prompt runs;
- immutable package resources and confined PER_JOB or PER_TASK file delivery;
- UI descriptors whose requested ports close over the declared and granted
  port inventory;
- frozen provider configuration schemas registered during bootstrap.

Plugins never receive the application container, a generic Kernel, a MessageLog
writer, or the instance root. Port providers execute Plugin-owned operations and
return typed results. Host code resolves package-relative paths, validates
owner-relative targets, and performs materialization.

A tool's result reaches the Agent as the value its call returns. The Host writes
every Message itself, so a Plugin emits none.

Per-job UI is an ordinary job-scoped plugin. The `plugin-authoring` skill is the
single authoring entrypoint and includes the product request:
`Request UI: create a per-job UI for this task.`

See [authoring.md](authoring.md) for the package contract and
[examples/plugins/README.md](../../../../../examples/plugins/README.md) for small examples.
