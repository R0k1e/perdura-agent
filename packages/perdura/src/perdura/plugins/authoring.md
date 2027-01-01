# Plugin Authoring

This document is the internal index for the Perdura Plugin ABI. The canonical
surface examples live in `examples/plugins/README.md`.

## Package lifecycle

1. Call `workspace.plugins.dev.new(name, version)` to create a draft in the execution
   workspace, or call `workspace.plugins.dev.checkout(name, version)` to materialize one exact
   Catalog package there.
2. For a workspace App, edit the manifest and files under `commands/`. Use a trusted widget when it fits.
   Choose
   `template="list"` for command results on open and labelled actions, `glance`
   for a daily brief, `manage` for a planning board and calendar, or `tool`
   for a distance converter. The `form` widget provides raw JSON command access.
   When none fits, `template="own-page"` scaffolds a confined page with its
   status command. Declare the page files under `dashboard/`.
3. Call `workspace.plugins.install(path)` to admit the source directory directly, or call
   `workspace.plugins.dev.pack(path)` first when a deterministic `me.agentdir/packages/<name>-<version>.zip`
   transport artifact is required and install that returned absolute ZIP path. The
   install also enables the exact installed identity in the current space.

Every Agent-visible Plugin filesystem location is returned as `path`, an
absolute path under a declared Context/Run filesystem capability (`me.userdir`,
`me.workspace`, or `me.agentdir`).
`workspace.plugins.dev.pack(path)` and
`workspace.plugins.install(path)` accept that same absolute form, either a source
directory or a canonical ZIP. Install derives the exact identity and digest,
then rereads the source and requires the same bytes and facts before mutation.
Drafting, checking out and packing ask nothing. Installing and enabling ask one
approval of the package in this space, stating its name, version, purpose, UI and
what it needs; Always covers every later version of it here, and a browser page
at its reserved UI location asks nothing more. Source directories are not
restricted to the private `plugins/` namespace.

A run may also provision a package without any Agent action, by naming an
absolute host path (a source directory or canonical ZIP) in `ContextCreateSpec.plugins`
(CLI: repeatable `--plugin /abs/path`); it is admitted and bound to the explicit Context
before the Context's first inference, so its Skills are already effective and
`skill.activate(name)` needs no prior install.

`pack`, `install`, and `remove` never accept scope.
`workspace.plugins.disable(name)` records a local disablement, including
inherited bindings; it does not release that declaration to inheritance.
`remove(name, version)` removes only an
unbound, unreferenced, non-Built-in Catalog package.

Artifact location is derived as `builtin` or `catalog`. Installing a source
directory or its canonical ZIP produces the same Catalog package and reports
`artifact_location: catalog`; the parser input shape is not package provenance.

`workspace.plugins.install(path)` is the standard Skill installer ingress and accepts the
Skill directory directly. A source directory with a root `SKILL.md` is
normalized into the same canonical package
shape as every other Plugin: `plugin.json` at the root and
`skills/<skill-name>/SKILL.md` beneath it. A standard Skill requires UTF-8 YAML
frontmatter with the Agent Skills `name` and `description` fields; optional
`license`, `compatibility`, `metadata`, and `allowed-tools` fields remain in the
file, while Perdura reads `metadata.when_to_use`. An optional
`metadata.version` supplies the package version; otherwise pack derives a stable
local version from the source bytes. The optional `references/`, `scripts/`, and
`assets/` directories become the discovered Skill's Run-local planes. There is
no separate Skill kind or manifest declaration. The resulting
ZIP uses the same `workspace.plugins.install`, Catalog, binding, version, artifact location,
and removal lifecycle as every other Plugin package.

## Minimal package

