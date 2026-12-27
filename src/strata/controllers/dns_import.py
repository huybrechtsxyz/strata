#!/usr/bin/env python3
"""Read a zone file into a `kind: dns` document — `strata dns import` (docs/work/dns-import-export.md).

The zone file is read by `dnspython`, which handles the format: `$ORIGIN` and `$TTL`, parentheses across lines,
quoted and split strings, escapes, relative and absolute names, and a blank owner inheriting the previous one.
This module keeps only the mapping from its records to `DnsRecordModel`, and its own messages.

The result is a plain mapping, validated through `DnsModel` before it is returned, so an import never hands back
a document that `strata validate` would refuse. Nothing here writes a file or touches a solution.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import dns.exception
import dns.name
import dns.rdataclass
import dns.rdatatype
import dns.rrset
import dns.tokenizer
import dns.zonefile
from pydantic import ValidationError as PydanticValidationError

from strata.models.common_models import PlatformKind, PlatformVersion
from strata.models.dns_model import DnsModel, DnsRecordType, dns_domain_key, dns_owner_key
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError, ValidationError

#: The record types `kind: dns` models, by their DNS type code.
_MODELED_TYPES: dict[int, DnsRecordType] = {
    dns.rdatatype.RdataType.make(member.value): member for member in DnsRecordType
}

#: Types whose value is one host name, written without its trailing dot.
_HOST_TYPES = frozenset({DnsRecordType.CNAME, DnsRecordType.NS, DnsRecordType.PTR})

#: `$ORIGIN example.com.` — the first one in the file names the zone when `--zone` is not given.
_ORIGIN_LINE = re.compile(r"^\$ORIGIN\s+(\S+)", re.IGNORECASE | re.MULTILINE)

#: The owner of an SOA written with an absolute name, as `dig AXFR` prints it:
#: `example.com.  86400  IN  SOA  ns1.dnshost.example. ...`.
_SOA_LINE = re.compile(
    r"^(\S+\.)\s+(?:\d+\s+)?(?:IN\s+)?(?:\d+\s+)?SOA\s",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass
class ZoneImport:
    """What an import produced: the document, and what it left out or changed."""

    #: The zone's domain, without a trailing dot.
    zone: str
    #: The `kind: dns` document, in the order the YAML should print it.
    document: dict[str, Any]
    #: How many records the document holds.
    record_count: int
    #: Skipped records and other notes, never errors.
    diagnostics: Diagnostics = field(default_factory=Diagnostics)


def import_zone_text(
    text: str,
    *,
    source: str = "<zone file>",
    zone: str | None = None,
    name: str | None = None,
    provider: str | None = None,
    include_ns: bool = False,
) -> ZoneImport:
    """Turn the text of a zone file into a validated `kind: dns` document.

    Args:
        text: The zone file's content.
        source: The file's name, for messages.
        zone: The zone's domain. Taken from the file's first `$ORIGIN`, else its SOA, when omitted.
        name: The document's `meta.name`. Derived from the zone (`example.com` -> `example-com`) when omitted.
        provider: The document's `spec.provider`, left out when omitted.
        include_ns: Keep the zone's own `NS` records, which the DNS host normally owns.

    Returns:
        The document and the notes about what was skipped.

    Raises:
        UsageError: No zone could be found, or the file does not parse.
        ValidationError: The records do not make a valid `kind: dns` document.
    """
    zone_file = read_zone_file(text, source=source, zone=zone)
    domain = zone_file.zone

    diagnostics = Diagnostics()
    records: list[dict[str, Any]] = []
    ttls: list[int] = []
    skipped: Counter[str] = Counter()
    soa_skipped = False
    ns_skipped = 0
    for record in zone_file.records:
        if record.type == "SOA":
            soa_skipped = True
            continue
        if record.type == "NS" and record.name == "@" and not include_ns:
            ns_skipped += 1
            continue
        if not record.modeled:
            skipped[record.type] += 1
            continue
        entry: dict[str, Any] = {"name": record.name, "type": record.type, "value": record.value}
        if record.priority is not None:
            entry["priority"] = record.priority
        records.append(entry)
        ttls.append(record.ttl)

    if soa_skipped:
        diagnostics.info("Skipped the SOA record: the DNS host writes its own.", code="dns_import_soa_skipped")
    if ns_skipped:
        diagnostics.info(
            f"Skipped {ns_skipped} NS record(s) of the zone itself: the DNS host owns them. "
            "Pass --include-ns to keep them.",
            code="dns_import_ns_skipped",
        )
    for type_text, count in sorted(skipped.items()):
        diagnostics.warning(
            f"Skipped {count} {type_text} record(s): kind: dns has no {type_text} type yet.",
            code="dns_import_type_unsupported",
        )

    zone_ttl = _most_common(ttls)
    for written, ttl in zip(records, ttls, strict=True):
        if ttl != zone_ttl:
            written["ttl"] = ttl

    zone_entry: dict[str, Any] = {"name": domain}
    if zone_ttl is not None:
        zone_entry["ttl"] = zone_ttl
    if records:
        zone_entry["records"] = records
    spec: dict[str, Any] = {}
    if provider:
        spec["provider"] = provider
    spec["zones"] = [zone_entry]
    document: dict[str, Any] = {
        "apiVersion": PlatformVersion.v2.value,
        "kind": PlatformKind.DNS.value,
        "meta": {"name": name or document_name(domain)},
        "spec": spec,
    }
    _validate(document, source)
    return ZoneImport(zone=domain, document=document, record_count=len(records), diagnostics=diagnostics)


@dataclass(frozen=True)
class FileRecord:
    """One record of a zone file, as `kind: dns` would write it."""

    #: Relative to the zone and lowercase: `@`, `www`, `_sip._tcp`.
    name: str
    #: The DNS type as text: `A`, `MX`, `SOA`, `DS`...
    type: str
    #: The value as `kind: dns` holds it for a modeled type (see `_value_of()`); the record's text otherwise.
    value: str
    ttl: int
    #: `MX` preference or `SRV` priority.
    priority: int | None = None
    #: Whether `kind: dns` has this type.
    modeled: bool = True


@dataclass(frozen=True)
class ZoneFile:
    """A zone file, read: its zone and every record in it, in the file's order."""

    #: The zone's domain, without a trailing dot.
    zone: str
    records: list[FileRecord]


