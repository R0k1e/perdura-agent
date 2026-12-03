# Real component fixture

This development entry mounts `AppProviders` and `AppShell`. Only the runtime
service composition is replaced with an in-memory Dashboard API transport.
The production Vite configuration never imports this entry or its data.
Generated Dashboard schemas validate fixture documents at their real boundary.
There is no backend connection, browser fetch interceptor, or second renderer.

From the repository root:

```sh
mise exec -- npm --prefix apps/dashboard-web run dev:fixture
mise exec -- npm --prefix apps/dashboard-web run build:fixture -- demos/component-fixture
mise exec -- npm --prefix apps/dashboard-web run verify:fixture -- demos/component-fixture
```

Open the generated `index.html` directly. Its scripts, styles, fonts, and result
resources are embedded. Refresh resets fixture changes. It opens in Chinese;
`?locale=en` opens it in English. `?fixture=first-run`
opens the invitation and keeps the first message in the full-page conversation.
The browser drives the first workspace appearing while a draft and a reading
position are active. `?fixture=internal-failure` gives the Reports workspace
an internal Run failure. `?fixture=unavailable-workspace` makes the supplier
workspace's owner unavailable because its records failed validation: every
read of it answers the typed 503 and the directory states the same cause. These checks capture both locales and themes at
390×844 and 1440×900. `PERDURA_FIRST_CONVERSATION_CAPTURES` sets their output.
`?fixture=home-many` opens thirty workspaces with two waiting, three working,
six upcoming triggers, and twenty-five idle. The fixture expands waiting
workspaces, answers a request, opens both full lists, and searches from Home
in both locales and themes at 390×844 and 1440×900.
`PERDURA_HOME_CAPTURES` sets the directory for these screenshots.
`?fixture=long-cancellation` adds a schema-checked cancelled plan item and its
recorded multi-paragraph reason. Activity opens the full-note dialog with its
timestamp and related plan navigation.

`?fixture=activity-volume` adds 1,250 distinct completion records and their owned
completed plan items, with unique message identities, positions and timestamps.
Open a Receipts period, follow its Activity link, then switch to the full feed
to exercise paging with the selected dates.

`?fixture=receipt-history` adds completed work on earlier dates, including work
in an archived workspace. Global Receipts shows the rows for the chosen dates,
five period figures, and links from the message and answer cells to filtered
Activity. The empty-period scenarios verify zero figures in both locales and
both fixture palettes. `PERDURA_RECEIPTS_CAPTURES` sets their capture directory.
Beside the chat at 1024 and on a 390 phone, in both locales, every period
figure value stays on one line inside its own cell.
`?center=settings&section=diagnostics` serves the recorded system diagnostics
with an empty attention list. In both locales at 1440×900 and 390×844 the
browser captures the inventory and checks that it fits the viewport; in Chinese
it checks that the runtime figures, startup phases, storage and Context rail
leave no English word besides identifiers, workspace names, product names and
unit symbols.
`?fixture=workspace-header` gives the supplier workspace a long goal, a timer
wait in its progress record, and two delivered rows with different Step counts.
The browser checks the shared header on all six tabs, compares its timer status
with the conversation panel, and checks the two rows in Overview and Receipts.
`PERDURA_HEADER_CAPTURES` sets the directory for those captures. `?fixture=unread-landing` shows
both unread kinds on the supplier workspace, and `?fixture=cross-workspace-decisions`
expands the suppliers and research requests in place on Home.

`?fixture=receipt&center=work&connection=local&context=supplier&page=progress` shows a five-day
receipt with 452 Steps, six results, a repeated delivery, and a long goal and
originating request. Use `fixture=receipt-short` for a receipt with one delivery.
Use `fixture=receipt-waits` for a job made only of ten waits for a time, which
folds into one record row in the collapsed receipt and its image.
Open the receipt from its row in the workspace Overview. These modes support `locale=en`.
Use `?fixture=receipt-activity` to follow a receipt line into a later page of
Activity. The fixture also has a record without a work item, visible when the
scope widens to the workspace. The browser check covers the two receipt
surfaces, legacy workspace links, and scope navigation in both locales and
themes at 390×844 and 1440×900.

