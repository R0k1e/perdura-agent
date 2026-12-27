# v0.1.4 Plugin Compatibility Fixtures

**Written for `v0.1.4` — NEVER modify these packages.**

This directory holds immutable plugin packages written against the released `v0.1.4` ABI:

- `example_api/`, `example_config/`, `example_filesystem_plane/`, `example_gateway/`,
  `example_hook/`, `example_memory/`, `example_provider/`, `example_skill/`,
  `example_tool/`, `example_ui/`: copied verbatim from `git show v0.1.4:examples/plugins/...`.
- `scaffold_list_app/`: generated verbatim by `v0.1.4`'s `render_plugin_scaffold`
  (`template=PluginAppTemplate.LIST`).
- `v014_extended_abi/`: written against and validated on `v0.1.4` to cover public
  `v0.1.4` ABI surfaces not exercised by the shipped examples: event sources and actions,
  `IMSetupContract` with every field, ports (`PluginPortContext.run_id`,
  `PluginPortBinding.run_id`), tool-result presentation and denial guides, permissions,
  endpoint/setup/shell/show helpers, and `FrozenExecutionRegistrarSource`.
- `probe_run_owned_ops/`: written against and validated on `v0.1.4` to probe all 29
  `RunOwnedOperationPort` methods that worked for a third-party package in `v0.1.4`,
  reached strictly through `require_run_owned_operations(context)`.
- `timer_replacer/`, `timer_command/`: written against and run on `v0.1.4`; each README
  names the method it covers.
- `hooks_by_tool_name/`: written against and run on `v0.1.4`. Its hooks refuse a command, a
  message to the person and a new Agent by the released names and arguments of those calls,
  and record every call they were told of.
- `released_jobs/`, `released_plain_reader/`, `released_readers/`: written against and run on
  `v0.1.4`. Their Tools are awaited and give the Handle of a job. The result is read by the
  shared reader, by a `get` of the class alone, and by a `get` its contract names.
- `released_guides/`: written against and run on `v0.1.4`. Its guide states which fields of the
  Message and of the Agent's view it was given. Two of its five targets are no Messages any
  more and one never enters a model input, so it also shows what the installation says then.
- `released_ledger/`: written against and run on `v0.1.4`. Its operations read a file and the
  facts of their execution through `StepKernelCtx`.
- `released_notebook/`: written against and run on `v0.1.4`. Its Tools use `ISandboxCtx`: they
  copy a value, restore a Handle and read one message by its id.
- `released_types/`: written against and run on `v0.1.4`. Its Tool builds the Channel views, the
  Provider configuration definition and the map of visible Tools, reads their fields and has wrong
  ones refused. No interface of `v0.1.4` gave a package one of them, so that is all it could do.

Every package here must continue to admit, load, and work unchanged on newer Hosts.
