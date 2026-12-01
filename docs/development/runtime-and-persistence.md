# Runtime and persistence

## Stability

Load [Concurrency and stability](../architecture/concurrency-and-stability.md)
before planning runtime, startup, Plugin or concurrent work. Trace every
foreground user of a background or lazy resource; identify its initialization
owner, publication point, deadline scope, stable identity and shutdown order.
Apply the page's design rules to production code and observation helpers alike.

## Resources and persistence

- Build structured concurrency on anyio and uvloop. Acquire and release
  resources with `contextlib`; asynchronous acquisition is all-or-nothing.
- Listen for `SIGTERM` and let in-flight work finish through an explicit
  shutdown boundary. External calls require timeouts, bounded backoff, and a
  circuit or bulkhead; no operation waits forever.
- Keep imports at module top level within implementation modules. Resolve
  admitted implementations only at the named declaration boundaries: CLI
  command/composition resolution, Host PluginImplementations, sandbox
  ToolClassSpec/Module binding, and registered resource-driver factories.
  CEL compilation and evaluation import their parser at first use under Python's
  import lock; schema-only consumers do not load the parser. Immutable boundary
  models may defer unused validator/serializer construction until validation.
  Generated SDK models may defer schema construction through their generator.
  These boundaries preserve eager inventory and validation contracts; arbitrary
  function-local imports and cycles remain forbidden.
- Keep persistence behind repository interfaces. SQLite or another adapter is
  selected by the composition root, never by domain logic.
- Resolve paths and frequently changed parameters through Typer, Hydra,
  configuration files, or environment variables. Never hard-code machine
  paths or experiment values in production code.
- Version experiment inputs and seeds with the code that consumes them.
- Treat durable history, materialized state, replay, and temporary validation
  I/O as separate lifecycles. Receipts, plans, fixtures, and delivery state
  stay on durable storage; only disposable test I/O may use a RAM-backed root.
