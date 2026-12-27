# DNS Import, Export and Diff — Work

- Status: in progress — P1 to P3 built (`dns import`, `dns diff`, `dns export`); the how-to is left
- Last updated: 2026-12-27

## Overview

A `kind: dns` document declares zones and records ([docs/config/dns.md](../config/dns.md)), and strata hands them to
the team's Terraform as `strata.dns` ([build-time-value-categories.md](../design/build-time-value-categories.md)). Three
things around it are done by hand today:

- **Bringing an existing zone in.** A team that adopts strata already has zones at a DNS host. Writing the
  `kind: dns` YAML from the host's records means: drop the SOA, shorten each name, write the zone itself as `@`, move
  an MX's preference to `priority`, keep only the TTLs that differ from the zone's default. Done by hand for
  `huybrechts.xyz` (32 records) on 2026-12-26, which is how the priority-0 and name-comparison bugs were found.
- **Seeing whether the zone that is served still matches the document.** Records added in a host's web panel, or left
  behind after a service moved, go unnoticed.
- **Handing the zone to something that is not Terraform:** a DNS host's import screen, a backup, a review.

The RFC 1035 zone file (master file) is the one format every DNS host and tool reads and writes: Cloudflare, Route 53
and Azure DNS import it, and `dig AXFR` prints one. This work adds `strata dns import`, `strata dns diff` and
`strata dns export` over that format.

A host's own CSV (INWX: `name,ttl,type,content,prio`, full names, `prio` on every row) is **not** a format strata
reads or writes: it ties strata to one host and says nothing the zone file does not.

## Current Design / Progress

The three commands are built ([dns_command.py](../../src/strata/commands/dns_command.py),
[dns_import.py](../../src/strata/controllers/dns_import.py), [dns_diff.py](../../src/strata/controllers/dns_diff.py),
[dns_export.py](../../src/strata/controllers/dns_export.py)) and described in [docs/config/dns.md](../config/dns.md).
The sections below record the design and where the build differs from the first draft.

### Commands: a `strata dns` group

```
strata dns import ZONE_FILE [--zone DOMAIN] [--name NAME] [--provider NAME] [--include-ns] [--output-path PATH]
strata dns diff   DEPLOYMENT --against ZONE_FILE [--against ZONE_FILE]... [--zone DOMAIN] [--exit-code]
strata dns export DEPLOYMENT [ZONE]... [--output-dir DIR]
```

A noun group, as `integration`, `policy`, `values` and `graph` are
([ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md)), not top-level `strata import`/`strata export`:

- Only DNS has a standard interchange format. A top-level `import` promises it for every kind; `strata dns import`
  says exactly what it does.
- The group has room for what DNS needs later (`dns check` against a live name server) without crowding the top level.
- `--help` lists it beside the other subjects, where someone looking for DNS looks.

### Not in `strata build`

`strata build run` does not write a zone file. A build never resolves a value token: `dns` values are resolved at
deploy, where secrets and earlier steps' outputs exist ([build-command.md](../design/build-command.md), "What a build
does"). A zone file written at build would hold `${var:PUBLIC_IP}` instead of an address, or the build would have to
start resolving values, which it is designed not to. The build already carries the zones to Terraform; a zone file
there would be a second, unresolved copy that nothing reads.

If a team wants DNS applied *from* a zone file (a host with no Terraform provider), that is a deploy step: an
integration whose input is the resolved zone, rendered at deploy as `output.template` is. That is a separate piece of
work, after export, and only if someone needs it.

### Reading and writing zone files: `dnspython`

[`dnspython`](https://www.dnspython.org/) reads and writes zone files (`dns.zone.from_file()`, `Zone.to_text()`) and
does zone transfers (`dns.query.xfr`). It is the reference DNS library for Python: ISC license, maintained since 2003,
pure Python, no required dependencies of its own. It becomes a normal dependency (`dnspython>=2.6,<3`), not an extra:
the `dns` commands are part of the CLI, and the package is small.

What it settles that a reader of our own would have to get right: `$ORIGIN`, `$TTL` and `$INCLUDE`, parentheses across
lines, quoted and split strings, escapes, relative and absolute names, a blank owner inheriting the previous one, and
the rdata format of every type, including the ones `kind: dns` does not model yet. Strata keeps only the mapping
between `dnspython`'s records and `DnsRecordModel` (below), and its own messages for a file that does not parse.

`$INCLUDE` is refused on import: a zone file that pulls in another file by path is not something to follow from a
file someone handed over (`dns.zone.from_file(..., allow_include=False)`).

### `dns import`

Reads a zone file and prints a `kind: dns` document (or writes it with `--output-path`, never over an existing
file; `--output` is the global `console|json` choice). It never changes a solution's files; the team reviews and
commits the YAML.

- **Zone.** `--zone`, else the file's first `$ORIGIN`, else the owner of an SOA written in full (as `dig AXFR`
  prints it). An explicit `--zone` wins: it is how a file with neither is read. One zone per file; a record outside
  the zone is an error, not dropped (`dns.zone.from_text()` drops it silently, so the reader is
  `dns.zonefile.Reader` with the root as its zone).
