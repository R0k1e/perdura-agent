# Context lifecycle and data plane

Agent context is a disposable projection of canonical Messages, immutable
runtime declarations, the Context's Code History state and current namespace observation. It is not a persistence tier.

Agent-visible knowledge has three lifetimes and no fourth channel:

1. Current window: mailbox items, `man()` results, and stdout. They may
   fall out of the window; re-call `man()` or `me.context.search`.
2. Longer than the window, kept current by the state segment or the front:
   public Python names in `[Variables]`, the declared AGENTS.md entries and
   activated Skills in `[Instructions]` (full on Step 0 and after a jump,
   an added, changed or removed entry between), and the
   static `[Capabilities]` name list.
3. Longer than the window, on demand: `me.context.search` (planes `code`, `mailbox`,
   and `observation` -- the last recovers an evicted turn's observation body
   from its Step's own prompt record), `wiki.search`, and `man()` again.

The one runtime-owned base instruction identifies the process as a persistent
stateful Perdura Agent and makes reconciliation of authoritative live state the
highest-priority invariant before the next transition. Prompt prose, reasoning,
rendered mailbox text, and stdout are observations rather than cross-Step state;
state that can affect a later action must be promoted into the typed namespace,
Work, Handle, file, reducer, or mailbox authorities described below.

That shared instruction contains only behavior that is valid for every Task.
It tells the Agent to shape unstructured observations with current-Step Python
into bounded semantic namespace state with exact evidence locators, to admit a
reusable Function only after representative and boundary validation, and to
validate call contracts, returned structures, semantic effects, and reports in
that order. Long-running isolated programs use `shell.spawn(...)`;
ordinary parsing, filtering, and bounding does not require a spawned program.

The Context owns one creation signature of Python arguments and an optional
return shape, plus a goal the operator may revise. `me.context.args` and
`me.context.returns` expose that signature. The return shape is rendered once,
in `[Me]`, as the text computed from the contract at creation in the
type vocabulary of `[Capabilities]` signatures; a public-API Context declares
any JSON value except `None`, and a bare-return
refusal names the same text. A typed goal return completes the
current outcome; a new actionable message or operator goal revision makes any
settled outcome pending again. Suspension, pause and cancellation do not complete
a pending goal. Text/files
reply through Channel Handles. A Context with no return shape explicitly completes its goal
without a function value and remains available to later messages. The ordinary
personal Context follows the same rules as a child. Execution-specific behavior
is its frozen driver and wake provenance, not another args or return contract.

The Personal Context's goal states its entry-point role: small bounded requests
are handled through delivery; distinct goals needing continuing state, future
actions or independent project coordination open through workspace.open. Output
format does not determine ownership. Personal alone has workspace.open/list. Workspace
Agents and their children use agents.create, while `subagents_enabled` is true,
with optional args, returns and
files; children share the caller workspace and start independent conversations
and empty namespaces. Agents retain Handles rather than selecting identities.
The workspace.open or agents.create Operation that created a Context stays
executing after its Step ends and settles only when the created Context commits
a goal outcome; a continuing workspace may never commit one. No recovery or
maintenance path waits on that Operation.

One availability condition on each callable governs catalog membership and
call admission. `subagents_enabled` additionally omits the `agents.create`
entrance and its creation teaching from the admitted catalog, manuals and
capabilities block when false, including a later admission whose retained
front still taught it; it does not change that admission condition, and
AgentHandle management stays. Personal has no agents.create, browser automation, persistent
shell sessions or events module: subscriptions belong to workspaces and their
children, and Personal opens a workspace for anything to keep doing beyond the
current exchange, including reminders, recurring briefs and watches. It
retains web search/read, Python, own files, memory and replies. Workspace and child Agents have no workspace.open/list. The generic Handle state is frozen at each Step and refreshed at the
next Step; state() performs no authority I/O. Its declared projection includes
goal, status, plan, active subscriptions with next fire and latest result. The
latest result is the newest completion version across WorkItems. A WorkItem
Handle states its latest result with version, title, files and completion time.

A subscription belongs to its Context. Under the deferred-action contract, a
timer Spawn invocation keeps its own Operation lifetime and uses the workspace's
current authority. The invocation creates no Run or Step. A delivered outcome
uses the ordinary Mailbox and conversation admission rules. Ending a Context
ends its active subscriptions and their resource leases.

Settings, Plugin management and secret bindings are grouped in the workspace
module and implicitly target the caller space. A result is recorded only by a
WorkItemHandle completion. Each version belongs to one existing item and later versions
retain that ownership; me.goal is plain goal text, with no root WorkItem. Personal and workspace Agents may configure execution settings,
enable/configure/disable Plugins and list/store secrets. Children read settings
and list/use opaque secret references. All roles may submit results. Existing
operator security-field restrictions and resource authorization remain in force.

An exact MessageDefinition controls whether a Message family can enter Agent
context. If `transform` is absent, the Message is internal. If present, the
registered transform consumes one canonical Message directly:

1. `project` applies visibility, redaction, media, and handle rules and emits
   data only.
2. The common pipeline attaches canonical meta (including one timezone-aware
   `at` conversion) and then asks the owner for ordered next-action guidance.
   Unresolved or terminal facts have an empty guide.

The visible `meta.message_id` is the canonical Message identity and visible
`data` is one object. There is no grouping stage, plural source identity, or
indexed payload representation.

For each admitted Step of a state-projecting presentation,
`kernel/run/directive_builder.py` uses the execution's projection binding to
recall memory for each visible Message. The ordinary transcript, which
`minus_pi` resolves, does not insert those implicit hits. A result the model
asks for still arrives as that call's observation.
`MemoryRuntimes.binding(run)` authorizes the Context's own store, its workspace
root's store and explicitly authorized target Context stores. Personal and
sibling-workspace memory require source grants. `recall_visible_messages_memory` ranks those runtimes together
under the configured `MemoryRecallPolicy`, retaining each hit's owner, path,
excerpt, score and status markers. The policy is supplied by composition, not
a kernel constant. Recall is per-message, separate from the Memory Index state
section. Recorded decisions remain immutable; interrupted Steps are failed
rather than re-executed.

The Agent Provider conversation is the closed `AgentProviderMessage` contract.
It contains only `system`, `user`, and `assistant` role/content pairs. `content`
is plain text for a turn whose mailbox carries no media; when it does,
`content` is an ordered tuple of content blocks walking mailbox order —
`[text for item][media_ref for that item if any]`, with a leading text block
before the first media_ref so prompt-cache extraction still reads the
definition prefix. There is no Prompt
entry kind, semantic kind, control scope, or synthetic tool row.

The Data Plane travels in two segments, and each section states which one it
belongs to as its own `placement`. The criterion is whether the section's body
changes with the Step: `Me` and `Code History` are definition sections;
`Instructions`, `Memory Index`, `Handles`,
`Functions` and `Variables` are state sections. `Instructions` is a state section because a
Skill activated or an AGENTS.md entry contributed on one Step must be readable
on the next, and the definition segment does not change between jumps. A declared surface's contribution is a
definition section unless its own declaration says `state`, which is how the
host's memory index declaration reach the state segment without a
host-side branch. Recorded sections state their placement within the current
prompt contract.

For the first visible turn, the renderer emits static instructions followed by
one user message containing both segments and the Step 0 mailbox, in that one
order. For later retained turns, each previous Step contributes its exact
mailbox user content and, when inference succeeded, its exact complete Provider
assistant generation. A state-projecting presentation emits a retained turn's
recorded state text verbatim and never re-renders it, so a snapshot whose
turns were written under an earlier prompt contract replays the bytes that
were sent. An ordinary transcript replays that recorded text when the turn's
own presentation is ordinary. A turn recorded under the state-projecting
presentation, including one that does not state a presentation, is withheld
as a whole. Current goal, API, activated Skill, and required model and
invocation facts come from this Step's typed inputs. A definition-change
notice is built from the typed sections that presentation already admits.
The stored record itself stays intact. That includes a turn's
observation body: it is rendered in full when its Step's result first reaches
the Agent and is never folded or replaced while the turn is retained, whatever
its size, so any two requests with no jump between them differ only by what the
later one appends.
The current Step contributes
exactly one new mailbox user message. When the retention window moves, the
definition segment is merged into the oldest retained mailbox user message and
the state segment into the current one.

The system message and the definition segment are themselves frozen at the
floor's last advance: the oldest retained turn -- the turn at the
current floor, the same physical Step across an entire cycle -- carries its
own recorded front (`AgentGenerationTurn.definition`), and `render_agent_
prompt` reuses it verbatim in place of rebuilding it from live contributions,
Plugin and mount state whenever a retained turn carries one. An ordinary
transcript replaces that front when its recorded presentation is
state-projecting, including a record that does not state one. A front
recorded as an ordinary transcript stays frozen. A contribution
minted, or a Plugin or mount change that lands mid-cycle therefore changes
neither the system message nor the definition segment until the next floor
advance rebuilds them from what is then live. A Skill activated or an
AGENTS.md entry contributed mid-cycle is not among these, because
`Instructions` is not part of the front: it is delivered by the state segment
(below) on the next Step. The Agent learns of a front change no later than the
Step after the one it landed on: on a Step that reuses the front, `render_agent_prompt` also runs
the same two pure functions (`build_data_plane_sections`, `render_static_
prompt`) against live state, purely for comparison, and if either differs
from the retained recording it renders the actual changed capabilities and
section content as state deltas. Goal and Code History changes are distinct
from capability changes. Comparing these complete live facts with the previous
Step's complete state suppresses repeated notices. Instructions already travel
as state. Once the full-state anchor leaves the window, the front is rebuilt
from the current Me, history and capability facts even when some turns survive.

A retained turn carries its own Step's exact state segment -- its rendered
text, its namespace observation, its complete state sections, and its form --
whatever that form was: between two jumps no already-sent message is ever
rewritten, so Step N's complete Provider message list is a byte prefix of Step
N+1's (`AgentGenerationTurn.state`).
This per-Step filling is context-free, independent of window membership or of
any other Step; whether a retained turn's own segment is actually shown in a
given Step's own snapshot is a separate, window-aware decision `render_agent_
prompt` makes fresh on every admission: it scans this Step's window-filtered
candidate turns for the anchor -- the newest one whose own form is FULL, never
inferred from a segment merely being present -- and clears every turn's
segment before the anchor, or every turn when none is found, for that Step's
own snapshot only. A jump makes every survivor clear, because the turn that
carried the old anchor leaves the window with it; a full state landing
mid-cycle with no jump becomes the new anchor from the next admission on, by
the same one rule.

A state-projecting state segment has one of two forms: FULL renders every
state section exactly as before. CHANGES renders only the Functions, Handles
and Variables rows and other state sections that differ from the Step
immediately before this one in the retained sequence -- never an index of
every current public name, and never a cumulative diff against the anchor.
An ordinary transcript withholds Variables, Functions, Handles, subscriptions,
the Memory Index, Code History, the name index, unknown state contributions,
the restored-name inventory, and the change notices of those directories. It
keeps the goal, instructions, mailbox, observations, explicit results,
definition and capability changes, and the ready, wait, permission, and
interruption facts the execution contract already requires. Namespace recovery
still states which Step supplied the values in use, what that restore did not
keep, and which effect is uncertain.
Namespace change detection compares two namespace observations.
A Handle's observation is what the sandbox reported with its capability
states replaced by its authority's answer and, for a Handle that names an
Operation, that Operation's recorded facts; so a Handle whose Operation runs
is restated in each Step whose whole-second elapsed time moved, a settlement
and a read are each restated once, and a flat container of Handles is
restated when the count of its elements per status moved.
Each Memory Index section is restated whole
(an overflow count row by its directory), each emitting only added, changed,
and removed rows; `Instructions` diffs by
entry -- a declared AGENTS.md entry by its source name, a Skill by its name --
rendering an added or changed entry in full and a removed one as its name marked
removed, and leads the segment in both forms, so a Skill activated on Step N is
one added entry in Step N+1's segment whose header is marked `# now active`,
stays verbatim in that retained turn, and
is part of the full `Instructions` at the next jump
(`agent_prompt_instruction_entries`); a retained CHANGES turn
carries the complete current sections independently of what its own segment
rendered, so a row unchanged since the last full statement never reappears
merely because an intermediate Step omitted it
(`agent_prompt_state_form.build_current_state`). A Memory Index row, in Full
and in Changes, is carried exactly as the store rendered it -- title, path,
description, a body preview, tags and markers, never a concept body -- so a
change to any of those, a marker included, is a changed row. The heading
states the form and carries no other text and names no base Step, because a
change form is always relative to the Step immediately before it:
`[State @ Step N]` for FULL, `[State Changes @ Step N]` for CHANGES. The
renderer selects FULL when no retained turn's own form is FULL (`NO_ANCHOR`,
which includes Step 0 and a jump that evicted the anchor).
A Changes rendering that would be longer than Full does not force Full
(`CHANGES_NOT_SHORTER` is not a live selection). A projecting Step that changed nothing
still renders its heading, with no section body, so the chain stays unbroken
and "the previous Step" is never ambiguous. An ordinary transcript sends the
admitted sections with no `[State @ Step N]` or `[State Changes @ Step N]`
wrapper, and an empty ordinary change sends no state text. In a state-projecting
presentation the static instruction states once, in one place, that current
state is the most recent full statement amended by every change segment after
it, in order, and that a name absent from all of them is unchanged since the
last full statement. That reading rule is the projecting presentation. The
ordinary transcript does not publish the directory the rule reads.