```text
my-plugin/
  plugin.json
  dev.perdura/plugin.py
  skills/<skill-name>/SKILL.md
  dashboard/       # only when extensions.dev.perdura.ui declares a built asset
```

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "my-plugin",
  "version": "0.1.0",
  "description": "My plugin",
  "extensions": {
    "dev.perdura": {
      "abi": 1,
      "entrypoint": "dev.perdura/plugin.py:register"
    }
  }
}
```

The top-level `description` is the portable Agent Plugins field: one string,
and what Agents read about the package. The Dashboard text can follow the
reader's language. `extensions.dev.perdura.description` is an optional locale
map of the display description, and each configuration field under
`extensions.dev.perdura.config` gives its `label` and `description` as a plain
string or a locale map:

```json
"dev.perdura": {
  "description": {"en": "Keeps a household ledger.", "zh-CN": "记录家庭开支。"},
  "config": {
    "optional": [
      {"name": "currency", "label": {"en": "Currency", "zh-CN": "币种"}}
    ]
  }
}
```

The Dashboard shows the reader's locale, else `en`, else the first value; a
display description without `en` uses the top-level `description` for English
readers. A locale map is never empty and names each locale once.

IM providers declare profile setup fields with `IMSetupField`. Its `label`,
`helper` and `validation_hint` accept the same `LocalizedText` values. Use
`LocaleText` entries for Python declarations; setup guidance for Agents resolves
English and the Dashboard resolves the reader's language.

Implement `register(ctx: PluginContext) -> None` and declare the narrowest
surface that matches the use case. Plugin dependencies pin an exact `name` and
`version`; Python dependencies declare an installed distribution plus a PEP 440
constraint. The host never installs Python or frontend dependencies during
pack, install, or activation.

The `extensions.dev.perdura.entrypoint` value is the module-and-function locator
inside the immutable Plugin package. Runtime-owned Builtins and portable
Catalog ZIPs are the complete artifact inputs.

## Declaration and execution boundaries

An installed Plugin is trusted Host code. Admission validates package shape,
dependencies and declarations; the validation child is not a security boundary.

`register(ctx)` runs once in the admission child for a package digest. Its
`PluginContext` exposes declaration methods only. Keep registration and every
module it imports limited to names, docs, signatures, Shapes, specs and schemas.
Put SDK imports and live clients in runtime implementation modules. Admission
stores a revisioned declaration document bound to the canonical content digest;
Host startup, Context views, activation, Catalog detail and `man()` read that
document without executing package modules or calling `register` again.

Use `PluginCallableReference(module="factories", attribute="build_provider")` for
a package-local runtime factory. Factories receive `PluginRuntimeContext`, which
supplies runtime capabilities such as secrets, egress and shell runtime. Read
credentials there when the implementation needs them. Initializer values in a
declaration must be JSON data; live objects and callables do not cross in the
stored document.

The one package loader resolves implementations, tools, hooks, kernel operations
and Message behaviors relative to admitted package members. One digest's modules
are shared across every Context and Host in a process. Concurrent first uses join
one load, successful modules publish only when complete, and a failed load can
retry at later demand. Keep Context- and Run-owned mutable state in the objects
factories return and release it through the existing scope methods. Module globals
may contain immutable declarations, but never Context or Run mutable state.

A package may still declare Messages with `message_definitions(scope=...)` and
`message_presentations()`, together with the matching `definitions` entries of its
manifest, and message guides through `ctx.declare_message_guide_surface`. Admission
validates them and stores their payload JSON schemas and callable references; the
Plugin page lists them. The Host writes every Message itself, so it runs no
reducer or presentation of a package. The `visibility` of a presentation, with its
audience, lane and wake, is kept with the declaration and decides nothing: no
Message a package declares is ever sent, so none reaches or wakes an Agent.

A guide runs when the Agent is given a Message of its target as input, such as
`communication.message_posted`, `event.fired`, `event.timer_missed`,
`context.metadata_changed` or `code_run.settled`; validation names every target
that runs. Its lines stand under the input, with the Plugin's name.
It runs at every inference that works on the Message, so it must answer the same
each time. It has one second and 500 characters; one that fails or is late adds
nothing. No other target runs, `plugin.<name>.tool_result` included: validation
warns about it. Return what the Agent should read from the Tool call.

## Skills and ports

A Plugin that contributes Skill guidance puts each Skill under `skills/`; no
manifest Skill list is needed:

```text
skills/review-code/SKILL.md
```

The discovery declaration is derived from the UTF-8 file's `name`,
`description`, and `metadata.when_to_use` fields. The name must match its
directory and follow the Agent Skills grammar. `references/`, `scripts/`, and
`assets/` below a Skill are Run-local planes.

At Agent runtime, `skill.list()` returns every effective Skill, its
`description` and `when_to_use` for task matching, and its ACTIVE or INACTIVE
Run state. `skill.activate(name)` and `skill.deactivate(name)` are the only
Skill state transitions. ACTIVE `SKILL.md` files are rendered in full in the
`[Instructions]` state section. Any additional package members under
`references/`, `scripts/`, or `assets/` are materialized for the Run at
`me.agentdir / "skills/<plugin-name>/<skill-name>/"`, apart from Plugin drafts
under `me.agentdir/plugins/`. They are
resolved by the active Skill and never injected into the Agent workspace.

An App declares `ui.command_app` with a widget and one fixed spawn binding
per port. A packaged script under `commands/` is passed to the declared
command as its last argument. Read the JSON request from stdin and print one
JSON result to stdout. State lives in the using Context's App data directory.
The Dashboard renders the widget and returns a typed problem on refusal.

Trusted Plugins with a Host-facing endpoint use
`ctx.declare_port_surface(PluginPortSurfaceDocument(...))`. Each provider is a
`PluginPortProviderDocument` with a package-local factory reference; the
factory receives `PluginRuntimeContext` and returns the handler on demand.
A UI declares its exact Port grants in `ui.ports`; mutable owner data, secrets,
ids, and runtime databases never belong in the package.

## Boundary map

- `perdura.abi.plugin.manifest.PluginManifest`: portable package contract.
- `perdura.abi.plugin.context.PluginContext`: declaration-only admission ABI.
- `perdura.abi.plugin.context.PluginRuntimeContext`: runtime factory capabilities.
- `perdura.abi.plugin.declaration_document.PluginDeclarationDocument`: stored declarations.
- `perdura.abi.plugin.module_reference.PluginCallableReference`: package-local callable identity.
- `perdura.abi.plugin.surfaces.PluginSurface`: the single Surface taxonomy.
- `perdura.contracts.dashboard.plugins`: Dashboard-only Catalog and binding views.
- `perdura.infra.plugin.package_archive`: deterministic ZIP authority.

`workspace.plugins.list/search/install/install_remote/remove` manage the shared
Plugin Catalog; `workspace.plugins.dev.new/pack/checkout` manage authoring inputs.
`me.packages.install/list/remove` manage Python environment packages.
Read `await me.capabilities()` for effective Plugin bindings,
configuration origins, and each Plugin’s optional `ui` descriptor.
