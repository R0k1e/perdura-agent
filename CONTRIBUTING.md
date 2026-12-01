# Contributing to Perdura Agent

Use GitHub Issues for ordinary bugs and feature requests. Do not publish
credentials, unredacted diagnostics, exploits, or suspected vulnerabilities;
use the private path in [SECURITY.md](SECURITY.md).

## Contributing

Outside contributions arrive as pull requests from a fork:

1. Fork `R0k1e/perdura-agent` on GitHub and create a branch in your fork.
2. Make the change, run the checks that cover it, and open a pull request
   against `main`.

What a pull request needs depends on what it changes:

- **Documentation, typos, and bug fixes** can go straight to a pull request.
  A bug fix includes a test that fails without the fix.
- **Behavior changes** start with an issue or pull request describing the
  proposed inputs, outputs, boundaries, and acceptance checks. Agree on that
  behavior with a maintainer in the discussion before implementation.
- **Architecture changes** explain the affected boundaries, alternatives,
  and tradeoffs in an issue or pull request. Agree on the design with a
  maintainer before implementation.

Public CI must pass before a pull request is merged.

### Developer Certificate of Origin

Contributions are accepted under the
[Developer Certificate of Origin 1.1](https://developercertificate.org/) and
the project's Apache-2.0 license. Every commit in a pull request must carry a
`Signed-off-by:` trailer naming the commit's author exactly as Git records it
(`Name <email>`), which certifies that you may contribute it:

```bash
git commit --signoff
```

To sign off commits you already made, run `git rebase --signoff main` in your
branch. Public CI refuses a pull request with an unsigned commit.

### Development setup

Perdura Agent uses the toolchain versions in `mise.toml`, `uv` for every
Python command, and the root npm workspace for Dashboard dependencies:

```bash
git clone https://github.com/<your-account>/perdura-agent.git
cd perdura-agent
mise install
mise exec -- just prepare
```

Start at `docs/ARCHITECTURE.md`; the constraints a change must respect are
listed in `docs/architecture/decision-constraints.md`.

### Pull requests

- Explain the behavior that changes, why, and the tests you ran.
- Keep each fact in one place, and remove the code and tests a change replaces.
- Add behavior or Protocol tests rather than implementation-detail mocks.
- Never add compatibility aliases, silent fallbacks, credentials, generated
  caches, local editor state, or AI attribution trailers.
- Use English for code, comments, logs, tests, specifications, and technical
  documentation.

## Validation and review

Run tests through the repository selector, using the paths or node ids that cover
your change:

```bash
mise exec -- just targeted <test-path>
```

Include the command and result in your pull request. Public CI runs the shared
checks on fork pull requests. Maintainers review the change and run any
further checks before merging.

The engineering rules for code, tests and documentation are the pages under
`docs/development/`; [AGENTS.md](AGENTS.md) says which page applies to which
change. Agent contributors start there.