Ambient Channel history is not Provider conversation history. In particular,
an externally imported transcript stays in the canonical communication log and
does not enter a prompt snapshot, retained Provider turn, Data Plane section,
Variable, memory concept, or reply chain. An Agent can inspect it only by using
the bound Channel capability; `messages(limit, cursor)` delegates to the same
cursor-paged Channel query used by Public and Dashboard projections. The
resulting operation output may then inform a later Provider turn through the
normal recorded-operation path.

The system message contains one bounded Capabilities catalog: every effective
callable module, Handle type and top-level primitive. It carries no state marker
on any of them: a name it lists is callable now. It names no Skill and no MCP
server, so a change to either never changes the front. Skills and MCP servers are
listed once, in the Task's opening message, and again on demand by `skill.list()`
and `mcp.list()`; a Skill's activation is visible in whether its text is present
in Instructions, which the static instruction states once.
The catalog contains no callable signatures, Skill bodies, MCP methods, or
discovery recipes; `man(target)` remains the detail boundary.

The Data Plane has one runtime-owned ordered projection. A state-projecting
presentation places definition sections before state sections: Me, Code History
when present, then Instructions when present, Memory Index when present, and
Handles, Functions and Variables as three top-level sections in that order.
The ordinary transcript keeps Me, Instructions, the compacted-transcript
section, other normative definition contributions, goal and definition
changes, and required invocation and recovery feedback. It omits Code
History, the Memory Index, Handles, Functions, Variables, and any other
state contribution.
Each declared AGENTS.md file precedes each
activated Skill body inside Instructions, and each entry is introduced by one
comment naming its source; Memory Index remains a declared contribution in
its registration order. A failed Plugin activation is not a resident section:
it reaches the Agent as the mailbox fact that already exists, whose
projection states the Plugin, its scope, and its recorded diagnostic. Every
runtime-owned section body is current state; a standing rule about how to use
that state is stated once, in the static instructions, rather than repeated
inside the section. The judgement that decides which is which:
text byte-identical on every Step is a rule, text whose value varies is
state, and every rendered line is a Python assignment or call form, a `#`
comment, or verbatim text introduced by one comment naming its source. Section membership is discovered from the recorded section
tuple; plugin declarations may add a section without a frontend enum. Namespace
recovery is the prompt section built from `AgentDataPlaneNamespaceRecovery`.
An ordinary transcript omits the restored-name inventory and keeps the Step,
interruption, environment and handle facts. The admitted execution includes the effective user
timezone resolved from Instance defaults and Context declarations. No reply
language is stated: an Agent answers in the person's language. The Step directive samples this policy once and
passes it to both the Data Plane and prompt renderers, so the two surfaces
cannot drift. The effective
`runtime.step_execution.runtime_operation_timeout_seconds` that bounds one
inline Step compute budget is not a Data Plane section: because it is
restart-required configuration constant for the process lifetime, disclosing
it on every Step repeats process-constant prompt content. It is instead one read-only field on `ExecutionSettings`
(`code_program_timeout_seconds`), read from the same effective bootstrap
configuration the enforcing port is built from, so disclosure still never
becomes a second authority for a budget. How long one *syscall* may run has no
companion field; it is
`min(the operation's declared ceiling class, what the Step has left minus a
reserve)`, computed by `perdura.abi.execution.syscall_budget.SyscallBudget`
from the Step deadline alone. Long-running
isolated programs use `shell.spawn(...)`. `workspace.settings.read()` surfaces the remaining field to the Agent on
demand, alongside `sandbox`, which already has the identical
readable-not-patchable shape; neither field has a member in
`ExecutionContextSettingsPatch`, because only the operator-owned configuration
may change them.
The Me section states the Context's goal and signature, paths and permitted
settings; it carries neither a title nor an execution Handle. `me.started_at`
is the timezone-aware start of current execution, readable without a prompt
line. Input provenance stays in Mailbox items; goal, model and capability
changes appear once as state deltas. Recovery loss has its own Namespace
Recovery section with Step coordinates. Names and Context titles
never enter the prompt. A retained grant or Handle confers no authority on the
new execution: admission freezes current policy and binding rechecks it.
Recorded argument excerpts are evidence, not a second live argument store.
Plugin tools do not inject sections directly. Work remains canonical Context
state discoverable through `work`. Handles, functions and variables come from
the typed sandbox namespace observation. Persisted prompt snapshots are admitted
through their declared format owner, with no extra declaration scope.