def read_zone_file(text: str, *, source: str = "<zone file>", zone: str | None = None) -> ZoneFile:
    """Read every record of a zone file, the SOA and the zone's own `NS` included, for import and diff.

    Args:
        text: The zone file's content.
        source: The file's name, for messages.
        zone: The zone's domain. Taken from the file's first `$ORIGIN`, else its SOA, when omitted.

    Raises:
        UsageError: No zone could be found, or the file does not parse.
        ValidationError: A record is outside the zone.
    """
    domain = _zone_domain(text, zone, source)
    origin = dns.name.from_text(domain)
    rrsets = _read_rrsets(text, origin, source)

    outside = sorted(
        {rrset.name.to_text(omit_final_dot=True) for rrset in rrsets if not rrset.name.is_subdomain(origin)}
    )
    if outside:
        diagnostics = Diagnostics()
        for owner in outside:
            diagnostics.error(
                f"{source}: '{owner}' is not in zone '{domain}'. A zone file holds one zone; "
                "check --zone, or split the file.",
                code="dns_import_outside_zone",
            )
        raise ValidationError(diagnostics, f"{source} has records outside zone '{domain}'")

    records: list[FileRecord] = []
    for rdataset in rrsets:
        owner = dns_owner_key(rdataset.name.to_text(), domain)
        type_text = dns.rdatatype.to_text(rdataset.rdtype)
        record_type = _MODELED_TYPES.get(rdataset.rdtype)
        for rdata in rdataset:
            if record_type is None:
                records.append(FileRecord(owner, type_text, rdata.to_text(), rdataset.ttl, modeled=False))
                continue
            value = _value_of(record_type, rdata)
            records.append(FileRecord(owner, type_text, value["value"], rdataset.ttl, value.get("priority")))
    return ZoneFile(zone=domain, records=records)


