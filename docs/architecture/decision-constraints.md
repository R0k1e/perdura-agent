# Decision constraints

This page is the working set of durable don'ts. Planning loads it before
proposing a change. It is not a how-page and not a topic index of the
decision log. Architecture how-pages remain the authority for how the
current system works.

Each row is a `do_not` and its `because`. A don't is reopened only by an
accepted decision that quotes the row and shows why its `because` no longer
holds; that decision rewrites or removes the row. A row whose reopen
condition is narrower says so in a closing "Reopen when ..." sentence. A row
is added by the decision that creates the rejection, supersession or
non-goal, and that decision's Enforcement names the row. A proposal that
restates a listed don't without such a decision is invalid.

The [contribution workflow](delivery-protocol.md) describes public pull
requests and validation. Maintainers own integration and release decisions.

## Release

| do_not | because |
| --- | --- |
| Publish through PyPI, brew, npm, or another package index outside the declared source-release contract | The public surface is a tracked source checkout and `scripts/install.sh` |
| Require upgrading an Instance from a pre-release build for the first release, or change a published persisted format incompatibly without an explicit migration decision | Pre-release builds have no published compatibility obligation. The first release uses fresh Instances and ships the format of its exported tree. Later incompatible changes need a deliberate migration for installed stores. |
| Restore automated CD, a signing workflow, or workflow-published Release assets | The source-release contract uses reviewed tags and manually published GitHub Release notes |
| Require a signing key for the source-release path | The source-release contract requires no signing key |
| Ship a Developer ID-signed or notarized desktop app | The desktop asset is one unsigned macOS arm64 `.dmg` uploaded by hand |
| Restore the updater feed, endpoints, or install-update controls as a working updater | There are no updater artifacts, no update feed, and no signing key |
| Treat artifact installation or desktop publication as restored by implementation alone | Restoring either needs a new approved decision and a new acceptance plan. Reopen when a new approved decision and its acceptance plan restore one of them. |
| Copy a public-tree privacy rule into the export or another check | The export and gate must evaluate the same privacy rule authority |
| Track a demo under `demos/` | A demo is local, temporary design input; a tracked one outlives its plan and is published |
| Exempt vendored third-party content from the privacy rules by its path, its directory, or a record that does not give its digest | A path or a name does not fix the bytes, so it exempts an edit as readily as the upstream text |

## Waiting and wakes

| do_not | because |
| --- | --- |
| Auto-confirm `request_choice`, `request_choices`, `request_input`, `request_secret`, or `request_approval` | Confirm-at-mint is plain `ConfirmationRequest` under `NON_INTERACTIVE` only |
| Let a runtime notice reopen a completed WorkItem | Completion is the last decision of that work; only its owner's explicit `reopen` reopens it, and new delegated work is a new item |
| Decide or persist which consumer takes an input when it arrives, or outside the one atomic Inbox claim | Arrival can overlap a live awaiting coroutine or a subscription; the claim takes the one consumer in fixed order (awaiting coroutine, matching message subscription, wake table) against current state |

## Execution model

| do_not | because |
| --- | --- |
| Restore the Step, a model turn bound to one block of code, or a second execution path beside Inference and CodeRun | Two mechanisms for every concern left each harder to delete; a CodeRun's `origin` distinguishes model, subscription and Maintenance submissions on one path |
| Restore a Perdura `wait()`, `suspend()`, parking, `HandleNotReady`, `handle.ready` or a `get()` that waits | Code is never interrupted for an unready result; every object with an end is awaited with native asyncio, and cancelling the waiter leaves the work running |
| Give each concurrent CodeRun a private namespace overlay merged at settlement | Mutable objects are shared by reference, so an overlay isolates only rebinding and hides long work's intermediate results; submission reports overlapping top-level writes instead |
| Read raw records on a runtime path (restart, wake, routing, prompt rendering, parent and Dashboard views), or fill a missing snapshot field from them | The snapshot is written in the same transaction as its records; a missing field is a write defect, and raw records are read only by explicit paged queries |
| Wake a model through anything but a typed Inbox input and the one wake table | Several wake checks disagreed about the same fact; one claim gives each fact one consumer |
| Send model text to anyone, or add a text reply path | Outbound messages are sent only from code, so an inference answering several senders has no addressing ambiguity |
| Give a Context a goal that settles, or settle work anywhere but a WorkItem | Instructions describe a continuing Agent and never settle; a WorkItem is the one unit a delegator awaits and a Dashboard receipt reads |
| Write a summary of Agent context in the Runtime | Only the Agent edits its standing context, history, tail and state; raw records stay readable through `me.history` |

