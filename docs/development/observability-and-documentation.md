# Observability and documentation

- Use OpenTelemetry and loguru for logs, traces, and metrics. Production
  requests carry `X-Request-ID` and propagate its context downstream.
- Keep code self-documenting. Comments explain only local invariants that
  naming, types, contracts, or tests cannot express; do not copy ADR
  rationale into comments, docstrings, plans, tests, or how-pages.
- `docs/architecture/` describes how the current system works. Decision files
  explain why an incremental decision is valid. A new decision supersedes an
  accepted decision explicitly rather than rewriting it in place.
- `docs/architecture/decision-constraints.md` is the working set of durable
  don'ts; its header states the row shape and the reopen rule. Topic
  discovery of the decision log remains `check_doc_links.py query --topic`.
- Current state (architecture pages, code, comments, docstrings, tests, tool
  text) states its rules and cites no decision record or change package; the
  documentation gate enforces this.
- Validate decision identity, status, links, citations, and supersession using
  the repository documentation authority. Do not create a generated or
  manually maintained decision topic index.
- Technical documents, code, logs, and tests use English. Follow the user's
  language in discussion. Keep generated artifacts under their owning build authority and do
  not present a disposable projection as a source artifact.
- Operation stdout is one versioned JSON result; stderr carries diagnostics,
  trace context, and progress. Do not make consumers parse prose logs.