Prompt-cache identity is a Kernel projection, not a provider heuristic.
`agent_prompt_cache_prefix` walks the definition segment -- the sections the
first user message actually carries -- and projects three boundaries. The
routing prefix cuts immediately before Code History or the first live
namespace section and hashes
the exact system message and leading first-user text with a canonical UTF-8
JSON representation; `derive_prompt_cache_key`, the sole Provider-cache-key
authority (`perdura-abi/plugin/provider.py`), derives the opaque routing key from
that fingerprint and the API model alone. Because the live namespace sections,
Instructions and the Memory Index are state sections outside
that message, the prefix is the system message plus `[Me]`: a
Skill activation and a memory write change the rendered prompt
and leave the routing fingerprint identical. The extended boundary is a
second, later boundary that ends immediately after the Code History section
when one is present, and is absent when the Task has run no code. The
retained-tail boundary is a third: it ends at the last
retained turn's final Provider message -- the assistant completion when one
was recorded, otherwise the turn's user message -- immediately before the
current user message, and is absent when the snapshot has no retained turn.
Each of the two later boundaries carries its own message index, character
offset and fingerprint and, like the extended boundary, never contributes to
the derived key. Code History changes only by appending an entry, apart from a
Compression Step replacing its compactable prefix. `PromptCacheDirective`
carries all three boundaries. `apply_anthropic_prompt_cache_directive`
(`perdura-abi/plugin/provider.py`) is the one realization of every boundary an
Anthropic Messages route asks for: it takes the caller's own declared
`realize` set of boundary kinds, holds no provider-name branch of its own, and
marks exactly the boundaries the directive actually carries as `cache_control`,
verifying each realized boundary's fingerprint against the exact messages and
never moving a boundary to fit. The same function can also mark the last
block before the latest assistant message; that marker is positional, not a
Kernel boundary, and is placed last into the budget the boundaries leave.
LiteLLM's `anthropic` path declares routing and that positional marker as an
explicit capability. The Claude Code route declares all three boundaries --
routing, extended, and retained-tail -- and the positional marker, but only
once its own live cache proof is recorded; without that proof it sends none. A snapshot missing recorded
boundaries reports cache-boundary policy as unavailable. Dashboard character
geometry draws all three boundaries from the same projection; it never infers
one from token ratios.
The Kernel's Provider messages remain one exact user text authority. The Codex
subscription adapter may realize the routing boundary as two consecutive user
input messages at transport time; their concatenated text is byte-identical to
the recorded message and the segmentation is not persisted or shown in Full
Context.