## Web

| do_not | because |
| --- | --- |
| Restore cross-provider search cascade or the `failover` field | Search is one selected route: empty `providers` is the model API, or exactly one keyed backend |
| Fall through from a keyed backend failure to the model API | A selected keyed backend is the only route for that search |
| Wrap `httpcore`, or add backoff, as part of search retry | Same-provider retry of `httpx.TimeoutException` and `httpx.HTTPError` uses the bound declared in `plugins/builtin/web/driver.py`, with no sleep |
| Let the Web plugin choose among backends on the Agent's behalf | The operator picks the route; the plugin does not |
| Write a new `providers` patch of length greater than 1 | Length greater than 1 is invalid on a newly written patch |
| Remember a refused search route, or refuse a search without sending its request | One 400 is also what an upstream answers to a single query it will not run; each refused search states its own upstream answer |
| Return `backend`, `fallback_used`, `attempted_backends`, or an answer field from `WebSearchHandle.get()` | The result is the query and its ranked rows on every route; a failed search raises |

| Restore `extract`, `max_chars` or a page-reading parameter on `web.request` that truncates or bounds what the response returns | A length parameter cuts the value before the response is seen, and a script-built or interactive page is read as a person sees it by the browser. An opt-in main-content Markdown extraction that leaves the raw body in place is allowed. Reopen when an accepted decision replaces the opt-in extraction. |
| Return a response body as inline base64, or ask for a second request to fetch it | A value is written whole to the log, to each reading CodeRun's settlement and to every namespace commit; the Host already holds the bytes |
| Resolve a secret reference in a dictionary key, the method, or the scheme, host or port of a URL | The destination is the Network permission's input and the record's identity, so it is text the record can show |
| Give Agent code a stored secret's plaintext, or return an unmasked echo of one | The model can print what the code holds; the Host substitutes at the effect and masks what comes back |

## Right column

| do_not | because |
| --- | --- |
| Render every present panel's full list at once as a stacked column | The column is an index: one panel's content is visible at a time |
| Add a `work_items` right-column panel that remounts the Work Plan | The Work Plan centre view is the one place the plan is read |
| Store column composition in the URL | A shared link addresses what is being looked at, not who is looking |
| Store column composition as a backend setting | Instance scope spans connections; there is no single backend to ask |
| Let the composition preference declare panels | `panels.ts` remains the sole declaration authority |
| Delete an unresolved preference entry as soon as it stops resolving | A panel that returns must return where the reader put it |
| Displace the right column with a detail | One detail is one overlay over the page |

## Process

| do_not | because |
| --- | --- |
| Commit a generated or manually maintained decision topic index | Discovery is `check_doc_links.py query --topic` over the decision files |

## Concurrency and stability

| do_not | because |
| --- | --- |
| Race lazy initialization through independent owners, publish partially constructed objects, or use elapsed wall-clock time to synchronize work | Concurrent first use and delayed scheduling expose incomplete state and missed events; [Concurrency and stability](concurrency-and-stability.md) requires one in-flight owner and explicit handshakes |
| Decide whether a Host is running from a probe with a deadline, or fall back to starting one when an attached Host does not answer | The kernel-held Instance lock is the one ownership fact; under load a timed probe reads a held lock as absent and sends the starter to bind the default port and a lock it can never take |
| Keep a Host serving, or admitting work, after a condition its process cannot recover, or start a replacement process broker inside one Host lifetime | Every later Run fails and only the log says why; the Host records the reason, stops through its ordinary shutdown and ends with the restart status, and `perdura start` starts a new Host |
| Accept a solo-recovered failure as sufficient evidence to stop a member or final review | The retry diagnoses a contention defect without repairing it; every recovered node needs a root cause and either a fix or a handoff to its introducing package |

## Files

