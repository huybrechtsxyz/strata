# DNS Zone Files: Import, Diff and Export — Design

- Status: current — implemented. `strata dns import`, `strata dns diff` and `strata dns export` read and write RFC 1035
  zone files for `kind: dns` documents.
- Last updated: 2026-12-27

## Overview

A `kind: dns` document declares zones and records ([docs/config/dns.md](../config/dns.md)), and strata hands them to
the team's Terraform as `strata.dns` ([build-time-value-categories.md](build-time-value-categories.md)). Three things
around it were done by hand:

- **Bringing an existing zone in.** Writing the YAML from a host's records means dropping the SOA, shortening each
  name, writing the zone itself as `@`, moving an MX's preference to `priority` and keeping only the TTLs that differ
  from the zone's.
- **Seeing whether the zone that is served still matches the document.** Records added in a host's panel, or left
  behind after a service moved, go unnoticed.
- **Handing the zone to something that is not Terraform:** a host's import screen, a backup, a review.

The RFC 1035 zone file (master file) is the one format every DNS host and tool reads and writes: Cloudflare, Route 53
and Azure DNS import it, and `dig AXFR` prints one. The three commands work on that format only. A host's own CSV is
not read or written: it ties strata to one host and says nothing the zone file does not.

How to use them: [Bring an Existing DNS Zone into strata and Check It for Drift](../how-to/dns-zone-files.md).

## Current Design

### Commands

```
strata dns import ZONE_FILE [--zone DOMAIN] [--name NAME] [--provider NAME] [--include-ns] [--output-path PATH]
strata dns diff   DEPLOYMENT --against ZONE_FILE [--against ZONE_FILE]... [--zone DOMAIN] [--exit-code]
strata dns export DEPLOYMENT [ZONE]... [--output-dir DIR]
```

A noun group, as `integration`, `policy`, `values` and `graph` are
([ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md)), in
[dns_command.py](../../src/strata/commands/dns_command.py). `import` needs no solution; `diff` and `export` open it
for one deployment.

| Module                                                          | Owns                                                                  |
| --------------------------------------------------------------- | --------------------------------------------------------------------- |
| [dns_import.py](../../src/strata/controllers/dns_import.py)     | `read_zone_file()`, shared by all three; the mapping to `kind: dns`   |
| [dns_diff.py](../../src/strata/controllers/dns_diff.py)         | the declared zones, token values, record matching                     |
| [dns_export.py](../../src/strata/controllers/dns_export.py)     | writing a zone file from a declared zone                              |

### Reading and writing: `dnspython`

[`dnspython`](https://www.dnspython.org/) (ISC license, pure Python) is a normal dependency (`dnspython>=2.6,<3`).
It settles what a reader of our own would have to get right: `$ORIGIN`, `$TTL` and `$INCLUDE`, parentheses across
lines, quoted and split strings, escapes, relative and absolute names, a blank owner inheriting the previous one, and
the record data of every type. Strata keeps only the mapping to `DnsRecordModel` and its own messages.

`read_zone_file()` returns every record of the file, as `kind: dns` would write it, in the file's order:

- **The zone** is `--zone`, else the file's first `$ORIGIN`, else the owner of an SOA written in full (as `dig AXFR`
  prints it). One zone per file.
- **A record outside the zone is an error.** `dns.zone.from_text()` drops it without a word, so the reader is
  `dns.zonefile.Reader` with the root as its zone; relative names and the SOA are still read against the zone. Setting
  that reaches into `dnspython`'s reader, which is why the dependency is held below 3 and a test fails if it changes.
- **`$INCLUDE` is refused**: a file someone handed over does not get to pull in another file by path.
- A `CNAME` beside another record is refused by `dnspython` while reading.

### `dns import`

Prints a `kind: dns` document for the file (or writes it with `--output-path`, never over an existing file). It
never changes a solution; the team reviews and commits the YAML.

- **Names** are relative to the zone and lowercase: `@`, `www`, `import.finance`. The file's order is kept.
- **TTL**: the zone's `ttl` is the most common record TTL, so the fewest records carry one.
- **Values**: `MX` preference and `SRV` priority to `priority`; an `SRV` value is `weight port target`; the strings of
  one `TXT` record are joined (a DKIM key is split at 255 characters in the file); host names lose their trailing dot;
  `CAA` as written.
- **Left out, with a note**: the SOA; the zone's own `NS` records unless `--include-ns` (a delegation's `NS` below the
  zone is kept); types the model has no member for (`DS`, `TLSA`, `SSHFP`, `HTTPS`, `SVCB`), with their count.
- **Validated** through `DnsModel` before it is printed, so an import never prints YAML `strata validate` refuses.

