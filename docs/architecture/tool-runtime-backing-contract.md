# Tool provider backing contract

Every visible tool or handle method has exactly one provider declared on the
same plugin surface as its callable specification.

A declared Handle-producing attribute is a pure synchronous property, not a
callable or provider operation. Its target participates in the one catalog
closure and selected snapshot; registration checks its property descriptor.

The Host validates at startup that:

- every visible callable resolves to one provider;
- no provider claims an undeclared callable;
- operation names are unique;
- provider configuration is frozen and closed;
- install and uninstall ownership follows the plugin package owner.

Providers expose exact typed operations to the VFS dispatcher. They do not form
a second plugin lifecycle, prompt-section, or Message visibility registry.
Dynamic plugins use the same declaration and validation path as built-ins.

The `mcp` provider has one internal `ExternalToolSession` Protocol. The native
MCP SDK session and the Codex App Server adapter both implement initialize,
dynamic tool listing, and tool calling behind that seam; the MCP worker owns the
queue, async result, close, and failure lifecycle once. A Codex App therefore
does not register its discovered tools as Perdura ToolDefinitions. Its live Codex
schema is projected through `MCPHandle.list`, and every invocation remains the
same recorded `mcp.call` provider operation.

A visible invocation reports its own outcome. When the invocation ends the
runtime raises one syscall carrying what the callable returned, or the failure
it raised, and only that syscall emits the invocation's control-plane Message —
so the number of Messages an Agent sees is the number of calls it made, not the
number of syscalls their bodies happened to raise. A provider's own syscall
results remain internal execution facts recorded through `OperationRecord`.

Every Agent-visible plane is one the tool authored. The return value is what
the Agent's code receives; the gist is what the control-plane Message carries
when `result_emission` is `EMIT`, what the tool wrote to help the Agent use
that result. A callable declares its gist form: one that declares `digest`
names the two through `ToolCallOutcome`, and one that declares `value` has
declared its plain result to be both. `ToolCallOutcome` still accepts a
`receipt_payload`, so a Plugin built for 0.1.4 or earlier keeps working, and
ignores it. Each is projected once, at the invocation boundary, and a
Handle answers with its own projection wherever it appears inside one.
Host readiness projections and Handle-valued syscall reply transfers resolve
classes from the admitted execution's selected Context Plugin registry. The same
`HandleClassRegistry` is passed through the Agent projection factory and the
transient sandbox launch configuration. An undeclared type is refused; another
Context's registry or a process-global import does not supply a missing class.
The sandbox subprocess installs admitted tool metadata and Handle declarations
at bootstrap and retains its residency-local registry for Python execution and
restoration. Module inventory reads metadata; invocation resolves a tool once
per sandbox, preserving the declared sync/async convention. A restored Handle
resolves its exact admitted class on demand.
`SUPPRESS` omits only the visible tool-result notice. No projection step adds
to or reconciles the return value and the gist afterwards.

What a callable returns is therefore what the Agent reads of its own effect. A
callable that changes something returns the state it left as a plain dict --
never `None` -- and `HandleSpec` and `ToolSpec` refuse to be built otherwise.
The exemptions are an `OBSERVE` callable and a Tool declaring `SUPPRESS`;
the browser callables are deferred by name in one list that
refuses an entry that no longer needs it.
A page navigation returns what Playwright's navigation returns, a plain dict of
the response's facts or `None`.

A synchronous visible callable must declare `PURE_CONSTRUCTOR`. Reporting an
outcome is an await, so a callable that is not a coroutine can only be one that
performs nothing and therefore has no outcome to report.

Visible invocation bookkeeping remains runtime-owned rather than a provider
capability. `ISandboxCtx` exposes one `work_scope(item_id)` context manager for
the existing WorkItem Handle scope; providers do not push/pop Tool frames or
record invocation rows. The runtime captures the immutable invocation identity,
parent, and WorkItem snapshot and passes only the provider's typed syscall
arguments across the ABI.

The operations the Host carries out itself (Work, events, interactions,
Channels, Plugins, Skills and reads of recorded code and results) are declared
through `HostOperationProvider` and prepared by one method,
`RunOwnedOperationPort.prepare_host_operation`. It matches the recorded call
before the owner of the operation prepares it.

Every Locator member that is not a chain step, whether reached from a page or a
nested locator, is backed by one Browser driver operation,
`browser.locator.<member>`, registered from the generated Locator surface.
`workspace.plugins.list()` is backed by the native Plugin operation provider and
reads the shared Instance Catalog. Effective Context application descriptors
and reserved browser URLs come from `ContextCapabilitiesQuery`,
`project_context_applications` and the Host Plugin UI resolver; admission into
the Catalog does not enable a Context binding. There is no alternate provider
registry or exposed Playwright target. The Catalog namespace is `workspace.plugins`.

Browser input methods use generated device families resolved on the authorized
page, with the existing page lock, write permission and operation report. A
property read records no invocation. Device commands without native timeout use
the Agent's operation timeout; uncertain completion closes only the owning page
before returning control and records an unknown outcome. No action is replayed.

The durable browser waits are the same Handle-backed Operation path as every
other asynchronous Handle: `page.wait_for_event()`, `page.wait_for_url()`,
`page.wait_for_load_state()`, `page.wait_for_function()`, `locator.wait_for()`
and `locator.wait_for_function()` each submit one `RunOwnedOperationPort`
operation and return a `BrowserWaitHandle`. The Host owns the Playwright wait
task, the Operation's settlement is the one completion fact, and
`await` on the `BrowserWaitHandle` reads `operation.result.read`. A pending wait never
occupies the ordinary page operation lock, so a later browser call can cause
the event, DOM state, or condition. A wait with no named `timeout` uses the installed Playwright default recorded
by the surface generator. Explicit no-limit waits end when the condition
holds, the page or browser closes, or the owning Context is released,
through the same cleanup brackets. A named `timeout` is Playwright's
milliseconds and becomes the Operation's deadline in seconds; `timeout=0`, as
in Playwright, is no limit. Leaving an `await` on the Handle early, by
`asyncio.timeout` or cancellation, stops only that wait; the browser wait
continues until it ends or `await handle.cancel()` stops it. No callback, live Playwright object, browser wait store, or second completion
authority is added.