| do_not | because |
| --- | --- |
| Restore `TaskPrivateRelativePath` or a private-relative Agent-facing return form | One Agent-facing path form: an absolute path under a declared Task capability, except a memory document whose name is its path inside its store. Reopen when an accepted decision records that path form or replaces it. |
| Generate or rebuild an Agent-authored `index.md` | Host may create a missing ancestor index holding only directory pointers; it never rebuilds or overwrites an Agent-authored body |
| Rewrite an existing index line other than the written document's own row | Host may append a missing ancestor directory pointer; it never writes or rewrites a directory-pointer description |
| Add a display budget or ranking for the Memory Index | A long index is shown by the long-text display rule; `INDEX_DIRECTORY_ROW_LIMIT` is a write-time row-count refusal, not a display ranking |
| Return a Host path from a `wiki` call | Every wiki call returns and takes the document name ending in `.md` |
| Accept a memory name without `.md` | A missing suffix is refused with the name that would have been accepted |
| Resolve a watched directory anywhere but before its registration is recorded | The person approves the directory the Host resolved then; a later resolution or the sandbox's could follow a link to one nobody approved |
| Name the path in `workspace.plugins.install`'s admission requirement | Its owned preparation shares the path, so one call rule would admit the install without the plugin object approval |

## Plugins

| do_not | because |
| --- | --- |
| Keep an executable Plugin package installed solely because a settled Context or execution retains its exact identity pin | Artifact removal follows current Instance/Context bindings and nonterminal execution snapshots; settled history uses the definition-independent raw-history contract |
| Silently unlink a live binding, cancel an execution, or load a substitute package during removal or recovery | Owners release Context bindings and executions settle through their existing lifecycle; execution requires the exact admitted package |
| Resolve App-owned code through the Host Plugin loader or give an App-owned page access beyond its confined frame and declared command ports | An opaque App frame with a network-disabled worker permits authored rendering. The existing bridge reaches only declared ports, and the confined workspace shell is the only executor of commands. Opening an external link requires a genuine click with active user activation. |

## MCP

| do_not | because |
| --- | --- |
| Treat the MCP Handle as implementing MCP `resources`, `prompts`, `sampling`, or `elicitation` | The MCP Handle implements the `tools` capability only. Reopen when a follow-up decision takes up those capabilities. |
| Add `__getattr__` direct per-tool calls on `MCPHandle` | The catalog requires every visible callable to be enumerable at startup |
| Auto-publish MCP media through `file.show` at `.get()` | Shared `AsyncResultMixin.get` has no per-Handle side-effecting override |

## Task environment

| do_not | because |
| --- | --- |
| Clone, copy or link a seed into a Context environment, or preinstall a data-science stack in it | Every sandbox imports one sealed runtime; a Context venv starts empty and holds only what its Agent installed |
| Sweep `instance_task_environments_root` when an execution or Context ends | The sealed runtime is the build authority for every later sandbox of that identity |
| Export an import path to the sealed runtime in a sandbox environment, or leave the published runtime writable to a Task process | The isolated bootstrap already puts the runtime first on its own path, so the export only reaches the processes an Agent starts, where a package manager saw the shared runtime and uninstalled from it for every Context; no sandbox mode, full-access included, may change it |
| Default the Task-environment cache root to the default instance, or to any location outside the selected instance | A default instance's directory is another instance's private space, and sharing across instances does not justify a public location; `PERDURA_TASK_ENVIRONMENT_CACHE_DIR` is the explicit way to share |
| Register environment reclaim as a `PluginKernelOpTaskScope` | Plugins are not the authority for the Task Python environment |
| Forward a Host environment variable to a Task because nothing names it secret | A name does not say whether its value is a secret; a Task receives the declared allowlist and what an operator includes |
| Reclaim the Context Python environment when an execution settles, or evict it from an open Context or without first publishing its install record | A later execution of the Context unpickles values whose classes an earlier execution installed; only a CLOSED Context's venv leaves, behind the record its reopen reinstalls |
| Delete a reclaimed tree in place with `rmtree` on the delivering path | The path stays occupied and the caller waits for bytes nobody reads; a discard renames into the Instance cache and its deletion runs off the path |
| Restore `fork` on `agents.create`, or seed a child namespace from its caller | Each Context owns its namespace and conversation; a child starts empty |

## Sandbox