### `dns diff`

Compares the zones a deployment declares (its workspace's `dns_zones`) with zone files, record by record.

- **The declared side** resolves value tokens from the documents alone, from the same rows as `strata values tokens`
  (`token_rows()`): no store is asked, and a secret's value is never used. A record whose value needs a store, a
  secret, a `${value:}` reference or a step's output is *not compared*, with its tokens, instead of failing the diff.
- **Which zone**: each file's zone picks the declared one, so `--against` is repeatable, one file per zone. A file
  whose zone the deployment does not declare is a usage error naming the zones it does.
- **Records match** on name, type and value as DNS compares them: names through `dns_owner_key()`, host names in
  values without case or trailing dot, `A`/`AAAA` addresses in canonical form, `TXT` and `CAA` as written. A record
  without `ttl` has the zone's. A matched pair with another TTL or priority is *changed*.
- **Left out**: the SOA, the zone's own `NS` unless the document declares any, and unmodeled types (noted).
- **Output**: `-` missing from the file, `+` extra in it, `~` changed, `?` not compared; `-o json` carries the lists in
  `data.zones[]`.
- **Exit code**: `0` whatever differs, as `git diff`; with `--exit-code`, `3` when a record is missing, extra or
  changed. Records not compared are not a difference.

### `dns export`

Writes each zone a deployment declares (or the `ZONE`s named) as a zone file: `$ORIGIN` and `$TTL` at the top, every
name in full with its trailing dot, a TTL only on a record that sets its own, no SOA, no zone `NS` unless declared.

- **Values** are resolved as `dns diff` resolves them. A record that needs a store, a secret or a step's output stops
  the export, named (exit `3`): a zone file with a hole in it is worse than none.
- **Checked by `dnspython`**: every record's data is built through it, so a value that is not a valid record (an `A`
  that is not an address, an `MX` without `priority`) stops the export the same way.
- **Host names in values are written in full** (`mail.example.com.`), since `kind: dns` writes them without the dot.
- **A `TXT` value over 255 characters** is split into 255-byte strings.
- **Where it goes**: one zone to stdout; several need `--output-dir`, which writes `<zone>.zone` per zone and never
  replaces a file.

### Out of scope

- **A zone file from `strata build`.** A build never resolves a value token: DNS values are resolved at deploy, where
  secrets and earlier steps' outputs exist ([build-command.md](build-command.md), "What a build does"). A zone file
  written at build would hold `${var:PUBLIC_IP}`, and the build already carries the zones to Terraform. Applying DNS
  from a zone file, for a host with no Terraform provider, would be a deploy step, if someone needs it.
- Further ideas (more record types, asking a name server directly, importing into an existing document, several zones
  in one file) are in `editor-and-cli-ideas.md` (work doc).

## Related Decisions

- [ADR-0005](../decisions/0005-dns-model-design-decisions.md): the `kind: dns` model these commands read and write.
- [ADR-0002](../decisions/0002-requirement-interface-injection-grant-lessons-from-v1.md): a record's `value` is a
  literal or value tokens, which is why diff and export resolve per deployment.
- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md): a subject becomes a command group.

## History

- **Zone files, not a host's CSV.** The zone file is what every host imports and `dig AXFR` prints; a host's CSV
  (`name,ttl,type,content,prio`, full names, `prio` on every row) would tie strata to that host.
- **`dnspython`, not a reader of our own.** The format's corners ($INCLUDE, parentheses, escapes, split strings, every
  type's data) are what a hand-written reader gets wrong; `dnspython` is the reference library and small.
- **The reader keeps records outside the zone.** `dns.zone.from_text()` silently drops them, which would make an
  import look complete when it is not; found while testing, and turned into an error.
- **A `strata dns` group**, not top-level `import`/`export`: only DNS has a standard interchange format, and the group
  leaves room for DNS-only commands.
- **Taking an existing zone in by hand** found two model bugs (MX priority `0` rejected; `www` and
  `www.example.com.` not seen as one name), fixed before this work; import now writes what was done by hand.
- **`--zone` comes first** in finding the zone, not last: it is the only way to read a file with neither `$ORIGIN`
  nor an SOA, and an explicit flag should win.
- **Diff has no `[ZONE]...` argument and no `--format`**: a file's own zone already picks the declared zone, and
  `-o json` already gives the structured output.
- **`--exit-code` exits `3`, not `git diff`'s `1`**: in strata `1` is a system failure, and `3` is what
  `deploy status --check` gives for drift.
- **Export writes one file per zone** (`--output-dir`), not one `--output` path: a zone file holds one zone.
- **`--output-path`, not `--output`**, on import: `-o`/`--output` is the global console/json choice.