- **Names.** Relative to the zone: `@` for the zone itself, `www` for `www.example.com.`, `import.finance` for a
  deeper name. Lowercase. Records keep the file's order, grouped as the file groups them.
- **TTL.** The zone's `ttl` is the most common record TTL, so the fewest records carry one; a record with another TTL
  keeps its own.
- **Values.**
  - `MX`: preference to `priority`, the host to `value`.
  - `SRV`: priority to `priority`, `weight port target` to `value` (how the model holds SRV today).
  - `TXT`: the quoted strings of one record joined into one value (a DKIM key is split at 255 characters in the file).
  - Host names in `CNAME`, `MX`, `NS`, `SRV` and `PTR` values lose their trailing dot (open question 3).
  - `CAA` as written: `128 issue "letsencrypt.org"`.
- **Skipped, with a note in the output:** the SOA, always (the host owns it); the zone's own `NS` records unless
  `--include-ns` (the host owns those too; a delegation's `NS` below the zone is kept); a type the model has no member
  for (`DS`, `TLSA`, `SSHFP`, `HTTPS`, `SVCB`, …), named with its count.
- **Then validated.** The document goes through `DnsModel` before it is printed, so an import never prints YAML that
  `strata validate` refuses. A `CNAME` beside another record is refused earlier, by `dnspython` while reading.

### `dns diff`

Compares the zones a deployment declares with a zone file, record by record, and lists what is missing from the file,
what the file has that the document does not, and what differs (TTL, priority).

- **The declared side** is the deployment's `kind: dns` documents, values resolved as `strata values tokens` resolves
  them: from the YAML alone, no store asked. A record whose value needs a store, a secret or an earlier step's output
  is listed as *not compared*, with the token, instead of failing the diff.
- **Records match** on name, type and value as DNS compares them: names through `dns_owner_key()`
  ([dns_model.py](../../src/strata/models/dns_model.py)); host names in values case- and trailing-dot-insensitive;
  TXT and CAA values as written. A record's TTL is the zone's when it sets none.
- **The SOA and the zone's own `NS`** are left out of the comparison unless the document declares them.
- **The file** is any zone file: `dig AXFR @ns zone > zone.txt`, or a host's export. Asking a name server directly is
  open question 5.
- **Which zone.** Each file's zone (`$ORIGIN`, else its SOA, else `--zone`) picks the declared zone it is compared
  with, so there is no `[ZONE]...` argument: `--against` is repeatable, one file per zone. A file whose zone the
  deployment does not declare is a usage error naming the zones it does.
- **Output.** `-`, `+`, `~` and `?` lines per zone on the console; `-o json` carries the lists in `data.zones[]`, so
  there is no `--format`.
- **Exit code.** `0` by default, whatever the result, as `git diff` does; with `--exit-code`, `3` when a record is
  missing, extra or changed. `3` and not `git diff`'s `1`: in strata `1` is a system failure, and `3` is what
  `deploy status --check` gives for drift. Records not compared are not a difference.

### `dns export`

Prints the zones a deployment declares as zone files, values resolved as for `dns diff`, with `$ORIGIN` and `$TTL`
at the top and full names with a trailing dot, so the file reads the same wherever it is loaded. No SOA, no zone `NS`
unless declared: the host adds its own. A record that cannot be resolved without a store, secret or output stops the
export and is named: a zone file with a hole in it is worse than none.

- **Where it goes.** One zone to stdout. A zone file holds one zone, so several zones need `--output-dir`, which
  writes `<zone>.zone` for each and never replaces a file; `--output PATH` from the draft could only take one.
- **Checked by `dnspython`.** Every record's data is built through `dnspython`, so a value that is not a valid record
  (an `A` that is not an address, an `MX` without `priority`) stops the export like an unresolved token (exit `3`).
- **Host names in values are written in full** (`mail.example.com.`), since `kind: dns` writes them without the dot.
  A host name written relative to the zone in a document would come out wrong; open question 3 still stands.
- **A TXT value over 255 characters** is split into 255-byte strings, as a DKIM key needs.

## Related Decisions

- [ADR-0005](../decisions/0005-dns-model-design-decisions.md): the `kind: dns` model these commands read and write.
- [ADR-0002](../decisions/0002-requirement-interface-injection-grant-lessons-from-v1.md): a record's `value` is a
  literal or value tokens, which is why export and diff resolve per deployment.
- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md): a subject becomes a command group.