| do_not | because |
| --- | --- |
| Install a non-zero address-space ceiling on Darwin | Darwin cannot install it; a requested non-zero is zeroed |
| Attach the sandbox construction profile to an interpreter, a user-writable path or system-wide `/usr/bin/bwrap` | Construction privileges belong only to the installed root-owned constructor |
| Refuse a run solely because the OS sandbox is unavailable | The run continues without an OS sandbox. Perdura's own write-scope checks remain, and the permissions page and Home show the preparation steps |
| Publish a bwrap boundary missing a Linux sandbox guarantee | Availability requires the complete launch, home and gateway probes |
| Let a confined sandbox read a protected path unless that leaving is allowed | Protected paths are `~/.ssh`, `~/.aws`, `~/.gnupg`, the system keychains, the instance `_instance` directory, and the files `~/.netrc`, `~/.git-credentials`, `~/.docker/config.json`, `~/.codex/auth.json` and `~/.claude/.credentials.json`. A confined sandbox reads the rest of the home |

## Browser

| do_not | because |
| --- | --- |
| Give browser members a timeout default of the browser's own, or a timeout class per kind | Every browser member takes the one operation timeout (its `timeout=` argument or the Agent's `operation_timeout` setting) and raises `TimeoutError` in Agent code, so the kernel registration and the Playwright timeout cannot disagree |
| Add `headers`, a body, a wrapper key or a field Playwright's `Response` lacks to what a page navigation returns, or answer a dict where Playwright answers `None` | A navigation returns Playwright's own return: the response's `url`, `status`, `status_text` and `ok`, or `None`; headers stay off the surface |
| Pass a screenshot's `path` to Playwright on the Host, or return a screenshot as bytes | The Host would write at an Agent-chosen location with Host authority; the Task's own process writes the file and the call returns its path |

## Failures

| do_not | because |
| --- | --- |
| Infer execution, a message or a settlement from model text without a native call | Model text is recorded only in the Agent's own context; explicit `code` calls alone run code, send messages and authorize effects |

| do_not | because |
| --- | --- |
| Put a dead process's exit status or a timeout's value in a CodeRun failure's signature fields, or teach the classifier to strip it | The failure's category, location and kind are the matched signature; the Agent reads the traceback and the settlement sentence, which no classifier matches |
| Publish part of a failed or interrupted Maintenance inference's standing or history edits | Its edits are staged on a frozen revision and published atomically when the inference ends; a failure keeps the previous revision |
| Length-cut an upstream error inside `upstream_error_text`, mask that text anywhere else, or add a second cut beside the one mailbox gist fold | Masking belongs to `upstream_error_text`; the mailbox gist fold is the single length bound and marks omitted text |
| State a provider's error text in a caller-facing failure message, or add a second caller-facing origin field that can disagree with the typed failure classification | An external caller branches on the classification fields; the message is a public contract, and a second statement is another authority |
| Tell an Agent, in any text it reads, that the Host, runtime or process restarted, or that a Skill must be restored or reactivated after one | A new Run carries every active Skill and recovery states what ran, what did not and what is unknown; an Agent told of a restart treats carried state as lost and repeats work |

## Effect settlement

| do_not | because |
| --- | --- |
| Record an operation known to have started as not dispatched, not started, or cancelled in order to withdraw effect-settlement uncertainty | Withdrawal removes only the Agent-visible uncertainty projection and advice; the recorded outcome stays the truthful unknown terminal |
| Use SMTP or a fallback submission transport for a Microsoft sign-in profile | The sign-in grants Graph mail submission, and switching transports after an uncertain attempt can duplicate the message |

## Tool results

| do_not | because |
| --- | --- |
| Default a tool result's gist to its return value | A default keeps the conflation of the value and the row; every row-minting callable declares `value` or `digest` |
| Keep the value beside the digest, as `item.value` or a second field of the tool-result payload | It is a second persisted plane; the whole value is the name the code bound it to |
| Build or reshape a gist in the renderer or the presentation, keyed by call name or by runtime type | The tool is the only author of its row; the Handle projection is the one rule applied after it |
| Build a cut marker outside `perdura.primitive.text` | One module builds every omission mark the Agent reads, keeping whole-value references consistent |

## Task channels