The host declares one `Memory Index` state section through the configured
Context memory provider. Own, workspace-root and explicitly authorized shared Context stores
retain their owner identity; there is no fixed Job/Instance pair of stores or
an implicit grant to every ancestor's memory. `MemoryRuntimes` and the native
Context filesystem projection supply the actual authorized roots.

Each section is the text of that store's root `index.md` as the file is,
followed by the facts of what the indexes miss: an unlinked document or
subdirectory, a directory that holds documents and no `index.md`, a dead
index link, and an unreadable markdown file with its reason.
The CHANGES form restates a section whole when its text changed. A long
section is shown by the long-text display rule; there is no budget, ranking,
or tag block. A cut root index names `whole at index.md`. A cut display does
not count as the file having been shown. A recalled hit is rendered
`scope=<word> path=<name>`.

Each Step records exact input membership in `step.started.inbox_message_ids`.
The matching `model.infer` operation records one immutable
`AgentPromptSnapshot` with the exact Provider messages, structured Capabilities,
Data Plane sections, current inbox ids, retained Step ids, and the immutable
effective `TimezonePolicy` used for that prompt. The one mailbox
renderer uses that recorded policy for both the flattened Provider prompt and
the structured Dashboard mailbox; it never reads current settings or browser
timezone to reinterpret history. A null user timezone resolves through the
Backend host timezone at the ABI temporal boundary. Dashboard, diagnostics,
and Data/Control search read that snapshot without reconstructing current
state. Historical inference without a snapshot returns typed
`agent_prompt_snapshot_not_recorded` unavailability.

