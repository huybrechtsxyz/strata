# DNS (`kind: dns`)

DNS zones and records. A single file can declare multiple independently-tagged zones.

## Schema

- `spec.provider` — optional DNS provider name (e.g. `cloudflare`, `inwx`, `route53`) — documentation only
- `spec.zones[]`, each:
  - `name` — the domain name (e.g. `example.com`)
  - `ttl` — default TTL in seconds for records in this zone (default `3600`)
  - `records[]`, each `{name, type, value, ttl, priority, description, notes}`
    - `type` — `A`, `AAAA`, `CNAME`, `MX`, `TXT`, `SRV`, `NS`, `PTR`, `CAA`
    - `value` — a literal, or a `${var:}`/`${secret:}`/`${feature:}`/`${output:STEP.KEY}`/
      `${value:kind.name.path}` token
    - `name` — `@` for the zone itself, a short name (`www`, `_dmarc`), or the full name
      (`www.example.com`, with or without the trailing dot); passed to Terraform as written
    - `priority` — `0`–`65535`, lower is preferred; only valid for `MX`/`SRV` records
  - `configuration` — raw provisioner passthrough
  - `default_tags` / `custom_tags` — cloud tags
  - `custom` — free-form data

## Validation

- Within one zone, records are rejected if they exactly duplicate another
  record's `(name, type, value)`, or if a `CNAME` shares its `name` with any
  other record (including another `CNAME`) — invalid in DNS itself, not just
  a strata convention. Names are compared as DNS compares them: case is ignored,
  and `@`, the zone's domain and a full name (`www.example.com.`) mean the same
  as the short form. Values are compared as written. A record whose `value` still carries an unresolved
  `${...}` token is skipped for the duplicate-value check (its real value
  isn't known until build/deploy time).
- The same zone domain (`name`, case and a trailing dot ignored) declared by two or more documents produces a
  `strata validate` warning (`dns_zone_declared_twice`) — provisioning both
  will likely conflict depending on provider/apply order.

## Example

```yaml
apiVersion: strata.huybrechts.xyz/v2
kind: dns
meta:
  name: example-dns
spec:
  provider: cloudflare
  zones:
    - name: example.com
      ttl: 3600
      records:
        - name: "@"
          type: A
          value: "203.0.113.1"
        - name: www
          type: A
          value: "${var:PUBLIC_IP}"
      default_tags:
        environment: example
```

## Importing an existing zone

`strata dns import ZONE_FILE` reads a zone file and prints a `kind: dns` document for it, to commit after review.
The file is a `dig AXFR` capture or a DNS host's export:

```bash
dig AXFR example.com @ns1.dnshost.example > example.com.zone
strata dns import example.com.zone --provider inwx --output-path config/dns/example-com.yaml
```

- **The zone** is `--zone`, else the file's `$ORIGIN`, else its SOA. One zone per file; a record outside it is an
  error.
- **Names** become relative to the zone and lowercase: `@`, `www`, `_sip._tcp`. The file's order is kept.
- **TTL**: the zone's `ttl` is the one most records use; a record with another TTL keeps its own.
- **Values**: `MX` and `SRV` priority goes to `priority`; an `SRV` value is `weight port target`; a `TXT` record
  split into several strings (a DKIM key) is joined; host names lose their trailing dot; `CAA` is kept as written.
- **Left out, with a note**: the SOA, the zone's own `NS` records (`--include-ns` keeps them; a delegation's `NS`
  below the zone is kept), and types `kind: dns` does not model (`DS`, `TLSA`, `SSHFP`, `HTTPS`, `SVCB`, ...).
- `$INCLUDE` is refused. The document is validated before it is printed, so it passes `strata validate`.

The document goes to stdout, with the run's report on stderr, or to `--output-path` (an existing file is not
overwritten). `--name` sets `meta.name` (default: the zone, dots as dashes); `-o json` carries the document in
`data`.

## Comparing with the zone that is served

`strata dns diff DEPLOYMENT --against ZONE_FILE` compares the zones a deployment declares (its workspace's
`dns_zones`) with a zone file, record by record. Capture what the host serves with `dig AXFR`, or take its export:

```bash
dig AXFR example.com @ns1.dnshost.example > example.com.zone
strata dns diff app-prd --against example.com.zone --exit-code
```

```text
zone example.com  (dns/example-dns against example.com.zone)
  - old    A   192.0.2.99
  + ftp    A   192.0.2.30
  ~ @      MX  10 mail.example.com  (priority 10 declared, 20 in the file)
  ? api    A   ${output:network.public_ip}  (not compared)
  3 record(s) the same
```

- `-` is declared but not in the file, `+` is in the file but not declared, `~` is in both with another TTL or
  priority, `?` is not compared.
- **Values** are resolved from the documents alone, as `strata values tokens` resolves them. A record whose value
  needs a store, a secret or a step's output is `?`: nothing outside the solution is read.
- **Records match** as DNS compares them: names and host names without case or trailing dot, addresses in canonical
  form, `TXT` and `CAA` as written. A record without `ttl` has the zone's.
- **Left out**: the SOA, the zone's own `NS` records unless the document declares them, and types `kind: dns` does
  not model (noted with their count).
- Each file's zone (`$ORIGIN`, else its SOA, else `--zone`) picks the declared zone; `--against` is repeatable, one
  file per zone.
- The exit code is `0` whatever differs, as `git diff` does; with `--exit-code` it is `3` when a record is missing,
  extra or changed, so a scheduled pipeline fails on drift. `-o json` carries every list in `data.zones[]`.

## Writing zone files

`strata dns export DEPLOYMENT [ZONE]...` writes the zones a deployment declares as zone files, for a DNS host's
import screen, a backup or a review:

```bash
strata dns export app-prd example.com > example.com.zone
strata dns export app-prd --output-dir zones/
```

- Each file has `$ORIGIN` and `$TTL` at the top and every name in full with its trailing dot. A record has a TTL only
  when it sets its own. Host names in values are written in full: `mail.example.com` becomes `mail.example.com.`.
- No SOA, and no `NS` for the zone itself unless the document declares it: the host adds its own.
- Values are resolved as `strata dns diff` resolves them. A record that needs a store, a secret or a step's output
  stops the export (exit `3`) and is named: no file is written with a hole in it. So does a value that is not a valid
  record, such as an `A` that is not an address, or an `MX` without `priority`.
- One zone goes to stdout; more than one needs `--output-dir`, which writes `<zone>.zone` per zone and never
  replaces a file.

## Notes

- v1's `output_key` field (binding a record's value to a preceding deployment stage's provisioner
  output) was not ported as its own field — the same need is already met by `${output:STEP.KEY}`
  in `value`, as long as the zone is claimed by an owning execution step (directly via
  `dns_zones[]`, or indirectly through a claimed resource/topology — see
  [workspace](workspace.md)).
- Azure-style private DNS zones (VNet links, writing records into a pre-existing/externally-owned
  zone) are deliberately modeled via `configuration`, not dedicated fields — see
  [How To: Model Azure Private DNS Zones](../how-to/azure-private-dns-zones.md).
