---
name: plugin-authoring
description: >-
  Build an app: a page the person opens from Apps in the Dashboard, made as a
  Perdura Plugin with its UI. Use when the person asks for an app, a plugin, a
  tool, or a prototype or first version to open and try, or sends "Request UI:
  create a per-job UI for this task." Something the person will open, try or
  keep using is delivered as an app in its workspace, where it appears in Apps.
---

# Plugin Authoring

An App is a data-only Plugin with a declared view and command ports. The
Dashboard renders the view. Each port invokes one command in the using
Context's workspace with current file and Network authority.

## Async and resident-task boundary

When intake, approval or authoring lacks information, ask one bounded question
or report the concrete blocker through `im_handle` (below) before suspending.
Never suspend without a known next action.

## Data

The command reads a JSON object on stdin with `request` and `data_dir`.
Use `data_dir` for App state. The template writes `state.json` atomically and
checks the revision. Upgrade, removal and reinstallation under the same
package name preserve this directory. Each using Context has its own data.

## Update an existing app

Edit the existing draft at the path returned by `workspace.plugins.dev.new()`.
If the draft is gone, use `workspace.plugins.dev.checkout(name=..., version=...)`
on the installed version and edit the returned path. Bump the version in
`plugin.json` and use the install workflow below with the updated draft path.
Installation enables the new version in the installing workspace. Verify the
app there in a later execution.

To adopt a different template, create a reference draft with
`workspace.plugins.dev.new(..., template=...)` under a temporary name, apply
the relevant changes to the original draft, and delete the reference draft
when finished.

## Standard lifecycle

Hold `request_item = me.mailbox[me.step][i]` for the triggering user
communication, or `request_item = None` for an independently started workflow.
Bind `im_handle` to that item, or to `me.dashboard` when there is none. Report
through the matching operation:

```python
async def report_to_user(text):
    if request_item is None:
        await me.dashboard.send(text=text)
    else:
        await request_item.reply(text=text)
```

Reuse the held item across Steps. It has interactions and in-band reply, not
the destination `send` operation.

Before asking anything, read what the request already gives: its text, every
file it names, and the files listed for the execution.
Select the currently visible authoring `WorkItemHandle` and keep it in
`authoring_work`; do not infer a WorkItem from the Channel or silently choose
among several open WorkItems. Every request below registers that exact
request as `authoring_work`'s wait before suspension. When what you read, or
what the person already agreed, settles what the app does and the observable
behaviors that show it works, build it without asking again. Otherwise ask
rather than guess, starting with one free-form answer:

```python
intake_request = await im_handle.request_input(
    title="What should this Plugin do?",
    body="Describe the outcome you want from the Plugin.",
    fields=[
        {
            "key": "request",
            "label": "Describe the outcome",
            "description": "Include the behavior, UI, and constraints you care about.",
            "required": True,
            "multiline": True,
        },
    ],
)
await authoring_work.wait(intake_request)
# End this Step. In the next Step, after the matching reply resumes the execution:
await suspend()
intake = await intake_request.get()
if intake["status"] != "answered":
    await authoring_work.cancel()
    await suspend()
```

Read `intake["values"]["request"]` (check that `intake["values"]` is not None),
infer a few concrete capabilities from it and ask one multi-select. Each option
is an observable behavior written for this request, not a generic category; the
selected behaviors are the acceptance criteria you verify:

```python
refinement_request = await im_handle.request_choices(
    title="What should the first version include?",
    body="Select the behaviors that belong in this Plugin.",
    question="What should the first version include?",
    options=[
        {
            "value": "primary_action",
            "label": "<request-specific primary action>",
            "description": "<exact backend and UI effect>",
        },
        {
            "value": "saved_records",
            "label": "<request-specific saved records>",
            "description": "<what is stored and how the UI reads it>",
        },
    ],
)
await authoring_work.wait(refinement_request)
# End this Step. In the next Step, after the matching reply resumes the execution:
await suspend()
refinement = await refinement_request.get()
if refinement["status"] != "answered":
    await report_to_user("Plugin refinement was cancelled.")
    await authoring_work.cancel()
    await suspend()
```

Derive a short package identity from the requested outcome rather than asking
the human for a technical name. Trim it, lowercase it, replace underscores and
whitespace with hyphens, then require 1 to 64 characters of `[a-z0-9.-]` that
begin and end with a letter or digit and hold no `--` or `..`. Reject an empty or
ambiguous result. Use read-only discovery such as `workspace.plugins.list()` to confirm
that the package identity is available.

Once what to build and its acceptance criteria are settled, build it in one
pass: create, check, pack, install and enable, then show the person the app and
what it does. Installing and enabling go through the permission card when the
approval policy asks for one.

Keep the requested behavior and returned package identity in local variables
for the authoring Step. Use canonical package validation and install the
returned package, which enables it in this workspace. Install admits immutable
package bytes held under this execution's filesystem capabilities. Always
covers every later version of the package here. Instance administration
belongs to the operator.

Create a draft and edit the manifest and command in its returned directory.

```python
draft = await workspace.plugins.dev.new(name="<app-name>", version="<version>", template="<page-kind>")
plugin_path = draft["path"]
```

Pick the page kind by what the person asked for.

