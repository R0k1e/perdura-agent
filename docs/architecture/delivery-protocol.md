# Contribution workflow

Public contributions use a fork and a pull request against `main`. Start with
[CONTRIBUTING.md](../../CONTRIBUTING.md) for setup and contribution guidance.
Discuss behavior and durable architecture changes with a maintainer in an issue
or pull request before implementation. Describe observable outcomes, scope and
acceptance evidence so the proposed change can be reviewed.

Work on a focused branch, preserve unrelated changes and use the toolchain in
`mise.toml`. Run `just targeted <paths-or-nodes>` for affected product contracts
and `just static` for repository checks. Both recipes delegate to the existing
validation selector. [Validation and receipts](validation-and-receipts.md)
explains that authority and the hosted CI gate.

Open the pull request with the change's purpose, implementation boundaries and
exact validation results. Every commit of the pull request carries its author's
Developer Certificate of Origin `Signed-off-by:` trailer; the `dco-sign-off` CI
job checks pull request commits only, through
`check_commit_message_format.py --require-signoff`, so local hooks and
maintainer history are unaffected. Hosted CI validates the proposed tree on
supported GitHub-hosted runners. Maintainers review the contribution and own integration
and release decisions. A fork contributor needs no maintainer delivery records
or additional workspace software.

Keep credentials and generated validation evidence out of Git. Recovery starts
with read-only status and commit inspection. Preserve recoverable work and use
supported tool operations; do not force push, discard unrelated work or remove
workspaces without authorization.