| do_not | because |
| --- | --- |
| Add a parent Task to its child's operator Channel, or a user to the Channel a parent and its child share | The operator Channel is the one a user reads and answers in, and a user in the shared Channel makes it a second operator Channel |
| Resolve a Task's message to `user` authority, or add a fifth authority value for it | An instruction-shaped message between Agents is the path for rerouting a refusal; `agent` already states what a Task's message may do |
| Ask an Agent to reconcile its open work, or to author a per-job UI, because of a parent Task's message | Each tells the child to act on the message as a request; the task description is the child's only instruction from its parent |
| Accept a send to a Channel whose every other member is an ended Task, or close the Channel when the child ends | The sender would hold a receipt for a message nobody reads; the history is what a parent reads after a child failed |
| State the sender of an `agent` item only in advice beside it, or carry it as a new field of the item's meta | Advice on one item leaves a receipt told apart only by having none; `meta.source` already carries the sender |
| Bind `me.parent` as a Handle that carries interaction methods, or leave it unset for a Task with no parent | No interaction can be answered on a Channel with no user; `None` is how `me` states a member that is not there |

## Context addressing

| do_not | because |
| --- | --- |
| Restore `context.run`, `RunHandle`, or any Agent Python, Public or SDK operation creating, addressing or exposing an execution | A caller addresses a Context or a WorkItem; execution ids never enter the Agent Python API (`me.get` refuses a CodeRun id). The model may see CodeRun ids to cancel or reference its own code, and the Dashboard shows them |
| Give Context creation a task, arguments or a return shape | Creation makes an Agent with instructions; work and its settlement exist only as WorkItems, whose delegator declares `returns` |
| Let the Runtime or a model call name a CodeRun, or rename one afterwards | The model names each CodeRun with the `code` tool's `title` when it submits it; people rename Context titles |
| Put a WorkItem's result on a CodeRun or an inference, or settle a WorkItem because code stopped | One WorkItem may span several CodeRuns; only its owner's `complete` or `cancel` settles it, and a CodeRun's value is shown only to the model |
| Add typed replies, a reply contract or an open-request state machine for ordinary Agent messages | Text/files and the existing Channel reply semantics are the message contract |

## Conversation input

| do_not | because |
| --- | --- |
| Claim only some pending Inbox inputs when an inference starts | An inference claims every pending input atomically, whatever its kind; input that arrives during it waits for the next inference |
| Admit a second automatic inference from the same Channel and input Message | One origin bounds a failing receiver to one automatic admission; previous deliveries do not authorize a retry chain |

## Conversation

| do_not | because |
| --- | --- |
| Key the context sections, their Maintenance revision or their budget crossings by inference or CodeRun | The context belongs to the Context; each inference and CodeRun only appends to its tail |
| Resume, reopen or resettle an ended inference or CodeRun, or retry one by posting a Message or by executing its recorded code again | A settlement is final and its effects are recorded or unknown; a posted Message reads as the person's own words; continuing is a new inference that reads the committed state |
| Order the context tail by timestamp or by inference order | Order is the commit that appended the entry |
| Restore an execution-private directory, or a per-execution subdirectory standing in for one | A retained turn names places every later execution must reach |
| Render a Context title into the prompt, except each Workspace's name in Personal's Workspace directory | A title is a label for people and the Agent reads its instructions and directed messages; the person refers to Workspaces by name, so Personal reads those names to know which Workspace is meant |
| Restore an `[Invocation]` section or a perpetual pending-definition notice | Fixed Context facts belong in Me; actual definition and model changes are deltas, and actual recovery loss has its own section |

## Context budget

| do_not | because |
| --- | --- |
| Answer a provider context overflow on a path of its own, or write a Runtime summary for it | Maintenance is the one context remedy and runs over budget; if the context still exceeds it, rendering omits the oldest tail entries, names their ids and requests Maintenance again, and `me.history` reads every omitted record back |
| Gate over-budget Maintenance on its predicted relief, or give it a ratio, target size or margin | What the Agent keeps is its decision, and such a gate is what left an unbounded window unmaintained |

## Agent instruction

| do_not | because |
| --- | --- |
| Put rare exception recovery into every inference prompt solely because its explanation repeats | Frequency on the standard path decides placement: exceptional recovery belongs to the text that reports the exception, while correct first-call use is visible in instruction, the available module summary or an expanded method description |

## Handles

| do_not | because |
| --- | --- |
| Derive a Handle's state from anything but its Operation record, give a Handle type its own lifecycle field, or keep a Handle directory beside the namespace | One function behind one port resolves every Handle from the Operation record; a per-type field is the stale field again, and the variable observation shows the Handles bound in the namespace |
| Make `await h.state()` wait for a change or read raw records | It reads the current snapshot; waiting is `await h` |
| Ask a driver whether it holds an object by calling into the process, browser or server it drives | It blocks execution admission on something outside the Host; the driver's own table answers in memory |
| Append a Message for a running Operation's progress | Progress is the Operation's current snapshot; a sampled log record is read by nobody, since prompts render from snapshots |

