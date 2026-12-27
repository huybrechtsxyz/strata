#!/usr/bin/env python3
"""Compare the zones a deployment declares with zone files — `strata dns diff` (docs/work/dns-import-export.md, P2).

The declared side is the deployment's `kind: dns` documents, through its workspace's `dns_zones`, with each record's
value tokens resolved from the documents alone, as `strata values tokens` resolves them (`token_rows()`): no store
is asked. A record whose value needs a store, a secret, a `${value:}` reference or a step's output cannot be known
offline, so it is listed as *not compared*, with its tokens, instead of failing the diff.

The file side is any zone file (`dig AXFR`, a host's export), read as `strata dns import` reads it
(`read_zone_file()`).

Records match on name, type and value as DNS compares them: names through `dns_owner_key()`, host names in values
case- and trailing-dot-insensitive, addresses in their canonical form, `TXT` and `CAA` values as written. A matched
pair that differs in TTL or priority is *changed*. The SOA, and the zone's own `NS` records unless the document
declares any, are left out of the comparison: the DNS host owns them.
"""

import ipaddress
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from strata.controllers.dns_import import FileRecord, ZoneFile
from strata.controllers.solution_context import SolutionContext
from strata.controllers.token_catalog import token_rows
from strata.controllers.value_controller import resolve_deployment_workspace
from strata.models.common_models import PlatformKind
from strata.models.dns_model import DnsModel, DnsRecordType, DnsZoneModel, dns_domain_key, dns_owner_key
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError
from strata.utils.value_tokens import VALUE_TOKEN_PATTERN, extract_value_tokens

#: Types whose value is one host name, compared case- and trailing-dot-insensitive.
_HOST_TYPES = frozenset({"CNAME", "NS", "PTR", "MX"})

#: A value token, or an escaped `$${...}` that stands for the literal `${...}`.
_SUBSTITUTION = re.compile(r"\$\$(?P<escaped>\{[^}]*\})|" + VALUE_TOKEN_PATTERN.pattern)


@dataclass(frozen=True)
class DiffRecord:
    """One record on either side, as it is shown."""

    name: str
    type: str
    value: str
    ttl: int | None = None
    priority: int | None = None

    def as_dict(self) -> dict[str, Any]:
        """The JSON form, leaving out what the record does not set."""
        data: dict[str, Any] = {"name": self.name, "type": self.type, "value": self.value}
        if self.ttl is not None:
            data["ttl"] = self.ttl
        if self.priority is not None:
            data["priority"] = self.priority
        return data


@dataclass(frozen=True)
class ChangedRecord:
    """A record on both sides whose TTL or priority differs."""

    declared: DiffRecord
    file: DiffRecord
    #: What differs: `ttl`, `priority`.
    fields: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        """The JSON form."""
        return {"declared": self.declared.as_dict(), "file": self.file.as_dict(), "fields": list(self.fields)}


@dataclass(frozen=True)
class NotCompared:
    """A declared record whose value cannot be known from the documents."""

    record: DiffRecord
    #: The tokens that need a store, a secret or a step's output, as written: `${output:infra.public_ip}`.
    tokens: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        """The JSON form."""
        return {**self.record.as_dict(), "tokens": list(self.tokens)}


@dataclass
class ZoneDiff:
    """One zone, declared and in a file, compared."""

    zone: str
    #: The `kind: dns` document that declares the zone.
    document: str
    #: The zone file, as given.
    file: str
    #: Declared, not in the file.
    missing: list[DiffRecord] = field(default_factory=list)
    #: In the file, not declared.
    extra: list[DiffRecord] = field(default_factory=list)
    changed: list[ChangedRecord] = field(default_factory=list)
    not_compared: list[NotCompared] = field(default_factory=list)
    #: How many records are the same on both sides.
    same: int = 0
    #: Record types in the file that `kind: dns` cannot declare, with their count; not compared.
    unsupported: dict[str, int] = field(default_factory=dict)

    @property
    def differs(self) -> bool:
        """Whether anything is missing, extra or changed. Records not compared are not a difference."""
        return bool(self.missing or self.extra or self.changed)

    def as_dict(self) -> dict[str, Any]:
        """The JSON form."""
        return {
            "zone": self.zone,
            "document": self.document,
            "file": self.file,
            "differs": self.differs,
            "same": self.same,
            "missing": [record.as_dict() for record in self.missing],
            "extra": [record.as_dict() for record in self.extra],
            "changed": [record.as_dict() for record in self.changed],
            "not_compared": [record.as_dict() for record in self.not_compared],
            "unsupported": dict(self.unsupported),
        }


@dataclass
class DnsDiff:
    """Every zone file given, compared with what the deployment declares."""

    deployment: str
    zones: list[ZoneDiff]
    diagnostics: Diagnostics = field(default_factory=Diagnostics)

    @property
    def differs(self) -> bool:
        """Whether any zone differs."""
        return any(zone.differs for zone in self.zones)


@dataclass(frozen=True)
class DeclaredZone:
    zone: DnsZoneModel
    document: str