The same snapshot's `current_visible_messages` tuple is the sole exact
recording behind historical `me.mailbox[step]` reads. Runtime preparation binds
the current Step from current `AgentContext.visible_messages` and prior Steps
only from their committed decision snapshots, using the existing mailbox
Handle reconstruction. Historical indexing is therefore stable even when the
current Step number advances. A recorded empty tuple remains an empty mailbox
slice; a missing required recording raises
`MailboxSnapshotMissingError`. This is a transient runtime view: no second
snapshot, current-mailbox fallback, Message reduction, Transform recomputation,
or historical Python execution exists.

Dashboard historical Mailbox items project each recorded
`AgentVisibleMessage` directly, preserving its metadata, payload, guide,
memory, media, order, and source identities. Only `display_at` is derived,
using the snapshot's recorded `TimezonePolicy`. A recorded empty
tuple is an available empty Mailbox; an absent structured tuple is explicitly
unavailable and never falls back to flattened Provider prompt text. The
canonical admitted Wake ids remain available to Task Overview; Step Detail
does not project a second Wake presentation or a derived notability tier.

Runtime preparation stores no second mailbox inside `runtime_context`; it binds
private MessageId-keyed capability records from canonical communication state.
Partition payloads advance with the containing store root through its registered
adjacent steps. Message payloads use MessageDefinition's shared migration chain;
neither path rewrites immutable Message history.