`?fixture=trigger-presentation` leaves every other workspace as in the ordinary
scenario and, on the supplier workspace, serves one pending question whose
title is a long package identifier, plus named and unnamed trigger rules in
the active, stopped, and exhausted states. Intervals read as elapsed hours,
minutes, or seconds. One active rule's source is starting and has no recorded
fires. One active unnamed rule's source is unavailable. The stopped rule's
source is also unavailable, and that state is not asked of a stopped rule.
The exhausted rule keeps a failed source. The long instruction is a code
action; its selected record is a settled program failure, not a mailbox
outcome. Message deliveries stay unsettled. Open Triggers with
`center=work&context=supplier&page=triggers` after choosing the fixture
connection. The failed program's record opens on Records with
`page=records&item={"kind":"event","eventId":"failed-instruction","activityId":"failed-1"}`.
The paused Inbox check is a scheduled command whose last three runs exited 1;
its detail lists them with their first error line.
Cancelling a rule uses the same events cancel route and is reflected by the
next events read. The default fixture, without this mode, still returns no
events and does not implement activity or cancel.
Add `&long-trigger-name=1` to exercise an admitted 80-character name with a
long unbroken segment in the row and detail header.

Normal mode models a Host that runs the permissions preview: it includes plan
items, recorded Steps, interactions, approvals that name the directory or the
plugin package they decide, result resources, a workspace app listed in the
Apps center, a workspace whose last job failed, a workspace the person
archived, and one Perdura reclaimed after its goal returned, which a message
reopens. Workspace Settings include the permission editor; the
`permissions-conflict*` modes add a revision conflict or a failed reload.
`?fixture=permissions-off` models a default Host, whose object permissions are
off: it asks no approval and its workspace Settings show no permission section.
Pinning uses the real browser preference store; archive, restore, delete,
retry, responses, and messages use the fixture transport.

The browser verification captures 1440×900, 1024×844 and 390×844 views and
exercises Home workspace rows, disclosing pending decisions, independent
message and delivery read markers, dated Receipts, and workspace Overview.
It also exercises navigation, inline approvals, Activity paging and reading
position, plan, result and Step evidence, the Apps center and a workspace app, a failed job's Try again (a retry
without a message) and See details, settings with and without the permissions
preview, adding a permission rule from the known-object catalog the fixture
derives like the Host, archive, restore, an archived workspace that refuses
messages and a reclaimed one a message reopens, the Personal Agent window,
workspace conversations, and first-run creation. It stops at the first JavaScript error,
including a fixture document or response the generated schemas reject.
`verification.json` records checks and any JavaScript errors or external
network requests.

The front-end suite that `changed`, `member` and `final` run when a change
reaches `apps/dashboard-web` builds this fixture into a disposable directory and
runs this verification after its tests, so a contract change that leaves the
fixture behind fails the gate. The suite passes the per-test budget from
`tools/perdura_development/config/test-gates.toml` to Vitest and to the browser
traversal. A standalone browser run uses a 300-second budget unless a budget in
seconds follows the output path.
`?fixture=loading` holds the progress response until the verifier releases it
after capturing the loading state.

## History field sources and gaps

| Visible sentence | Dashboard fields |
| --- | --- |
| Recorded Step summary and status | `step.intent_summary`, `step.step_seq`, `step.terminal`, `recorded_at` |
| Plan change | `work_change.action`, recorded change details and work item identity |
| Request and response | `interaction_request.request`, `interaction_response.response`; join by Context, Channel and request Message identity |
| Submitted result | `result_submission.title`, `submission_id`, `version`, `recorded_at` |
| Automatic trigger | `event_fired.event_id`, `label`, `run_id`, `recorded_at` |

No invented natural-language rejection reason is shown when the API does not
return one. Missing Step intent summaries remain absent; a work item’s recorded
Step identity remains clickable. Plan detail does not print evidence or code.
Original Step evidence remains available in the shared Step detail surface.
Conversation uses the real interaction renderer and its human response labels.

## Layout catalog

Build and capture the owner review from the Dashboard workspace:

```sh
mise exec -- npm run prebuild:fixture
mise exec -- node scripts/build-fixture.mjs /absolute/path/to/catalog --catalog
mise exec -- node fixtures/capture-catalog.mjs /absolute/path/to/catalog
```

Open the generated `index.html` directly. At wide widths each existing source
is on the left and the shared sample is on the right. On a phone the source
appears first. Home, Receipts, and workspace Overview also have standalone
specimens using their current product components. The theme toggle affects every specimen, and `?theme=dark` opens
the alternate fixture palette directly. The capture script checks equal
specimen dimensions, horizontal overflow, and offline rendering in four
width/theme combinations.