def diff_deployment_zones(context: SolutionContext, deployment: str, files: Sequence[tuple[str, ZoneFile]]) -> DnsDiff:
    """Compare each zone file with the zone `deployment` declares for it.

    Args:
        context: The loaded solution.
        deployment: The deployment whose `kind: dns` documents are compared.
        files: Each zone file's name, as given, and its records.

    Raises:
        UsageError: `deployment` is not a deployment or has no workspace, or a file's zone is not one the deployment
            declares.
    """
    declared = declared_zones(context, deployment)
    values = token_values(context, deployment)
    result = DnsDiff(deployment=deployment, zones=[])
    for name, zone_file in files:
        match = declared.get(dns_domain_key(zone_file.zone))
        if match is None:
            known = ", ".join(sorted(declared)) or "none"
            raise UsageError(
                f"{name} holds zone '{zone_file.zone}', which deployment '{deployment}' does not declare "
                f"(its zones: {known})."
            )
        result.zones.append(_diff_zone(match, name, zone_file, values))

    for zone in result.zones:
        if zone.unsupported:
            listed = ", ".join(f"{count} {kind}" for kind, count in sorted(zone.unsupported.items()))
            result.diagnostics.info(
                f"{zone.file}: not compared, kind: dns has no type for them: {listed}.",
                code="dns_diff_type_unsupported",
            )
        if zone.not_compared:
            result.diagnostics.info(
                f"Zone '{zone.zone}': {len(zone.not_compared)} record(s) not compared: their value needs a store, "
                "a secret or a step's output, which strata dns diff does not read.",
                code="dns_diff_not_compared",
            )
    return result


def declared_zones(context: SolutionContext, deployment: str) -> dict[str, DeclaredZone]:
    """The zones the deployment's workspace lists in `dns_zones`, by domain as DNS compares it."""
    _, workspace = resolve_deployment_workspace(context, deployment)
    index = context.controller.index
    zones: dict[str, DeclaredZone] = {}
    for document_name in workspace.spec.dns_zones or []:
        entry = index.get(PlatformKind.DNS, document_name)
        if entry is None:
            continue
        document = cast(DnsModel, entry.model)
        for zone in document.spec.zones:
            zones.setdefault(dns_domain_key(zone.name), DeclaredZone(zone, document_name))
    return zones


def token_values(context: SolutionContext, deployment: str) -> dict[str, str]:
    """`kind:key` -> value, for every token the documents hold a value for. Never a secret's."""
    return {
        row.token: row.value
        for row in token_rows(context, [deployment])
        if row.value is not None and row.kind != "secret"
    }


def _diff_zone(declared: DeclaredZone, file_name: str, zone_file: ZoneFile, values: dict[str, str]) -> ZoneDiff:
    zone = declared.zone
    diff = ZoneDiff(zone=dns_domain_key(zone.name), document=declared.document, file=file_name)
    zone_ttl = zone.ttl or 3600

    wanted: list[DiffRecord] = []
    for declared_record in zone.records or []:
        shown = DiffRecord(
            name=dns_owner_key(declared_record.name, zone.name),
            type=declared_record.type.value,
            value=declared_record.value,
            ttl=declared_record.ttl or zone_ttl,
            priority=declared_record.priority,
        )
        resolved, unknown = resolve_tokens(declared_record.value, values)
        if unknown:
            diff.not_compared.append(NotCompared(shown, tuple(unknown)))
            continue
        wanted.append(DiffRecord(shown.name, shown.type, resolved, shown.ttl, shown.priority))

    declares_zone_ns = any(
        record.type is DnsRecordType.NS and dns_owner_key(record.name, zone.name) == "@"
        for record in zone.records or []
    )
    unsupported: Counter[str] = Counter()
    found: list[DiffRecord] = []
    for file_record in zone_file.records:
        if file_record.type == "SOA" or (file_record.type == "NS" and file_record.name == "@" and not declares_zone_ns):
            continue
        if not file_record.modeled:
            unsupported[file_record.type] += 1
            continue
        found.append(_file_record(file_record))
    diff.unsupported = dict(unsupported)

    remaining = list(found)
    for record in wanted:
        match = next((candidate for candidate in remaining if _key(candidate) == _key(record)), None)
        if match is None:
            diff.missing.append(record)
            continue
        remaining.remove(match)
        changed = tuple(
            name
            for name, ours, theirs in (("ttl", record.ttl, match.ttl), ("priority", record.priority, match.priority))
            if ours != theirs
        )
        if changed:
            diff.changed.append(ChangedRecord(record, match, changed))
        else:
            diff.same += 1
    diff.extra = remaining
    return diff


def _file_record(record: FileRecord) -> DiffRecord:
    return DiffRecord(record.name, record.type, record.value, record.ttl, record.priority)


def _key(record: DiffRecord) -> tuple[str, str, str]:
    """What makes two records the same record, as DNS compares them."""
    return record.name, record.type, _comparable_value(record.type, record.value)


def _comparable_value(record_type: str, value: str) -> str:
    """The value as DNS compares it: host names without case or trailing dot, addresses in canonical form."""
    text = value.strip()
    if record_type in _HOST_TYPES:
        return dns_domain_key(text)
    if record_type == "SRV":
        parts = text.split()
        return " ".join([*parts[:-1], dns_domain_key(parts[-1])]) if parts else text
    if record_type in ("A", "AAAA"):
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            return text
    return text


def resolve_tokens(value: str, values: dict[str, str]) -> tuple[str, list[str]]:
    """`value` with every token the documents can resolve substituted, and the tokens they cannot."""
    unknown = [f"${{{kind}:{key}}}" for kind, key in extract_value_tokens(value) if f"{kind}:{key}" not in values]
    if unknown:
        return value, _unique(unknown)

    def substitute(match: re.Match[str]) -> str:
        if match.group("escaped") is not None:
            return f"${match.group('escaped')}"
        return values[f"{match.group('kind')}:{match.group('key')}"]

    return _SUBSTITUTION.sub(substitute, value), []


def _unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))