## Remaining Work / Open Questions

### Phases

1. **P1 — `dns import`.** Done (2026-12-27). `dnspython` as a dependency, the mapping above; tests on real exports (an AXFR with split TXT,
   relative and absolute names, `$TTL`, parentheses, a blank owner inheriting the previous one) and a round trip
   through `DnsModel`.
2. **P2 — `dns diff`.** Done (2026-12-27). Values from `token_rows()`, the record matching, console and JSON output,
   `--exit-code`.
3. **P3 — `dns export`.** Done (2026-12-27). The writer, and a round-trip test: export, then import, gives the same records.
4. **Then:** a how-to ("Bring an existing zone into strata", "Check a zone for drift"), `docs/config/dns.md`, the
   changelog. The VS Code extension needs nothing.

### Open questions

1. **Getting `dnspython` onto the local package feed.** Decided (2026-12-27): zone files are read and written with
   `dnspython`, not a reader of our own (see "Reading and writing zone files"). CI installs from PyPI. The
   `Dev-PyPI-OSS` ProGet feed this development machine uses does not carry it yet; for P1 it was installed into the
   local `.venv` from a wheel checked against PyPI's hash. Still to request on the feed, or a `uv sync` here removes
   it.
2. **Record types.** `DnsRecordType` has no `DS`, `TLSA`, `SSHFP`, `HTTPS` or `SVCB`. Import skips them and says so.
   Adding types to the model is its own change, with what Terraform's `strata.dns` then carries.
3. **Trailing dots in values.** Today a value is passed to Terraform as written, and teams write `infomaniak.com`
   without the dot. Import follows that. Does any provider module need the dot? If so, a `configuration` setting, not
   a model change.
4. **Import into an existing document.** P1 prints a new document. Adding the records missing from an existing one
   (keeping its comments and tokens) is what `ruamel.yaml` round-tripping allows; wait until someone asks.
5. **Live comparison.** `dns diff --against ns.example.com` doing the AXFR itself (TCP 53, the transfer allowed for
   the caller's address). `dnspython` makes it a few lines (`dns.query.xfr`), but it brings network access and a
   timeout into a command that is otherwise offline. Leaning: not in this work; a later `--server` option if asked.
6. **Several zones in one file.** `dig AXFR` gives one zone; some hosts export all zones to one file. Import takes one
   zone per file unless that comes up.
7. **Drift beyond DNS.** `dns diff --exit-code` exits `3` on drift, as `deploy status --check` does. The broader
   "drift exit code" idea in [editor-and-cli-ideas.md](editor-and-cli-ideas.md) should use the same code.

## Changelog

- 2026-12-27: P3 built: `strata dns export`, `--output-dir` instead of `--output PATH` (one file per zone), every record
  checked by `dnspython`, round trip through import tested. Left: the how-to.
- 2026-12-27: P2 built: `strata dns diff`. No `[ZONE]...` (each file's zone picks the declared one, `--against`
  repeatable), no `--format` (`-o json`), `--exit-code` gives `3`, not `1`. The zone-file reader is shared with import
  (`read_zone_file()`).
- 2026-12-27: P1 built: `strata dns import`, `--output-path` instead of `--output` (taken by `-o console|json`),
  `--zone` first in the zone's order, a record outside the zone an error. `dnspython` installed locally from a wheel.
- 2026-12-27: Zone files through `dnspython`, a normal dependency, instead of a reader of our own; `$INCLUDE`
  refused on import. Open: the package is not on the local ProGet feed yet.
- 2026-12-27: Created. Commands as a `strata dns` group; zone files only, no host CSV; nothing in `strata build`,
  since a build resolves no value; phases import, diff, export.
