#!/usr/bin/env python3
"""Tests for reading a zone file into a `kind: dns` document (docs/work/dns-import-export.md, P1).

Every zone here is made up: example.com and example.net (RFC 2606), addresses from 192.0.2.0/24 and
2001:db8::/32 (RFC 5737, RFC 3849).
"""

from typing import Any

import pytest

from strata.controllers.dns_import import document_name, import_zone_text
from strata.models.dns_model import DnsModel
from strata.utils.errors import UsageError, ValidationError

#: What `dig AXFR example.com @ns1.dnshost.example` prints: absolute names, comments, the SOA at both ends.
_AXFR = """\
; <<>> DiG 9.18.28 <<>> AXFR example.com @ns1.dnshost.example
;; global options: +cmd
example.com.\t\t86400\tIN\tSOA\tns1.dnshost.example. hostmaster.example.com. 2026010101 10800 3600 604800 3600
example.com.\t\t86400\tIN\tNS\tns1.dnshost.example.
example.com.\t\t86400\tIN\tNS\tns2.dnshost.example.
example.com.\t\t3600\tIN\tA\t192.0.2.10
example.com.\t\t3600\tIN\tAAAA\t2001:db8::10
example.com.\t\t3600\tIN\tMX\t0 mail.example.com.
example.com.\t\t3600\tIN\tMX\t10 backup.example.net.
example.com.\t\t3600\tIN\tTXT\t"v=spf1 include:_spf.example.net ~all"
www.example.com.\t300\tIN\tCNAME\texample.com.
default._domainkey.example.com. 3600 IN TXT "v=DKIM1; k=rsa; p=MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A" "MIIBCgKCAQEAexample"
_sip._tcp.example.com.\t3600\tIN\tSRV\t10 60 5060 sip.example.com.
example.com.\t\t3600\tIN\tCAA\t0 issue "letsencrypt.org"
sub.example.com.\t3600\tIN\tNS\tns.example.net.
sub.example.com.\t3600\tIN\tDS\t12345 13 2 ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789
10.2.0.192.in-addr.example.com. 3600 IN PTR host.example.com.
example.com.\t\t86400\tIN\tSOA\tns1.dnshost.example. hostmaster.example.com. 2026010101 10800 3600 604800 3600
;; Query time: 21 msec
"""

#: A hand-written zone: $ORIGIN and $TTL, an SOA across lines, a blank owner, a record with its own TTL.
_HAND_WRITTEN = """\
$ORIGIN example.com.
$TTL 3600
@   IN SOA ns1.dnshost.example. hostmaster (
        2026010101 ; serial
        10800 3600 604800 3600 )
    IN NS  ns1.dnshost.example.
    IN A   192.0.2.10
www 300 IN CNAME @
api     IN A   192.0.2.20
        IN A   192.0.2.21
"""


def _records(document: dict[str, Any]) -> list[dict[str, Any]]:
    return document["spec"]["zones"][0]["records"]


def _codes(result: Any) -> list[str]:
    return [item.code for item in result.diagnostics.items]


# --- the zone -----------------------------------------------------------------


def test_the_zone_comes_from_the_soa_of_an_axfr() -> None:
    result = import_zone_text(_AXFR)

    assert result.zone == "example.com"
    assert result.document["spec"]["zones"][0]["name"] == "example.com"
    assert result.document["meta"]["name"] == "example-com"


def test_the_zone_comes_from_origin_in_a_hand_written_file() -> None:
    assert import_zone_text(_HAND_WRITTEN).zone == "example.com"


def test_zone_names_the_zone_of_a_file_with_neither_origin_nor_soa() -> None:
    result = import_zone_text("$TTL 300\nwww IN A 192.0.2.1\n", zone="example.com.")

    assert result.zone == "example.com"
    assert _records(result.document) == [{"name": "www", "type": "A", "value": "192.0.2.1"}]


def test_a_file_that_names_no_zone_is_refused() -> None:
    with pytest.raises(UsageError, match="--zone"):
        import_zone_text("$TTL 300\nwww IN A 192.0.2.1\n", source="www.zone")


def test_a_zone_that_does_not_match_the_soa_is_refused() -> None:
    with pytest.raises(UsageError, match="not a zone file strata can read"):
        import_zone_text(_AXFR, zone="example.net")


def test_a_record_outside_the_zone_is_an_error_not_dropped() -> None:
    text = "$ORIGIN example.com.\n$TTL 300\nwww IN A 192.0.2.1\nmail.example.net. IN A 192.0.2.2\n"

    with pytest.raises(ValidationError) as caught:
        import_zone_text(text)

    messages = [item.message for item in caught.value.diagnostics.errors]
    assert any("'mail.example.net' is not in zone 'example.com'" in message for message in messages)


def test_include_is_refused() -> None:
    with pytest.raises(UsageError, match=r"\$INCLUDE"):
        import_zone_text("$INCLUDE other.zone\nwww IN A 192.0.2.1\n", zone="example.com")


def test_a_file_that_does_not_parse_is_refused() -> None:
    with pytest.raises(UsageError, match="not a zone file"):
        import_zone_text("$ORIGIN example.com.\n$TTL 300\nwww IN A not-an-address\n")


# --- names and order -----------------------------------------------------------------


def test_names_are_relative_to_the_zone_and_lowercase() -> None:
    text = "$ORIGIN example.com.\n$TTL 300\n@ IN A 192.0.2.1\nWWW IN A 192.0.2.2\nimport.finance IN A 192.0.2.3\n"

    names = [record["name"] for record in _records(import_zone_text(text).document)]

    assert names == ["@", "www", "import.finance"]


