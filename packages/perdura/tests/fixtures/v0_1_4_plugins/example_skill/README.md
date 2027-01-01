# Skill Example

This example is the canonical Plugin-manifest Skill contribution template.

Use it when a Plugin should contribute handbook-style guidance. For a standard
standalone Skill package, omit `plugin.json` and `dev.perdura/plugin.py`, place the
required `name` and `description` frontmatter in the root `SKILL.md`, then call
`workspace.plugins.install(path)` on that directory. Use `workspace.plugins.dev.pack(path)` first only
when a portable canonical ZIP is independently required.