## Validation gate

| do_not | because |
| --- | --- |
| Credit a solo-retry recovery to a node because the retry reported no failure for it | A node the retry skipped, deselected, did not collect or did not reach has no observed pass; only a recorded passed call recovers it |
| Derive Runtime Unix socket addresses from gate scratch, TMPDIR or Instance roots | `infra/runtime/sandbox/temp_root.py` owns one short per-user socket location independently of disposable data paths |

## Static gate

| do_not | because |
| --- | --- |
| Add the kernel line-count gate back | A line count is not a property of a change the gate can attribute, and the splits it forced are not a design |

## CodeRun cancellation and interruption

| do_not | because |
| --- | --- |
| Give a CodeRun an absolute deadline, or every syscall one shared wall-clock ceiling | A CodeRun runs until it settles or is cancelled; each external operation's own timeout raises `TimeoutError` in Agent code, and a CodeRun without progress produces a long-running reminder to the model instead |
| Stop a CodeRun other than by standard asyncio cancellation of the tasks in its own scope, or let it reach another CodeRun's tasks | `CancelledError` lets the code clean up and leaves the process, the namespace and the other CodeRuns intact; only a resource breach after the grace period kills the process |
| Raise a cancellation inside a frame of the runtime, or make it uncatchable | The first unwinds the state the namespace commit reads; `except BaseException` stays legal in Agent code |
| Skip the namespace commit at a CodeRun settlement or before a process is reclaimed | A killed process returns the namespace to its latest commit; without one the values every settled CodeRun wrote are lost |
| Re-run an interrupted CodeRun, re-attach its Handles or cancel its operations | Its committed Operations deliver their results; the settlement states where each coroutine stopped and which outcomes are unknown, and the model decides what follows |
| Release a session from the sandbox, or close a browser page by reference | The Host's drivers are the one authority for what is open; a session adopts pages no Handle named |
| Give a syscall that only reads or commits runtime-owned state, spawns a local process or returns a Handle a wall-clock class ceiling | Host event-loop scheduling under load outlives any short number and stops a correct commit with an unknown outcome; the CodeRun's cancellation bounds such a call |

## Context commands

| do_not | because |
| --- | --- |
| Fault a Context owner for a `ValueError` or `LookupError` raised before its Command appends, or enumerate refusal types in the actor | Nothing was written, so a fault only turns one request into a permanently unavailable workspace; `CommandRefusal` is the one marker and the domain Command pipeline wraps an untyped decision error |

## Permissions

| do_not | because |
| --- | --- |
| Give a reserved Agent Plugin UI navigation an operator credential, anonymous network API access, or a separate frame host | The Host-controlled browser route serves the exact enabled app in process under the owning Context authority, with no network listener. |
| Let a stored rule decide a sandbox leaving, or let the sandbox mode, the approval policy, an always-allow entry, or an all-objects grant authorize an account or counterpart | The sandbox pair decides a leaving, and always-allow is the stored grant for that leaving. An account and a counterpart remain authorization objects: the existing grant of that exact object authorizes it, and revoking the object refuses it |
| Derive a browser call's host from a URL the sandbox sends or reports for a page | The Agent could name an approved host for a page on another one; the Host reads the page it holds |
| Read the sandbox mode, approval policy, or network switch from anywhere but the lineage the Host states, other than a run flag applied on that lineage for that run | The one resolver reads the lineage, so every deciding site reads one answer |
| Copy an Allow once grant into another Context, or carry a workspace grant made after a child's creation into that child, a parent or a sibling | Allow once covers one Operation; a child starts with its parent's workspace grants as they stand at its creation, and a later grant stays on the Context that received it; continuing object grants inherit through lineage and sandbox Always-allow entries through instance policy, without copying either |
| Teach permissions in the static prompt | Canonical cards state the exact requested authority, scope and operator choices. Requestable authority waits when the admitted caller is askable. A subscription-owned or App-owned shell invocation without an askable source uses existing authority and records an uncovered requirement as a refusal; a scheduled command's refusal also raises one card for its subscription, and later firings use the answer. A denial remains binding until an explicit operator action changes it. The Agent never needs to restate buttons or send the person to settings. |

