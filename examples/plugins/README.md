# Plugin examples

Examples demonstrate the same public plugin mechanism used by built-ins.

Declare visible callables and their providers together through the plugin tool
surface. Register typed Plugin-owned RPC ports when a UI or Host consumer needs
a backend capability. Return what the Agent should read from the tool call. The
Host records every tool result itself, so a package needs no Message of its own.

Registration executes in the admission child and emits a digest-bound declaration
document. Use package-local callable references for runtime factories and JSON
initializer data. Host startup, Context views, Catalog and `man()` consume the
stored document. Runtime factories receive `PluginRuntimeContext`; secrets and
live clients belong there. Modules are shared per package digest, so Context and
Run mutable state belongs in returned factory objects. Installed Plugins are
trusted Host code; admission validates declarations and is not a security boundary.

The small examples keep pure definitions and their factories in
`dev.perdura/plugin.py`; their documents reference that package-local source
explicitly. Config and tool examples route secret-dependent status reads through
declared kernel operations whose driver factories receive runtime capabilities.
Registration never reads secrets or publishes owner state through class globals.

`example_ui` shows a static UI declared in the manifest: assets lie under
`dashboard/` and the Host serves them. A package with only a UI holds its
manifest and those assets and nothing else, so it carries no README of its own.

Filesystem examples use package-relative source paths and confined owner-relative
targets. Example code must not accept arbitrary host Paths, a Kernel object, an
instance root, or a MessageLog writer.

Run the repository-owned plugin test selection through the pinned toolchain:

```bash
mise exec -- uv run --no-sync python \
  tools/perdura_development/scripts/validation/test_gate.py \
  targeted packages/perdura/tests/unit/plugins
```