The Dashboard's Data Plane hierarchy is a disposable presentation tree over
the recorded Capabilities, section order, and structured snapshot companions.
Code History is
one such companion: the Dashboard projects `DashboardAssemblyFacts.code_history`
as one row per recorded entry — Step identity, outcome, intent when one was
recorded, and, for a failed entry, its failure reason and executed boundary —
rather than re-rendering the section's flattened prompt text. Its disclosure
state, depth, and guides are not persisted, replayed, or used as a second Data
Plane authority. This runtime-assembled Data Plane, and everything this
document states about it, is unchanged by where its human-facing surface is
mounted; that surface is a Workbench presentation concern, described in
[Context work review](context-work-review.md).

Provider completion and execution are independent facts. A succeeded
`model.infer` records one complete `ModelCompletion` even if deterministic
Python extraction later fails. Canonical code, execution result, and visible
`ToolCallRecord` values live in the Step execution record. Durable operation
outcomes remain in Operation state. A failed terminal emits one ordinary
`step.failed` mailbox Message containing its error and any available execution
result; the next Step consumes that Message exactly once.

`CodeHistoryState` is the sole bounded prompt-history authority. When a
code-bearing completed or failed Step leaves the retained conversation window,
one immutable entry is appended, carrying its Step identity, terminal outcome,
canonical code, the intent summary recorded from that Step's completion when
one exists, and, for a failed Step, its error summary and how many of its
lines ran before the raise. No per-entry tool-call list is retained;
`StepExecutionRecord.tool_calls` remains the sole authority for what a Step
called. No-code failures and Compression Steps are excluded. The section renders as
comment line plus canonical code for the whole Task, with one comment line per
Step and no XML wrapper or Markdown fence; the
intent summary, which may span lines, is escaped to one line and bounded on
that comment line. Appending one entry is a true append: the
rendering through any earlier Step remains a byte-identical prefix of the
later rendering for the whole string. The token budget is crossed when
`max(measured_input_tokens, estimated_input_tokens)` crosses its own factor of
the model's `context_window` (`compaction_budget_crossed`;
`context_budget_measured_factor` and `context_budget_estimated_factor`, whose
declared defaults live in `kernel/instance/settings_models.py`).

A crossing and a provider `CONTEXT_OVERFLOW` rejection of the latest Step
enter one remedy at the next NORMAL admission
(`CurrentStateRunContinuationPlanner`); there is no other overflow path. An
overflow counts as a crossing whose admitted prompt does not fit, whatever
the projection says. The remedy is a Compression Step: the model writes the
replacement of the prefix it is given, and its length is the model's. The
runtime decides only when and which prefix, and holds no ratio or target
size. "Fits" is one predicate, `fits_context_budget`: the projection at most
`context_window × min(measured factor, estimated factor, 0.98)`. In order:

1. A crossing whose projection at the admitted window fits needs nothing; it
   was read from a measured figure taken before the last summary.
2. A jumping window over Code History jumps to `jump_to_bound` when that
   moves the floor and fits; the evicted code enters Code History, where the
   index keeps it. Maintenance rides first when the confirmed size has
   headroom for one ordinary Step.
3. Otherwise a Compression Step is requested. Which prefix follows the
   window. An unbounded window summarizes every turn before the current
   Step and keeps no raw tail. A jumping window that summarizes its
   transcript summarizes the turns below the floor the Step after the
   Compression Step lands on. A jumping window over Code History compacts
   the entries beyond the newest `code_context_keep_steps` when that much
   could make the prompt fit, and otherwise the whole Code History. No
   compaction is available right after a Compression Step or while
   `compression_rounds_exhausted` holds.
4. Otherwise, as the last resort, turns are dropped without a replacement:
   a jumping floor advances to the smallest floor whose projection fits, and
   an unbounded prompt narrows to the largest counted window that fits, for
   that one Step. `run.context_budget_unrelievable` is recorded first, once
   per Step index. An overflow with no narrower window that fits fails the
   Run as `context_overflow_unrecoverable`.

No entry count triggers or gates compaction.
`measured_input_tokens` is the previous Step's provider-reported
`input_tokens`, read from the owning Context log -- the anchor `estimated_input_tokens_for_window`
(`perdura.kernel.run.context_budget`) projects from, falling back to that
Step's own recorded prompt characters only when no measured figure exists yet.
It adjusts that anchor for exactly what changed since it: the turns entering
or leaving the retained-turn window, each rendered once via
`render_generation_turn` -- the same text the Provider is charged for, which
is executed code and already visible observations, not a directory the
presentation withholds -- so a
retained observation body is never counted both in the anchor and in the
delta, converted at a running characters-per-token ratio folded from recorded
`(prompt characters, input_tokens)` pairs. A summary written since the
previous prompt makes the turns it replaced leave and its own text enter, so
the Step after a Compression Step is projected at its new size. A Compression
Step replaces exactly its planned prefix. Request rendering uses the committed
range, including on a retry whose failed Compression turn has extended the
transcript; the retained-tail count never selects the prefix again. That retry
renders the plan's original source plus the previous failure. The failed
Step's compaction-source request stays on its canonical prompt, operation and
trajectory records. Later ordinary retained turns and later compactable
sources carry the failure fact, the successor call-result identity and
that Step's recorded state segment, and do not replay that request. The
segment stays because the next Step diffs against the immediately previous
turn. Rejected compression leaves the original unsummarized normal history
in place. The request is a canonical inbox
Message, the Compression Step over Code History is admitted at the bound its
plan was made against, a summarizing Compression Step is admitted with every
turn it summarizes in view, and the canonical Step-exit decision
(`kernel/run/compression_result_admission.py`) proves that the result strictly
shortens its target; otherwise the Step is recorded FAILED in its own lane with
the prefix unchanged, and the next admission jumps without requesting another
compression.

