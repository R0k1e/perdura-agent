# App UI

Pick the page kind by what the person asked for.

- `list`: a feed, digest, leaderboard, watch list or search results. Each item has a title, an optional link and a few facts; buttons such as Refresh run a command.
- `glance`: one screen to read at a glance, such as today's brief with to-dos and a schedule.
- `manage`: records the person edits and tracks, such as a board, calendar or table with a chart.
- `tool`: inputs that produce a result, such as a converter or calculator, with remembered inputs.
- `form`: raw JSON access to a command, for debugging. Select it in `ui.command_app.widget`.

Use `own-page` only for a layout none of these offers. It starts with the Dashboard's colours, type and controls in both themes; style with those and do not hard-code colours. It has no network or Dashboard access; a link opens when the person clicks it.

## Own page

Declare the files in `ui.command_app.page_files` in place of `widget`.
Reference packaged scripts, stylesheets and raster images by paths relative
to `dashboard/index.html`.

JavaScript runs in a worker. Use `perdura.page.render(id, html)` to replace
an element's contents and `perdura.page.on(id, event, handler)` for click,
input, change or submit events. Use `await perdura.plugin.call(port, payload)`
for declared commands. External HTTP(S) links without credentials in the
initial or rendered markup open in a new context on a genuine click.

## List page

Use `workspace.plugins.dev.new(..., template="list")` for a working starter.
Set the page heading with `ui.command_app.title`. In `ui.command_app.list_page`,
set `status` to the command to call on open and `actions` to an ordered list
of `{"label": "...", "command": "..."}` buttons. Each command name must appear
in both `ui.command_app.commands` and `ui.ports`.

The opening command and each action receive an empty request object and
return the same JSON shape on stdout.

```json
{
  "updated_at": "2026-11-24T09:00:00+08:00",
  "items": [
    {"title": "Review ready", "url": "https://example.com/", "details": ["Pending", "3 checks"]}
  ]
}
```

Use an ISO 8601 timestamp with a timezone, or `null` before the first update.
Each item needs a `title`. The optional `url` is an external HTTP(S) link.
Use optional `details` for short lines of supporting text or a few facts.
Return `items: []` for an empty result. If a command exits with an error, the
page shows the Bridge error and keeps the previous list.

The starter widgets use the Dashboard theme. Edit `commands/state.py` to
load or refresh the data for the request. Compare the installed view to the
requested behavior at wide and compact widths.