- `list`: a feed, digest, leaderboard, watch list or search results. Each item has a title, an optional link and a few facts; buttons such as Refresh run a command.
- `glance`: one screen to read at a glance, such as today's brief with to-dos and a schedule.
- `manage`: records the person edits and tracks, such as a board, calendar or table with a chart.
- `tool`: inputs that produce a result, such as a converter or calculator, with remembered inputs.
- `form`: raw JSON access to a command, for debugging. Select it in `ui.command_app.widget`.

Use `own-page` only for a layout none of these offers. It starts with the Dashboard's colours, type and controls in both themes; style with those and do not hard-code colours. It has no network or Dashboard access; a link opens when the person clicks it.

Read the [App UI reference](references/ui-design.md) for the frame API.

Set `title` and bound commands in `ui.command_app`. Each command supplies a port `name`, a `spawn.command`
argv list, a finite `spawn.timeout` in seconds and optional fixed text
`spawn.env` name/value pairs. List the same names in `ui.ports`. A
`script` names an exact package member under `commands/`, appended to argv.

Write a single JSON result to stdout and diagnostics to stderr. Read UI
values from `request` as data. The App package contains `plugin.json`, optional
`commands/` files and any declared `dashboard/` page files.

Install the exact authored source path directly when a ZIP is not required.
Packing is not part of this path:

```python
installed = await workspace.plugins.install(path=plugin_path)
```

When a portable ZIP is required, pack the exact path returned by `workspace.plugins.dev.new()`
or `workspace.plugins.dev.checkout()`, then install the returned ZIP:

```python
packed = await workspace.plugins.dev.pack(path=plugin_path)
installed = await workspace.plugins.install(path=packed["path"])
```

The install enables the exact immutable identity it returns in this workspace.
Verify the exact effective identity through `await me.context.capabilities()`;
do not infer a status field on the install receipt. Enabling an installed
package in another workspace is that workspace's own decision. A declaration change does not rewrite an already admitted execution's
frozen authority.

Do not place Context ids, execution ids, owner ids, endpoint tokens, activation
records, secrets, or mutable runtime databases in the package. Those belong to
the host-owned Context binding and owner-scoped runtime.

### Verify the UI

After installation enables the app, verify it in a later execution of the same
target Context. Keep the install receipt and the agreed acceptance criteria in
Context state or files. The later execution admits the updated Plugin selection.

`await me.context.capabilities()` returns effective `plugins` rows. Each
row names the exact version and digest, its declaring Context revision, and an
optional `ui` with `app_link` and granted `ports`. `app_link` is the Host-issued
Dashboard link that opens the app's page for the person. `workspace.plugins.list()`
is the shared artifact Catalog and cannot verify effective UI or configuration.

```python
capabilities = await me.context.capabilities()
plugin = next(
    row
    for row in capabilities["plugins"]
    if row["name"] == installed["name"]
    and row["version"] == installed["version"]
    and row["content_digest"] == installed["content_digest"]
)
ui = plugin["ui"]
app_link = ui["app_link"]
```

The reserved `plugin-ui.perdura.invalid` location below opens only in the
Agent's own browser; it is never a link for the person.

Check that the UI descriptor lists the expected Bridge ports. The reserved
location opens the exact enabled app in the Agent's browser, with the Dashboard
theme and the owning Context's authority for the declared ports.

```python
from urllib.parse import quote

session = await browser.create()
page = await session.new_page()
version = quote(plugin["version"], safe="")
await page.goto(f"http://plugin-ui.perdura.invalid/{plugin['name']}/{version}")
plugin_ui = page.frame_locator("iframe.dashboard-frame")
```

Once the app's main controls are visible, capture and inspect both layouts:

```python
screenshots = {}
for width in (1440, 390):
    await page.set_viewport_size({"width": width, "height": 900})
    screenshots[width] = await page.screenshot()
    await show(path=screenshots[width])
```

Exercise the main actions with reviewed inputs and check their visible results.
For an action whose result arrives asynchronously, wait on the result control:

```python
await plugin_ui.get_by_label("<request-specific input label>").fill("<reviewed test input>")
await plugin_ui.get_by_role("button", name="<request-specific action label>").click()
shown = await plugin_ui.get_by_test_id("<request-specific result id>").wait_for()
await authoring_work.wait(shown, timeout=30)
await suspend()
```

When the wait wakes the execution, compare the visible result with the agreed
acceptance criteria. Read console errors and uncaught page errors after exercising the
actions, then close the browser session when the checks are done.

```python
observed_text = await plugin_ui.get_by_test_id("<request-specific result id>").text_content()
console_errors = [entry for entry in await page.console_messages() if entry["type"] == "error"]
page_errors = await page.page_errors()
await session.close()
```

Keep observed text and diagnostic details in Agent records or the WorkItem
failure note. If a problem needs the person's help, use one sentence to explain
what did not work and what they can do. For issues you can fix, update the
source, give the changed build a new version, and reinstall through the same
approval flow. Repeat the checks in a later execution with the updated binding
until both layouts look right, the main actions produce the expected results,
and the app's console and page errors are resolved.

After verification succeeds, tell the person what works and give them
`app_link`, unchanged, as the link that opens the app. Attach one verified
screenshot using `files=[screenshots[1440]]` on the matching reply or Dashboard
send operation.
Then complete the authoring WorkItem and the Context goal.

```python
await authoring_work.complete()
# Return the typed Context goal value when complete; without a shape, end with bare return.
```

## When an operation fails

Use the typed problem from the App port. A refused permission can be granted
by the person before a later click. A failed or uncertain call is not retried
automatically.