Prefix replacement has exactly one authority, and it is parameterized rather
than duplicated. `perdura.kernel.execution.compactable_prefix` selects the
prefix, asks the token-budget question above, and renders the plan's exact
source; `CompactablePrefixMode` names the two configurations a run may hold,
and each derives both of the declared dimensions -- a *target*
(`code_history` or `retained_turns`) and a *replacement semantics*
(`range_anchored_index` or `summary_discard`). The trigger is not one of the
dimensions: every configuration crosses the same budget.
`compactable_prefix_mode` (`perdura.app.ablation_surfaces`) derives the
mode from the window and the ablation policy: `CODE_HISTORY_INDEX` only for a
bounded window over a retrievable past, `RETAINED_TURNS_SUMMARY` otherwise.
Code History receives an entry exactly when a Step leaves a jumping window,
so an unbounded window would starve an index, and a past that cannot be read
back gains nothing from one. Under the summary mode a jumping floor never
passes one Step beyond the summary's cursor: a turn leaves the window only
through a Compression Step, and Code History stays empty
(`advance_code_history_window` appends nothing once a summary exists; a
summary subsumes any entry a last-resort floor advance left before it). The
summary replaces the turns rather than indexing them --
`task_transcript.task_generation_turns` does not assemble a turn at or before
the compacted cursor at all -- and it renders as its own
`compacted_transcript` definition section, ahead of the turns that survived,
never inside the Code History block. `CodeHistoryState`
holds the summary and the cursor for both modes and states which one produced
its `compacted_text` in `compacted_prefix_mode`; the "strictly shorter" proof
reads whichever source the target actually has -- the complete rendered Code
History for the one whose source is Task state, and the plan's recorded
`source_characters` for the one whose source is the conversation.

What a compacted range is retrievable *through* is narrower than the range
anchor suggests, and the difference is stated rather than implied.
`CodeHistoryCompactionResult.range_anchored_intent_index` is validated as a
non-empty string; the range lives in `source_step_range` and in the rendered
header, and `apply_code_history_compaction` discards the compacted entries'
`canonical_code`. The compacted Steps themselves survive in Context state.
When the past is retrievable, `man()` and `task.canonical_code` still return
the source of a Step that left a still-live named function, keyed by that
function's recorded `last_modified_step_id`. When it is not, the manual still
names the defining Step, and source is returned only when that Step's index
is inside the reading Step's recorded retained-turn window: at or above the
floor, with the reading Step itself inside. Source outside that window is
withheld as an absent code, without claiming the Step has no canonical
implementation and without failing the manual. Context search stays callable
and returns the exact recorded evidence of Steps inside that same window,
still without a `StepId`, and withholds Steps outside it. In-window mailbox
coordinates stay readable. There is no index-to-`StepId` lookup, and none is
added here.

History and search resolve the reading Step from the validated caller's
Operation origin, not from the latest Step of the requested Context. Step
numbers belong to one Context, so without retrievable history a cross-Context
history or search request is refused when its membership in the caller's
recorded window cannot be proved. Current-state, delivered-message and result
reads keep their independent contracts. A known target outside this window
is refused with `history_outside_window`, not reported as missing. Its public
details identify the numeric reading Step and floor and the authorized target
Context; they do not substitute an unrelated Context's Step number.

Persisted communication history answers under the same window.
`resolve_channel_history` (`perdura.kernel.communication.queries`) answers one
channel history read under a named `ChannelHistoryResolution`, selected once
per run by `channel_history_resolution` (`perdura.app.ablation_surfaces`):
`RETRIEVED` is `messages_for_channel` unchanged. `WITHDRAWN` keeps the method,
validates the channel and the page bound, and returns only the messages whose
canonical identities were recorded visible on a Step the reading Step's
retained window keeps, including every identity recorded for the reading Step,
in committed order. Occurrence time does not decide membership. A thread read
refuses an anchor outside that identity set without returning its body; an
anchor inside the set pages the retained subsequence and does not return an
expired root body. A cursor outside the set does not return the message. A
page whose retained set is empty is empty; a page that still has retained
messages is not emptied. Storage, operator diagnostics, and trajectory export
stay unfiltered. What is withdrawn is exact history outside the window, not
the name -- `channel.messages` stays declared on `MessageEndpointProtocol`,
stays in the capability catalogue and stays callable.

