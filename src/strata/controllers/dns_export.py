#!/usr/bin/env python3
"""Write the zones a deployment declares as zone files — `strata dns export` (docs/work/dns-import-export.md, P3).

Values are resolved as `strata dns diff` resolves them: from the documents alone (`token_values()`). A record that
needs a store, a secret or a step's output stops the export, named: a zone file with a hole in it is worse than
none.

Each zone becomes one RFC 1035 zone file: `$ORIGIN` and `$TTL` at the top, every name in full with its trailing dot
so the file reads the same wherever it is loaded, a TTL only on a record that sets its own. No SOA, and no `NS` for
the zone itself unless the document declares it: the host adds its own. Every record's data goes through
`dnspython`, so a value that is not a valid record (an `A` that is not an address) is refused here, not at the host.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

import dns.exception
import dns.name
import dns.rdata
import dns.rdataclass
import dns.rdatatype
from dns.rdtypes.ANY.TXT import TXT

from strata.controllers.dns_diff import DeclaredZone, declared_zones, resolve_tokens, token_values
from strata.controllers.solution_context import SolutionContext
from strata.models.dns_model import DnsRecordModel, DnsRecordType, dns_domain_key, dns_owner_key
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError, ValidationError

#: Types whose value is one host name, written in full with a trailing dot.
_HOST_TYPES = frozenset({DnsRecordType.CNAME, DnsRecordType.NS, DnsRecordType.PTR})

#: The longest string one TXT character-string holds (RFC 1035 3.3).
_TXT_CHUNK = 255


@dataclass(frozen=True)
class ZoneExport:
    """One zone, written as a zone file."""

    #: The zone's domain, without a trailing dot.
    zone: str
    #: The `kind: dns` document that declares it.
    document: str
    #: The zone file's text.
    text: str
    #: How many records it holds.
    record_count: int


def export_deployment_zones(
    context: SolutionContext, deployment: str, zones: Sequence[str] = (), *, now: datetime | None = None
) -> list[ZoneExport]:
    """Write each zone `deployment` declares, or the ones named in `zones`, as a zone file.

    Args:
        context: The loaded solution.
        deployment: The deployment whose `kind: dns` documents are written.
        zones: The zones to write, by domain; every declared zone when empty.
        now: When the export runs, for the comment at the top of each file.

    Raises:
        UsageError: `deployment` is not a deployment, has no workspace or declares no zone, or a name in `zones` is
            not one it declares.
        ValidationError: A record's value cannot be resolved from the documents, or is not a valid record.
    """
    declared = declared_zones(context, deployment)
    if not declared:
        raise UsageError(f"Deployment '{deployment}' declares no DNS zone: its workspace lists no dns_zones.")
    chosen = _choose(declared, zones, deployment)
    values = token_values(context, deployment)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M UTC")

    exports: list[ZoneExport] = []
    problems = Diagnostics()
    for zone in chosen:
        lines, count = _zone_lines(zone, values, problems)
        header = [
            f"; {dns_domain_key(zone.zone.name)}, from dns/{zone.document} for deployment {deployment}",
            f"; written by strata dns export, {stamp}. No SOA and no zone NS: the DNS host adds its own.",
        ]
        exports.append(
            ZoneExport(
                zone=dns_domain_key(zone.zone.name),
                document=zone.document,
                text="\n".join([*header, *lines]) + "\n",
                record_count=count,
            )
        )
    if problems.errors:
        raise ValidationError(problems, "A record cannot be written to a zone file")
    return exports


def _choose(declared: dict[str, DeclaredZone], zones: Sequence[str], deployment: str) -> list[DeclaredZone]:
    if not zones:
        return list(declared.values())
    chosen: list[DeclaredZone] = []
    for name in zones:
        match = declared.get(dns_domain_key(name))
        if match is None:
            raise UsageError(
                f"Deployment '{deployment}' does not declare zone '{name}' (its zones: {', '.join(sorted(declared))})."
            )
        if match not in chosen:
            chosen.append(match)
    return chosen


def _zone_lines(declared: DeclaredZone, values: dict[str, str], problems: Diagnostics) -> tuple[list[str], int]:
    zone = declared.zone
    domain = dns_domain_key(zone.name)
    origin = dns.name.from_text(domain)
    zone_ttl = zone.ttl or 3600
    lines = [f"$ORIGIN {origin.to_text()}", f"$TTL {zone_ttl}"]
    count = 0
    for record in zone.records or []:
        where = f"dns/{declared.document}, zone '{domain}', record {record.name} {record.type.value}"
        value, unknown = resolve_tokens(record.value, values)
        if unknown:
            problems.error(
                f"{where}: {', '.join(unknown)} cannot be resolved from the documents (a store, a secret or a step's "
                "output); strata dns export writes no record it cannot know.",
                code="dns_export_unresolved",
            )
            continue
        try:
            rdata = _rdata(record, value)
        except (dns.exception.DNSException, ValueError) as error:
            problems.error(
                f"{where}: '{value}' is not a valid {record.type.value} record: {error}", code="dns_export_invalid"
            )
            continue
        owner = _owner(record.name, domain)
        ttl = "" if record.ttl is None or record.ttl == zone_ttl else f"{record.ttl}"
        lines.append("\t".join([owner, ttl, "IN", record.type.value, rdata.to_text()]))
        count += 1
    return lines, count


def _owner(name: str, domain: str) -> str:
    """A record's name in full, with the trailing dot."""
    relative = dns_owner_key(name, domain)
    return f"{domain}." if relative == "@" else f"{relative}.{domain}."


def _rdata(record: DnsRecordModel, value: str) -> dns.rdata.Rdata:
    """The record's data, checked by `dnspython`."""
    if record.type is DnsRecordType.TXT:
        data = value.encode("utf-8")
        chunks = [data[start : start + _TXT_CHUNK] for start in range(0, len(data), _TXT_CHUNK)] or [b""]
        return TXT(dns.rdataclass.IN, dns.rdatatype.TXT, chunks)
    text = value.strip()
    if record.type in _HOST_TYPES:
        text = _fqdn(text)
    elif record.type is DnsRecordType.MX:
        text = f"{_priority(record)} {_fqdn(text)}"
    elif record.type is DnsRecordType.SRV:
        parts = text.split()
        if len(parts) != 3:
            raise ValueError("an SRV value is 'weight port target'")
        text = f"{_priority(record)} {parts[0]} {parts[1]} {_fqdn(parts[2])}"
    return dns.rdata.from_text(
        dns.rdataclass.IN, dns.rdatatype.from_text(record.type.value), text, origin=dns.name.root, relativize=False
    )


def _fqdn(host: str) -> str:
    """A host name as a zone file needs it: in full, with the trailing dot. `kind: dns` writes host names in full."""
    return host if host.endswith(".") else f"{host}."


def _priority(record: DnsRecordModel) -> int:
    if record.priority is None:
        raise ValueError(f"an {record.type.value} record needs a priority")
    return record.priority
