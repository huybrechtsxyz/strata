# `strata graph` becomes a command group, breaking `graph PATH` in a minor release

- Status: accepted
- Date: 2026-12-06
- Related: [ADR-0065](0065-remove-version-spec-workspace-in-2-7.md) (the precedent for a break in a minor
  release), [graph-command.md](../design/graph-command.md) (the design),
  [unreferenced-documents.md](../design/unreferenced-documents.md) (`--unreferenced`)

## Context and Problem Statement

`strata graph [PATH]` is a flat command: it lists a solution's reference edges, and `--unreferenced` switches it
to cleanup candidates instead. The graph is to answer more questions: which edges point at or leave a document
(with a depth), which documents exist with how many edges in and out, and what one deployment reaches. As flags on
one command, these are several outputs behind switches, some of which (`--unreferenced`) combine with none of the
others.

Subcommands (`graph edges`, `graph nodes`, `graph reach`, `graph unreferenced`) fit those outputs, but the
positional `PATH` would then be read as a subcommand name, so `strata graph config` cannot keep working. The
"before 2.0.0" window for breaking changes has passed (2.15.1). The VS Code extension calls `strata graph [path]`,
and the agent skill lists `strata graph [PATH]` and `--unreferenced`. Commands are also mixed today: `validate` and
`graph` take a positional `PATH`, while `deploy list`, `render` and the other newer commands take `--path`.

Should the graph's queries be flags on today's command, or a group of subcommands, and when may the break land?

## Considered Options

- **Flags on `strata graph`**: `--from`, `--to`, `--depth`, `--via`, beside `--unreferenced`. No break.
- **Group in a major release**: add `--path` beside the positional first, move the extension, convert in 3.0.
- **Group now**: convert in the release that adds the queries, with `--path`, and move the extension and the
  agent skill in the same release.

## Decision Outcome

Chosen: **group now**, because each question gets its own command and output shape, `graph` takes `--path` like
the newer commands, and, as with ADR-0065, strata's two users are reachable directly and can change their calls in
the same upgrade.

- `strata graph` has the subcommands `edges` (the edge listing, with `--from`, `--to`, `--depth`, `--via`), `nodes`
  (every document with its in/out counts), `reach deployment/NAME` (what one deployment reaches, `extends` and
  tenant defaults resolved) and `unreferenced` (today's `--unreferenced`, same output). Each takes `--path`.
- Bare `strata graph` exits 2 naming `graph edges` and the subcommands; it does not default to `edges`, and it
  does not show help with exit 0, which a script that used to get the edge list would take for success.
- `strata graph PATH`, `strata graph -o json` (options, no `PATH`) and `strata graph --unreferenced` fail with a
  message that names the replacement
  (`graph edges --path PATH`, `graph unreferenced --path PATH`), not the framework's generic "no such command".
- The VS Code extension and the agent skill move to the new commands in the same release.
- The extension is versioned on its own and runs whatever `strata` is on PATH, so a new extension can meet an old
  CLI and the reverse. It asks `graph edges` first; a CLI from before the change reads `edges` as its `PATH` and
  still answers with an envelope, whose `command` is `graph` rather than `graph edges`, and then the extension asks
  the old `graph PATH`. No version number to keep in step with the release that ships the change.
- The agent skill is a template copied into each solution's repository, so copies already installed keep naming
  `graph PATH` until they are refreshed. The release notes say how to refresh them.

### Consequences

- Good, because each query has its own command, help and JSON `data` shape, instead of switches on one command
  that combine only in some ways.
- Good, because `graph` takes `--path` like the newer commands.
- Bad, because the change is breaking within a minor release: a script or an extension build that runs
  `strata graph PATH` or `--unreferenced` fails until it is changed. Acceptable with two known users; the
  CHANGELOG says so under `Changed`, and the extension ships its update with it.
- Bad, because the extension carries both call forms for as long as it supports a CLI from before the change.
- Bad, because an agent working from an installed copy of the skill that was not refreshed runs a command that
  no longer exists. The error names the replacement, so the agent can recover, but only after a failed call.