The retained-turn window itself is a stated mode, not a number.
`RetainedTurnWindow` (`perdura.abi.notice.retained_turn_window`) is jumping,
unbounded, or recorded bounded (resolved through `from_recorded`), and it is the one value both readers of the window apply:
`render_agent_prompt`'s retained turns and `advance_code_history_window`'s
eviction cursor. A jumping window carries a low bound -- `observation_window`,
whose meaning is unchanged: how many most recent prior turns it retains at
minimum, where zero retains none -- a ceiling (`observation_window_ceiling`,
at least the resolved bound, with its default declared in
`kernel/instance/settings_models.py`), and a floor: the Step index at or
above which a turn is retained. The floor holds until the retained span
(current Step index minus floor) exceeds the ceiling
(`RetainedTurnWindow.advance`), the Step right after a Compression or
Maintenance Step is admitted, or a token-budget crossing whose projection at
the bound fits -- every one of these lands at the identical point,
`RetainedTurnWindow.jump_to_bound`, so that exactly the low bound of prior
Steps remains; it never moves backward, so a jump cannot be undone by a later
admission. A budget jump is taken only when it answers the crossing; a
crossing the bound cannot answer takes the one context remedy above, and a
summarizing window holds its floor until a summary covers what would leave.
`ceiling == observation_window` reproduces a floor that moves on every Step,
so sliding behavior is expressible as configuration rather than a second
mode. The floor is recorded on `step.started`, the native execution Step admission command, and
`AgentPromptWindowPolicy` -- never recomputed from the Step index and bound
alone -- and Context conversation state keeps its latest recorded Code History window,
so the next admission reads the floor back instead of re-deriving it; a Context
with no recorded Step starts at floor 0. `RetainedTurnWindow.from_recorded` is
the sole resolver for a recorded `bounded` fact: bound
b recorded on the Step at index M resolves to the jumping window with bound b,
ceiling b, and floor `max(0, M - b)`. `render_agent_prompt` retains turns by
the exact window recorded for the Step it renders, carried on the Step's own
execution directive (`CommittedStepExecution.window_policy`). Both window
readers consume that exact policy rather than an independently composed
executor constant. An unbounded
window evicts nothing, so `RetainedTurnWindow.evicted_before` answers `None`
rather than an arbitrarily small index.
Step and operation current state remains the action-search authority, while raw
Message history remains lossless queryable evidence.

Maintenance is separate from Code History reduction. Its canonical request
names every ended NORMAL Step in the Context since its last ended Maintenance
Step, across execution boundaries and Host restarts. An ordinary floor advance
or accumulated count above the existing observation ceiling takes precedence
over a budget-triggered request with headroom. The Host's nearest-deadline
scheduler can also admit one Maintenance-only execution after the configured
idle interval. The timer derives from the latest committed execution settlement
and requires an open, unpaused Context whose goal has no outcome, with
accumulated Steps and budget headroom. A Maintenance Step is the whole round; its terminal exit ends that round and maintenance
creates no WorkItem or continuation commitment, whether it completes or fails;
a failed Maintenance Step leaves nothing pending in its lane and wakes nothing.
Special request Messages are visible through the ordinary Message presentation/guide pipeline,
not a second Provider message type; a special Step's selected mailbox contains
only its matching lane. The full prompt snapshot records the same visible
mailbox and Data Plane as every other Step, so Compression and Maintenance
turns remain in retained Provider history and are replayable.

Normal live continuation reuses the existing sandbox. Restart recovery fails an
interrupted Step, restores the newest usable referenced terminal-Step
generation, and never executes historical code. Prompt snapshots and Code
History are never recovery inputs.

Namespace recovery reconciles each Handle binding independently from its
canonical owner. A malformed or unavailable interaction Handle is reported as
its own recovery failure and is omitted without discarding ordinary values or
independently valid Handles. The first Step of new residency states unavailable or replaced bindings in
its runtime-authored invocation/recovery input. Interaction request Handles derive their intent
from the canonical request Message, expose that Message only as `message_id`,
and retain the response/delivery contract needed for a later `get()`.

Step durability and Work progress are separate. A terminal Step, failed-Step
continuation, context compaction, and namespace generation do not create a
second progress ledger. Work lifecycle Messages, especially `work.completed`,
reduce the canonical WorkState; dependent availability is derived from that
state. execution settlement and waiting are admitted through the native execution decisions;
an open Context WorkItem records its canonical durable wait when it is
registered. There is no `task.commit` or `task.progress.committed` authority.