def document_name(domain: str) -> str:
    """A `meta.name` for a zone: `example.com` -> `example-com`, `Sub.Example.com.` -> `sub-example-com`."""
    name = re.sub(r"[^a-z0-9_-]+", "-", dns_domain_key(domain)).strip("-")
    return name if name[:1].isalpha() else f"zone-{name}"


def _zone_domain(text: str, zone: str | None, source: str) -> str:
    """The zone's domain: `--zone`, else the file's first `$ORIGIN`, else the owner of an SOA written in full."""
    for candidate in (zone, *_first_match(_ORIGIN_LINE, text), *_first_match(_SOA_LINE, text)):
        if candidate and dns_domain_key(candidate) not in ("", "@"):
            return dns_domain_key(candidate)
    raise UsageError(f"{source} names no zone: it has no $ORIGIN and no SOA. Give the zone with --zone.")


def _read_rrsets(text: str, origin: dns.name.Name, source: str) -> list[dns.rrset.RRset]:
    """Every record in the file, as absolute names, in the file's order.

    `dns.zone.from_text()` would read the file too, but drops a record outside the zone without a word. Here the
    reader's zone is the root, so nothing is dropped and the caller names what is outside; relative names and
    the SOA are still read against `origin`. `$INCLUDE` is refused: a file someone handed over does not get to
    pull in another file by path.

    Setting `Reader.zone_origin` reaches into `dnspython`'s reader, which has no option for it; the dependency
    is held below 3, and `test_a_record_outside_the_zone_is_an_error_not_dropped` fails if a release changes it.
    """
    manager = dns.zonefile.RRSetsReaderManager(origin, False, dns.rdataclass.IN)
    try:
        with manager.writer(True) as transaction:  # type: ignore[no-untyped-call]
            reader = dns.zonefile.Reader(
                dns.tokenizer.Tokenizer(text, source), dns.rdataclass.IN, transaction, allow_include=False
            )
            reader.zone_origin = dns.name.root
            reader.read()
    except (dns.exception.DNSException, ValueError) as error:
        raise UsageError(f"{source} is not a zone file strata can read: {_reason(error)}") from error
    return manager.rrsets


def _first_match(pattern: re.Pattern[str], text: str) -> tuple[str, ...]:
    match = pattern.search(text)
    return (match.group(1),) if match else ()


def _value_of(record_type: DnsRecordType, rdata: Any) -> dict[str, Any]:
    """The `value`, and the `priority` for MX and SRV, of one record."""
    if record_type is DnsRecordType.MX:
        return {"value": _host(rdata.exchange), "priority": rdata.preference}
    if record_type is DnsRecordType.SRV:
        return {"value": f"{rdata.weight} {rdata.port} {_host(rdata.target)}", "priority": rdata.priority}
    if record_type is DnsRecordType.TXT:
        # One record may be split into several strings (a DKIM key at 255 characters): the record is their join.
        return {"value": b"".join(rdata.strings).decode("utf-8", errors="backslashreplace")}
    if record_type in _HOST_TYPES:
        return {"value": _host(rdata.target)}
    return {"value": rdata.to_text()}


def _host(name: dns.name.Name) -> str:
    """A host name as teams write it in `kind: dns`: as the file has it, without the trailing dot."""
    return name.to_text(omit_final_dot=True)


def _most_common(ttls: list[int]) -> int | None:
    """The TTL most records use; the first one seen wins a tie."""
    if not ttls:
        return None
    counts = Counter(ttls)
    best = max(counts.values())
    return next(ttl for ttl in ttls if counts[ttl] == best)


def _validate(document: dict[str, Any], source: str) -> None:
    """Refuse a document `strata validate` would refuse, saying which record is wrong."""
    try:
        DnsModel.model_validate(document)
    except PydanticValidationError as error:
        diagnostics = Diagnostics()
        for problem in error.errors():
            location = ".".join(str(part) for part in problem["loc"])
            diagnostics.error(
                f"{source}: the imported document is not valid at {location}: {problem['msg']}",
                code="dns_import_invalid",
            )
        raise ValidationError(diagnostics, f"{source} does not make a valid kind: dns document") from error


def _reason(error: BaseException) -> str:
    text = str(error).strip()
    return text or type(error).__name__
