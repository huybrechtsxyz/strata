#!/usr/bin/env python3
"""Tests for how `strata dns diff` compares values and resolves tokens (docs/work/dns-import-export.md, P2).

The whole command, on a solution, is tested in tests/strata/commands/test_commands_dns.py. Zones and addresses
here are made up (RFC 2606, RFC 5737, RFC 3849).
"""

import pytest

from strata.controllers.dns_diff import DiffRecord, _key, resolve_tokens


@pytest.mark.parametrize(
    ("record_type", "declared", "served"),
    [
        ("CNAME", "example.com", "EXAMPLE.COM."),
        ("MX", "mail.example.com", "mail.example.com."),
        ("NS", "ns1.example.net", "NS1.EXAMPLE.NET."),
        ("PTR", "host.example.com", "host.example.com."),
        ("SRV", "60 5060 sip.example.com", "60 5060 SIP.example.com."),
        ("AAAA", "2001:DB8::10", "2001:db8:0:0:0:0:0:10"),
        ("A", "192.0.2.10", "192.0.2.10"),
    ],
)
def test_values_are_compared_as_dns_compares_them(record_type: str, declared: str, served: str) -> None:
    assert _key(DiffRecord("www", record_type, declared)) == _key(DiffRecord("www", record_type, served))


@pytest.mark.parametrize(
    ("record_type", "declared", "served"),
    [
        ("TXT", "v=spf1 -all", "V=SPF1 -all"),
        ("CAA", '0 issue "letsencrypt.org"', '0 issue "LetsEncrypt.org"'),
        ("A", "192.0.2.10", "192.0.2.11"),
    ],
)
def test_txt_and_caa_are_compared_as_written(record_type: str, declared: str, served: str) -> None:
    assert _key(DiffRecord("@", record_type, declared)) != _key(DiffRecord("@", record_type, served))


def test_a_token_the_documents_hold_is_substituted() -> None:
    assert resolve_tokens("${var:PUBLIC_IP}", {"var:PUBLIC_IP": "192.0.2.10"}) == ("192.0.2.10", [])


def test_a_token_the_documents_do_not_hold_is_listed_once() -> None:
    value = "${output:network.ip} ${output:network.ip} ${var:KNOWN}"

    assert resolve_tokens(value, {"var:KNOWN": "x"}) == (value, ["${output:network.ip}"])


def test_an_escaped_token_stands_for_itself() -> None:
    assert resolve_tokens("v=$${literal} ${var:A}", {"var:A": "1"}) == ("v=${literal} 1", [])
