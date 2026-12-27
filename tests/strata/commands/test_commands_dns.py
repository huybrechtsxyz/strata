#!/usr/bin/env python3
"""Tests for `strata dns import` (docs/work/dns-import-export.md, P1). Zones and addresses are made up."""

import json
from pathlib import Path

import yaml
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.models.dns_model import DnsModel

_ZONE = """\
$ORIGIN example.com.
$TTL 3600
@   IN SOA ns1.dnshost.example. hostmaster 2026010101 10800 3600 604800 3600
    IN NS  ns1.dnshost.example.
    IN A   192.0.2.10
    IN MX  10 mail.example.com.
www 300 IN CNAME @
"""


def _zone_file(tmp_path: Path, text: str = _ZONE) -> Path:
    path = tmp_path / "example.com.zone"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_document_is_the_only_thing_on_stdout(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli, ["dns", "import", str(_zone_file(tmp_path)), "--provider", "inwx"])

    assert result.exit_code == EXIT_SUCCESS, result.output
    document = yaml.safe_load(result.stdout)
    DnsModel.model_validate(document)
    assert document["spec"]["provider"] == "inwx"
    assert document["spec"]["zones"][0]["records"][0] == {"name": "@", "type": "A", "value": "192.0.2.10"}
    assert "Skipped the SOA record" in result.stderr


def test_output_path_writes_the_document(tmp_path: Path) -> None:
    target = tmp_path / "dns.yaml"

    result = CliRunner().invoke(cli, ["dns", "import", str(_zone_file(tmp_path)), "--output-path", str(target)])

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert yaml.safe_load(target.read_text(encoding="utf-8"))["meta"]["name"] == "example-com"
    assert "apiVersion" not in result.stdout


def test_output_path_does_not_overwrite_a_file(tmp_path: Path) -> None:
    target = tmp_path / "dns.yaml"
    target.write_text("keep me\n", encoding="utf-8")

    result = CliRunner().invoke(cli, ["dns", "import", str(_zone_file(tmp_path)), "--output-path", str(target)])

    assert result.exit_code == EXIT_USAGE
    assert target.read_text(encoding="utf-8") == "keep me\n"


def test_json_carries_the_document(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli, ["dns", "import", str(_zone_file(tmp_path)), "-o", "json"])

    assert result.exit_code == EXIT_SUCCESS, result.output
    envelope = json.loads(result.stdout)
    assert envelope["data"]["zone"] == "example.com"
    assert envelope["data"]["records"] == 3
    assert envelope["data"]["document"]["kind"] == "dns"


def test_a_missing_file_is_a_usage_error(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli, ["dns", "import", str(tmp_path / "missing.zone")])

    assert result.exit_code == EXIT_USAGE
    assert "Zone file not found" in result.stderr


def test_a_record_outside_the_zone_fails_validation(tmp_path: Path) -> None:
    path = _zone_file(
        tmp_path, "$ORIGIN example.com.\n$TTL 300\nwww IN A 192.0.2.1\nmail.example.net. IN A 192.0.2.2\n"
    )

    result = CliRunner().invoke(cli, ["dns", "import", str(path)])

    assert result.exit_code == EXIT_VALIDATION
    assert result.stdout.strip() == ""
    assert "'mail.example.net' is not in zone 'example.com'" in result.stderr