def test_a_blank_owner_inherits_the_previous_one_and_the_file_order_is_kept() -> None:
    records = _records(import_zone_text(_HAND_WRITTEN).document)

    assert [(record["name"], record["type"], record["value"]) for record in records] == [
        ("@", "A", "192.0.2.10"),
        ("www", "CNAME", "example.com"),
        ("api", "A", "192.0.2.20"),
        ("api", "A", "192.0.2.21"),
    ]


def test_document_name_turns_the_zone_into_a_platform_name() -> None:
    assert document_name("example.com") == "example-com"
    assert document_name("Sub.Example.com.") == "sub-example-com"
    assert document_name("1.example.com") == "zone-1-example-com"


def test_name_and_provider_are_written_when_given() -> None:
    document = import_zone_text(_HAND_WRITTEN, name="public-dns", provider="cloudflare").document

    assert document["meta"]["name"] == "public-dns"
    assert document["spec"]["provider"] == "cloudflare"


def test_provider_is_left_out_when_not_given() -> None:
    assert "provider" not in import_zone_text(_HAND_WRITTEN).document["spec"]


# --- TTL -----------------------------------------------------------------


def test_the_zone_ttl_is_the_one_most_records_use_and_others_keep_their_own() -> None:
    document = import_zone_text(_HAND_WRITTEN).document
    zone = document["spec"]["zones"][0]

    assert zone["ttl"] == 3600
    assert [record.get("ttl") for record in zone["records"]] == [None, 300, None, None]


# --- values -----------------------------------------------------------------


def test_record_values_follow_the_model() -> None:
    by_type: dict[str, list[dict[str, Any]]] = {}
    for record in _records(import_zone_text(_AXFR).document):
        by_type.setdefault(record["type"], []).append(record)

    assert by_type["A"] == [{"name": "@", "type": "A", "value": "192.0.2.10"}]
    assert by_type["AAAA"] == [{"name": "@", "type": "AAAA", "value": "2001:db8::10"}]
    assert by_type["MX"] == [
        {"name": "@", "type": "MX", "value": "mail.example.com", "priority": 0},
        {"name": "@", "type": "MX", "value": "backup.example.net", "priority": 10},
    ]
    assert by_type["SRV"] == [{"name": "_sip._tcp", "type": "SRV", "value": "60 5060 sip.example.com", "priority": 10}]
    assert by_type["CNAME"] == [{"name": "www", "type": "CNAME", "value": "example.com", "ttl": 300}]
    assert by_type["CAA"] == [{"name": "@", "type": "CAA", "value": '0 issue "letsencrypt.org"'}]
    assert by_type["PTR"] == [{"name": "10.2.0.192.in-addr", "type": "PTR", "value": "host.example.com"}]


def test_a_txt_record_split_into_strings_is_joined() -> None:
    txt = [record for record in _records(import_zone_text(_AXFR).document) if record["type"] == "TXT"]

    assert [record["value"] for record in txt] == [
        "v=spf1 include:_spf.example.net ~all",
        "v=DKIM1; k=rsa; p=MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAexample",
    ]


# --- what is skipped -----------------------------------------------------------------


def test_the_soa_and_the_zones_own_ns_are_skipped_with_a_note() -> None:
    result = import_zone_text(_AXFR)
    types = {(record["name"], record["type"]) for record in _records(result.document)}

    assert ("@", "SOA") not in types
    assert ("@", "NS") not in types
    assert "dns_import_soa_skipped" in _codes(result)
    assert "dns_import_ns_skipped" in _codes(result)


def test_a_delegation_ns_below_the_zone_is_kept() -> None:
    records = _records(import_zone_text(_AXFR).document)

    assert {"name": "sub", "type": "NS", "value": "ns.example.net"} in records


def test_include_ns_keeps_the_zones_own_ns() -> None:
    result = import_zone_text(_AXFR, include_ns=True)
    ns = [record["value"] for record in _records(result.document) if record["name"] == "@" and record["type"] == "NS"]

    assert ns == ["ns1.dnshost.example", "ns2.dnshost.example"]
    assert "dns_import_ns_skipped" not in _codes(result)


def test_a_type_the_model_has_no_member_for_is_skipped_with_a_warning() -> None:
    result = import_zone_text(_AXFR)

    assert [warning.message for warning in result.diagnostics.warnings] == [
        "Skipped 1 DS record(s): kind: dns has no DS type yet."
    ]
    assert all(record["type"] != "DS" for record in _records(result.document))
    assert result.diagnostics.ok


# --- validation -----------------------------------------------------------------


def test_the_document_is_a_valid_kind_dns_document() -> None:
    result = import_zone_text(_AXFR, provider="inwx")
    model = DnsModel.model_validate(result.document)

    assert model.spec.zones[0].name == "example.com"
    assert len(model.spec.zones[0].records or []) == result.record_count


def test_a_file_dns_itself_would_refuse_is_not_printed() -> None:
    text = "$ORIGIN example.com.\n$TTL 300\nwww IN CNAME example.net.\nwww IN A 192.0.2.1\n"

    with pytest.raises(UsageError, match="broken.zone is not a zone file strata can read: .*CNAME"):
        import_zone_text(text, source="broken.zone")


def test_an_invalid_name_is_refused() -> None:
    with pytest.raises(ValidationError):
        import_zone_text(_HAND_WRITTEN, name="Not A Name")
