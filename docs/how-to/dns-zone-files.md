# How To: Bring an Existing DNS Zone into strata and Check It for Drift

A team that adopts strata already has zones at a DNS host. This guide takes one of them into a `kind: dns` document
without typing the records by hand, then checks on a schedule that what the host serves still matches the document.
It ends with writing the zone back out, for a host's import screen or a backup.

Everything goes through the RFC 1035 zone file, the format every DNS host and tool reads and writes: `dig AXFR` prints
one, and Cloudflare, Route 53 and Azure DNS import one. The reference is
[docs/config/dns.md](../config/dns.md); the example zone is `example.com`.

## 1. Capture the zone

Ask the zone's primary name server for a zone transfer:

```bash
dig AXFR example.com @ns1.dnshost.example > example.com.zone
```

The transfer only works from an address the name server allows. Most hosts let you add one in their panel; allow
yours for this, and keep the list short: anyone allowed can read every record in the zone. Without a transfer, use
the host's own zone file export (often under "Export" or "BIND file") instead. A host's CSV is not a zone file and
strata does not read it.

## 2. Import it

```bash
strata dns import example.com.zone --provider inwx --output-path config/dns/example-com.yaml
```

```text
  info     Skipped the SOA record: the DNS host writes its own. [dns_import_soa_skipped]
  info     Skipped 2 NS record(s) of the zone itself: the DNS host owns them. Pass --include-ns to keep them. [dns_import_ns_skipped]
  warning  Skipped 1 DS record(s): kind: dns has no DS type yet. [dns_import_type_unsupported]
```

The document holds every other record, named relative to the zone (`@`, `www`, `_sip._tcp`), with the zone's `ttl`
set to the TTL most records use. `--provider` is the `spec.provider` your Terraform module expects; `--name` sets
`meta.name` (default `example-com`). Without `--output-path` the YAML goes to stdout. The import needs no solution and
changes none, and it never overwrites a file.

A record type the model does not have (`DS`, `TLSA`, `SSHFP`, `HTTPS`, `SVCB`) is left out with a warning. Keep it at
the host until the model has it.

## 3. Review the document

The document is the zone as served today. Before committing it, decide which values strata should own:

- **An address that comes from your infrastructure** is better as a token than a literal. Replace the `A` record's
  `192.0.2.10` with `${output:network.public_ip}` to point it at what a Terraform step produces, or with
  `${var:PUBLIC_IP}` to keep it per environment ([value tokens](../design/value-token-resolution.md)).
- **Records nobody can explain** (a verification `TXT` for a service you left, a `CNAME` to a host that is gone) are
  easier to delete now than later.
- **A long `TXT` value**, such as a DKIM key, arrives as one string: the zone file splits it at 255 characters, the
  import joins it.

## 4. Use it in a workspace

List the document in the workspace's `dns_zones`. A record with an `${output:}` token also needs the step that
produces the value to claim the zone:

```yaml
spec:
  dns_zones: [example-com]
  execution:
    - name: network
      provisioner: tf
      resources: [ra]
      dns_zones: [example-com]
```

Run `strata validate`. Your Terraform module receives the zone as `strata.dns`, as any `kind: dns` document.

## 5. Check the zone for drift

Records added in the host's panel, or left behind after a service moved, go unnoticed. Compare what is served with
what a deployment declares:

```bash
dig AXFR example.com @ns1.dnshost.example > example.com.zone
strata dns diff app-prd --against example.com.zone
```

```text
zone example.com  (dns/example-com against example.com.zone)
  - old    A   192.0.2.99
  + ftp    A   192.0.2.30
  ~ @      MX  10 mail.example.com  (priority 10 declared, 20 in the file)
  ? api    A   ${output:network.public_ip}  (not compared)
  3 record(s) the same
```

- `-` is declared but not served: the deploy that would add it has not run, or someone removed it at the host.
- `+` is served but not declared: added at the host. Declare it, or remove it there.
- `~` is in both, with another TTL or priority.
- `?` is not compared: its value needs a store, a secret or a step's output, and `dns diff` reads only the documents.

Names and host names are compared without case or trailing dot, so `WWW.example.com.` is `www`. The SOA and the
zone's own `NS` records are not compared. One `--against` per zone; give several to check several zones.

## 6. Fail a nightly pipeline on drift

With `--exit-code`, `dns diff` exits `3` when a record is missing, extra or changed, so a scheduled job fails without
reading its output. A GitHub Actions job on an Ubuntu runner, where `dig` is installed:

```yaml
on:
  schedule:
    - cron: "0 5 * * *"

jobs:
  dns-drift:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: astral-sh/setup-uv@v8.1.0
      - run: uv tool install "xyz-strata==<version>"  # the version your solution uses
      - run: dig AXFR example.com @ns1.dnshost.example > example.com.zone
      - run: strata dns diff app-prd --against example.com.zone --exit-code
```

The runner's address must be allowed to transfer the zone (step 1); a hosted runner's address changes, so a
self-hosted runner with a fixed one is often simpler. Install strata as
[Run strata in a CI pipeline](ci-deploy-pipeline.md#2-install-strata) shows. With `-o json`, `data.zones[]` carries
every list, to post or archive.

## 7. Write the zone out

To hand the zone to something that is not Terraform, such as another host's import screen, a backup or a review:

```bash
strata dns export app-prd example.com > example.com.zone
strata dns export app-prd --output-dir zones/
```

The file has `$ORIGIN` and `$TTL` at the top, every name in full, and no SOA: the host adds its own. Values are
resolved from the documents, so a record that needs a store, a secret or a step's output stops the export with its
name (exit `3`) rather than writing a file with a hole in it. For a zone with such records, capture it with
`dig AXFR` after the deploy instead: the host serves them resolved.