## Event actions

| do_not | because |
| --- | --- |
| Give an Event action its own effect contract | An Event action is Agent code run as a `subscription` CodeRun; the tools it calls keep their effect, authorization, recording and result authority. |

## Scopes

| do_not | because |
| --- | --- |
| Gate a workspace-scope statement write by an Agent other than the workspace Agent with a Tool permission instead of refusing it | A grant matches by selector, not by who calls; who owns a scope is a fact about the caller |
| Put the identity check in a workspace or Instance command, or in a shared use case | The operator's planes submit the same commands and call the same use cases; one dispatch policy is the only caller of the decision |
| Confirm an Instance statement write through anything but its Tool permission | It would be a third way to ask a person and would make a permission bypass stop for something |
| Judge a place write (a directory, a memory store, the Catalog) by the caller's identity | Places keep their own access rule; the ladder governs statements |
| Let any Agent write the sandbox mode, the approval policy, the network switch, or the interaction mode | Each decides what a later check resolves to, so its subject does not write it |
| Hold a workspace's interaction mode in process memory, or re-bind it at recovery from the creation request | A restart turns every non-interactive workspace interactive, and the creation request is not retained state; the mode is the workspace's committed statement |
| Give the interaction mode an Instance default or a per-Agent override | One operator edit would silence every attended workspace, and one Agent of an attended workspace would confirm its own requests |
| Return per-scope layers from a statement read and leave the caller to resolve them | It hands the precedence rule to every caller; a read answers what is in force and names the scope that states each item |
| Recompute the origin of a resolved statement in a second function, or list secret names by arithmetic beside the resolution chain | The scope a read states is the one the resolver used; two functions came to disagree |
| Name the origin of an item no scope states `builtin` or `default` on the Agent surface | It is a fourth scope word in the one place the Agent reads scopes; the origin is None |
| Keep a second list of the settings that exist, with or without a test that it agrees | One declaration is stronger than two lists held equal; every surface projects `SETTINGS_FIELDS` |
| Return a model's endpoint, credential reference or provider arguments from any Agent read | They are operator configuration; the ids are all a Task needs to choose |

## Memory

| do_not | because |
| --- | --- |
| Infer a memory store from a store-relative path, a prefix inside it or which store holds it | Only an absolute Path under a store root, or a write's stated `scope`, names a store; any other inference is a default chosen by content. A write that omits `scope` writes the workspace store, a default chosen by the writer's place, not by content |
| Fill a search hit's `excerpt` with text the query did not match, such as the document's opening | It reads as a match that is not there; a match outside the body is an empty excerpt |
| Put the matched text of a search behind an optional parameter, or add a score or line numbers to a hit | The default is what an Agent meets; rank order states the score's use and each member is one more to keep true |

## Execution evidence

| do_not | because |
| --- | --- |
| Infer who ended execution from its error wording, category or command shape | The producer states `RunFailureClaimOrigin` and canonical failure evidence carries it; wording is not an origin |
| Backfill a missing recorded failure origin by inference | Every candidate value is false for some failures; missing evidence remains unknown |
| Report the consecutive no-progress ceiling as `infra_failure` because of what kept failing, a repeated `SANDBOX_FAILED` CodeRun included | A declared limit that is hit is a limit, whatever kept failing; one limit does not report two codes |

## WorkItem results

| do_not | because |
| --- | --- |
| Record a work result anywhere but WorkItem `complete`, or let the Agent name a result version or prior result | The WorkItem is the only settlement unit. Completion owns the phase and its exact result references, validates the delegator's `returns`, snapshots files by canonical actual path within the Agent's read authority and assigns immutable versions; message attachments carry immutable Resource identities |
| Judge the content of a WorkItem result in the Runtime, such as by refusing filler or placeholder text | The Runtime checks the declared `returns` and the size bound; whether a result is good enough is the delegator's judgment |
| Reopen a cancelled WorkItem | Cancellation is the abandoned or failed end; new work is a new item |

## Media

