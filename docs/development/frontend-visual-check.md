# Frontend visual check

A change to a rendered surface is looked at by the Agent that made it, before
that change is offered as ready. Not by reading the diff — by rendering the
surface, capturing it, and reading the capture against the list below.

Visual review requires inspecting rendered captures; an automated verdict
does not replace that inspection.

## Render and capture

The Dashboard follows the browser's color scheme. Capture both schemes when
changing theme-dependent styles. Use a wide viewport and a compact viewport
that exercise the responsive breakpoints in the Dashboard styles, and record
the chosen dimensions as review evidence.

Every browser check, capture or flow runs in headless Playwright against a
temporary Host: a temporary instance and an explicitly allocated port. Never
use the operator's live instance or drive the owner's own Chrome.
The dev server proxies every API request to `VITE_PERDURA_API_TARGET`, and
`start-demo.sh` refuses to start without it.

```
mise exec -- uv run --no-sync perdura --instance <temp-dir> start \
  --port <port> --no-open                         # temporary instance
VITE_PERDURA_API_TARGET=http://127.0.0.1:<port> \
  apps/dashboard-web/scripts/start-demo.sh        # build and serve
mise exec -- npm --prefix apps/dashboard-web run screenshot -- \
  <base-url> <out-dir> '[["<name>","<path>"], ...]'
```

A fresh instance stops at Setup until its default model passes an inference
check; a local stub of the provider's API set as the model's `api_base` passes
it and lets Inferences submit CodeRuns to capture.

A demo is captured the same way, from the file it is opened as:

```
mise exec -- npm --prefix apps/dashboard-web run screenshot -- \
  "file://$(pwd)/demos" <out-dir> '[["<name>","/<demo>.html"]]'
```

Then read every PNG. A capture nobody opened is not a check.

## The list

Derived from what this repository's own convergence plans and accepted visual
specifications actually found. It is revised by what escapes it: an item that
never fires is removed, and a defect that gets past a full pass adds one.

### Against the demo, side by side

1. **Hierarchy** — the demo's sections appear at the same nesting, with no extra
   wrapper and no collapsed level.
2. **Density** — row heights and block spacing read the same, not uniformly
   tighter or looser.
3. **Local skin** — a panel does not gain a radius, elevation, or border the
   demo does not give it, or lose one it does.
4. **Split proportions** — a two-pane surface keeps the demo's ratio.

### The surface on its own

5. **Horizontal overflow** — no scrollbar appears on an axis that should not
   scroll.
6. **Clipped text** — nothing is cut without an intended ellipsis, and no
   ellipsis appears where the text had room.
7. **Left edges** — two rows of one list start their content at the same x.
   Selection and status must not move it.
8. **Full-bleed rows** — a list row fills the list width regardless of what it
   contains.
9. **Corner nesting** — no child's square corner protrudes through a parent's
   radius, and no grey wedge shows at a rounded corner.
10. **Row separation** — rows are separated by a row border, not by a gap that
    lets the container background show through the rounded corners.
11. **Nested borders** — a panel inside a panel does not produce two visible
    borders.
12. **Page-surface inset** — content inset from a rounded page surface is the
    same on every sibling region.

### States that must be in the captures

13. **Empty** — an empty list does not collapse to zero height or leave a
    placeholder skeleton behind.
14. **Loading**.
15. **Long text** — a single-line title, path, or identifier far longer than its
    column.
16. **Compact viewport** — capture the compact responsive state.

## What a demo is, and when it stops being one

A demo is a design input with one job: show what a surface should look like
before the product looks like that. It lives from the moment it is proposed
until its plan delivers, and then the implementation and its tests own the
visual contract. A specification that cited a demo as `authority.visual_source`
records it as provenance once that plan has delivered; a demo left standing as
a visual authority after delivery is a second owner for one fact.

A demo is local, temporary material. It is authored under the ignored
`demos/` directory of the worktree that needs it, is never committed, and is
deleted once its plan delivers. Reviewers receive the single built file, not a
tracked source.

A demo declares no product token of its own. It imports the real
`apps/dashboard-web/src/styles/tokens.css` and the two font packages
`bootstrap.tsx` loads, so it renders in the product's own material rather than
a copy of it. A property the demo genuinely owns
carries a `--demo-` prefix so it cannot shadow a product token.

A demo travels as one self-contained file -- scripts, styles, and font faces
inlined -- because it is opened from disk or published for review under a CSP
that blocks every external host. Declare `<meta charset="utf-8">`; without it
a demo carrying any non-ASCII text renders as mojibake from `file://`.

For a demo, first reuse the product's actual React components through the
`@` alias of the dashboard's Vite configuration and its real design tokens.
Replace only the data source with demo data where needed; retain the
components' rendering and interaction behavior instead of copying their markup
or styling. A component the product does not have yet is written locally in
the demo and dies with the demo; it is not added to
`apps/dashboard-web/src/primitives` before a plan implements it there.
