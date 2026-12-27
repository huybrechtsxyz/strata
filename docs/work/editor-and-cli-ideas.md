# Editor and CLI Ideas - Work

- Status: draft — ideas, none started
- Last updated: 2026-12-27

## Overview

The editor's language features are built ([editor-language-features.md](../design/editor-language-features.md)).
While collecting what a senior DevOps engineer misses in the CLI and the extension, these ideas came up and were not
started. They are kept here, ranked by how often an engineer would reach for one, so the finished design doc carries no
open work. Each becomes its own work doc once started.

## Current Design / Progress

Nothing built. The extension runs one CLI command of its own, `strata validate`; planning and deploying are done in a
terminal.

## Related Decisions

- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md): the graph the editor features read.

## Remaining Work / Open Questions

1. **Run from the editor.** A `strata` task type, so `validate`, `deploy plan`, `deploy run` and `deploy apply` appear
   under Run Task, in a terminal, on the deployment selected in the status bar; a problem matcher puts output errors in
   Problems; a deployment's context menu starts them. `deploy run` and `deploy apply` ask first. Open: whether the
   CLI's output already gives a file and line a matcher can read.
2. **Drift detection for scheduled pipelines.** `deploy plan` exits 0 whether or not there are changes, so a nightly
   job cannot tell "no changes" from "drift" without reading `_review.json` (`--summary`). An opt-in exit code for
   changes, as Terraform's `-detailed-exitcode`, but not 2: strata already exits 2 for bad arguments. The plan document
   now says whether a saved plan changes anything (`InfraIntegration.plan_has_changes()`, used to skip applying an
   empty plan), so the answer is at hand. `deploy status --check` and `dns diff --exit-code` already exit 3 on drift;
   use the same code.
3. **Compare two deployments.** A diff of the resolved documents, values (secrets masked) or pins between, say, tst
   and prd, before a promotion. `promote status` covers pins only; `render` shows one document.
4. **A deployment status view.** `deploy status` and `audit status` as a panel: what ran where, when, with which pins,
   and whether it still matches. Needs a design first.
5. **Shell completion for the CLI.** Click's completion (`_STRATA_COMPLETE`), documented for bash, zsh and
   PowerShell, with deployment and document names completed from the solution.

### DNS zone files

Left when import, diff and export were built ([dns-zone-files.md](../design/dns-zone-files.md)):

6. **More record types.** `kind: dns` has no `DS`, `TLSA`, `SSHFP`, `HTTPS` or `SVCB`; import skips them and diff
   notes them. Adding a type is a model change, with what `strata.dns` then carries to Terraform.
7. **Trailing dots in values.** A value is passed to Terraform as written, and teams write `mail.example.com` without
   the dot; export adds it. A host name written relative to the zone would come out wrong. If a provider module needs
   the dot, a `configuration` setting, not a model change.
8. **Import into an existing document.** Import prints a new document. Adding the records missing from an existing
   one, keeping its comments and tokens, is what `ruamel.yaml` round-tripping allows; wait until someone asks.
9. **Ask a name server directly.** `dns diff --server ns1.example.net` doing the zone transfer itself
   (`dns.query.xfr`, a few lines). It brings network access and a timeout into commands that are otherwise offline.
10. **Several zones in one file.** `dig AXFR` gives one zone; some hosts export every zone to one file. Import and diff
    take one zone per file until that comes up.

## Changelog

- 2026-12-27: The DNS zone-file ideas, when `dns-import-export.md` moved to `docs/design/dns-zone-files.md`.
- 2026-12-23: Created from the ideas `editor-language-features.md` collected and did not build, when it moved to
  `docs/design/`.