| do_not | because |
| --- | --- |
| Write a rejected request into litellm's model table for a capability the operator or litellm states | One rejection does not say what it rejected, and the write disables that media for every Task of the process |
| Keep what a provider refused in adapter process memory, in an execution-level map, or anywhere but its recorded completion | A restart would forget what was proven and withdraw valid media; the retained completions already say it |
| Refuse a later `show()` of bytes a provider refused, or let `file.show` read what was refused | Its admission would depend on a second source beside the planner, and a group's members could no longer be told apart |
| Publish a raster media fact the Host has not decoded, or trust a `mime=` raster label without decoding | The signature and the label both answered wrongly; the provider then rejects every request that carries the file |
| List unsupported `show()` types in the Agent-facing contract | The contract lists images, PDFs, and text and does not name unsupported types. An unattachable type returns text with no file content and does not count as a show for a later write |

## Context lifecycle

| do_not | because |
| --- | --- |
| Mirror a child's lifecycle in its parent's Context state so the kernel can refuse `context.closed` | The mirror is a second lifecycle authority across stores that commit independently; the close settlement reads descendants from the Instance directory under the admission hold |
| Delete a Context by age, schedule, close, execution settlement or any path but the explicit operator delete or the person's answer on Personal's card naming the workspace | Normal deletion requires a CLOSED subtree and an explicit decision by the person; explicit damaged-workspace removal requires confirmed quiescence, a verified complete retained backup and complete external-reference safety checks |
| Let a workspace or child Agent operate another workspace or change the instance, or let Personal delete a workspace, change a Plugin at instance scope or write an instance setting without the person's answer on a card naming the change | Workspace and instance operations are Personal's, as the person's; a workspace keeps its own scope, and an exact person-answered object is authorized only by that answer, never by the sandbox mode, ownership or an always-allow entry |
| Add a per-feature cleanup that removes files when a Context closes, other than the venv eviction | Closing removes no other state; cache is reclaimed by the one lease rule, which a released residency triggers |
| Let an Agent close, cancel or pause its own Context, or teach one to close itself | An Agent ends its work by settling its WorkItems; closing an idle child Agent is Perdura's, and code that closes its own Context cancels itself through a side door |
| Close an idle child Agent by a timer or an elapsed-time grace | Closing is evaluated at log advance and Host start from settled facts; [Concurrency and stability](concurrency-and-stability.md) forbids synchronizing on elapsed wall-clock time |
| Infer a Context's layer from its depth or from whether it has a parent | The creator states the layer and the Context records it; a depth rule introduces an implicit dependency |
| Close a child Agent, or reclaim a workspace, while a Context in it holds an open WorkItem | Open Work is unfinished whichever CodeRun wrote it; the idle reminder lists it to its owner instead |
| Close a workspace other than by the person's archive or delete | A workspace persists; idleness reclaims only its resident process |
| Rewrite any committed Message in place other than a deleted Context's provisioning Message, or add a general Message update or redaction API | Message rows are immutable evidence; the delete's DELETED commit is the one declared exception |

## Test selection

| do_not | because |
| --- | --- |
| Treat reach through shared Host or test composition as evidence that a test exercises a Dashboard contract or read model | The shared wiring loads the Dashboard for unrelated runtime tests. Reach from Dashboard contracts and their direct application readers stops at that wiring. |
| Select member integration families through a separate source-prefix registry, or run complete integration on unit fallback | Matching family impacts take precedence; a unit fallback states only uncertainty about unit reach. Reopen with an accepted decision replacing declared family selection. |
| Let import dependence clear requires_final | Reachability does not establish asserted behavior; completeness remains declared. Reopen with an accepted decision replacing the completeness contract. |
| Store or cache the import dependence graph | A graph is derived from the judged tree; stored graphs can outlive that tree. Reopen with measured build cost a member cannot pay. |
| Narrow with an execution map other than one a complete passing unit partition observed on its own clean commit, or without the diff from that commit | A map says what each test executed in that tree only; the diff from it is what can make a test behave differently |
| Select member integration files by a line record other than one a complete integration partition observed on its own clean commit, with its unfinished files opaque, or without mapping the member's lines through the diff from that commit | A record says which lines each test file executed in that tree only; an unmapped line names no test that runs it |
| Load a test recorder from product or sandbox code, or forward a test-only variable into the sandbox, to record execution | Recording would become a product path that exists only for tests; modules the sandbox can load follow imports instead |
| Let a bare file name or a one-part directory name own a file in a source root outside the declared Python source paths | No package holds the file, so a bare name only coincides with it; a reader spells a path to it |
