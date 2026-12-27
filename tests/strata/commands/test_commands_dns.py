#!/usr/bin/env python3
"""Tests for `strata dns import`, `diff` and `export` (docs/design/dns-zone-files.md). Zones and addresses are made up."""

import json
from pathlib import Path

import yaml
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.controllers.dns_import import read_zone_file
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


# --- strata dns diff -----------------------------------------------------------------

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"

_WORKSPACE = (
    "  providers:\n    - p1\n"
    "  provisioners:\n    - name: tf\n      tool: terraform\n      source:\n        source_path: infra\n"
    "  execution:\n    - name: network\n      provisioner: tf\n      resources: [ra]\n      dns_zones: [example-dns]\n"
    "  resources:\n    - name: ra\n      resource: r1\n"
    "  dns_zones: [example-dns]\n"
)

_ENVIRONMENT = """  variables:
    - key: PUBLIC_IP
      store: constant
      value: 192.0.2.10
    - key: VAULT_IP
      store: environment
      value: VAULT_IP
"""

_DNS = """  provider: inwx
  zones:
    - name: example.com
      ttl: 3600
      records:
        - name: "@"
          type: A
          value: "${var:PUBLIC_IP}"
        - name: www
          type: CNAME
          value: example.com
          ttl: 300
        - name: "@"
          type: MX
          value: mail.example.com
          priority: 10
        - name: api
          type: A
          value: "${output:network.public_ip}"
        - name: vault
          type: A
          value: "${var:VAULT_IP}"
        - name: old
          type: A
          value: 192.0.2.99
        - name: "@"
          type: TXT
          value: "v=spf1 include:_spf.example.net ~all"
"""

#: What the host serves: www written in full and upper case (the same record), MX priority 20 (changed),
#: old gone (missing), ftp added (extra), a DS (not modeled), and the SOA and zone NS (left out).
_SERVED = """\
example.com.            86400 IN SOA  ns1.dnshost.example. hostmaster.example.com. 2026010101 10800 3600 604800 3600
example.com.            86400 IN NS   ns1.dnshost.example.
example.com.            3600  IN A    192.0.2.10
WWW.example.com.        300   IN CNAME EXAMPLE.COM.
example.com.            3600  IN MX   20 mail.example.com.
example.com.            3600  IN TXT  "v=spf1 include:_spf.example.net ~all"
ftp.example.com.        3600  IN A    192.0.2.30
sub.example.com.        3600  IN DS   12345 13 2 ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789
"""


def _write(root: Path, relative: str, kind: str, name: str, spec: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HEADER.format(kind=kind, name=name) + spec, encoding="utf-8")


def _solution(tmp_path: Path) -> Path:
    root = tmp_path / "sln"
    root.mkdir()
    (root / "strata.yaml").write_text(_HEADER.format(kind="solution", name="s") + "  {}\n", encoding="utf-8")
    (root / "infra").mkdir()
    (root / "infra" / "main.tf").write_text("# module\n", encoding="utf-8")
    _write(root, "provider.yaml", "provider", "p1", "  type: local\n  region: local\n")
    _write(
        root,
        "resource.yaml",
        "resource",
        "r1",
        "  provider_type: local\n  resource_type: server\n  category: compute\n  default_tags:\n    managed-by: strata\n",
    )
    _write(root, "workspace.yaml", "workspace", "main", _WORKSPACE)
    _write(root, "environments/prd.yaml", "environment", "prd", _ENVIRONMENT)
    _write(root, "dns/example.yaml", "dns", "example-dns", _DNS)
    _write(root, "deployments/prd.yaml", "deployment", "app-prd", "  workspace: main\n  environments: [prd]\n")
    return root


def _diff(tmp_path: Path, served: str = _SERVED, *args: str) -> tuple[int, dict]:
    root = _solution(tmp_path)
    zone_file = tmp_path / "example.com.zone"
    zone_file.write_text(served, encoding="utf-8")
    result = CliRunner().invoke(
        cli, ["dns", "diff", "app-prd", "--against", str(zone_file), "--path", str(root), "-o", "json", *args]
    )
    return result.exit_code, json.loads(result.stdout)


def _names(records: list[dict]) -> list[tuple[str, str]]:
    return [(record["name"], record["type"]) for record in records]


def test_diff_lists_missing_extra_and_changed_records(tmp_path: Path) -> None:
    code, envelope = _diff(tmp_path)

    assert code == EXIT_SUCCESS, envelope["diagnostics"]
    zone = envelope["data"]["zones"][0]
    assert (zone["zone"], zone["document"]) == ("example.com", "example-dns")
    assert _names(zone["missing"]) == [("old", "A")]
    assert _names(zone["extra"]) == [("ftp", "A")]
    assert zone["changed"] == [
        {
            "declared": {"name": "@", "type": "MX", "value": "mail.example.com", "ttl": 3600, "priority": 10},
            "file": {"name": "@", "type": "MX", "value": "mail.example.com", "ttl": 3600, "priority": 20},
            "fields": ["priority"],
        }
    ]
    assert zone["same"] == 3  # @ A (resolved from ${var:PUBLIC_IP}), www CNAME (case and dot ignored), TXT
    assert zone["unsupported"] == {"DS": 1}
    assert envelope["data"]["differs"] is True


def test_a_value_the_documents_cannot_resolve_is_not_compared(tmp_path: Path) -> None:
    zone = _diff(tmp_path)[1]["data"]["zones"][0]

    assert [(item["name"], item["tokens"]) for item in zone["not_compared"]] == [
        ("api", ["${output:network.public_ip}"]),
        ("vault", ["${var:VAULT_IP}"]),
    ]


def test_the_soa_and_zone_ns_are_not_extra(tmp_path: Path) -> None:
    zone = _diff(tmp_path)[1]["data"]["zones"][0]

    assert all(record["type"] not in ("SOA", "NS") for record in zone["extra"])


def test_exit_code_fails_on_a_difference(tmp_path: Path) -> None:
    code, envelope = _diff(tmp_path, _SERVED, "--exit-code")

    assert code == EXIT_VALIDATION
    assert any(item["code"] == "dns_diff_differs" for item in envelope["diagnostics"])


def test_exit_code_passes_when_the_zone_matches(tmp_path: Path) -> None:
    served = (
        _SERVED.replace("MX   20", "MX   10")
        .replace("ftp.example.com.", "old.example.com.")
        .replace("192.0.2.30", "192.0.2.99")
    )

    code, envelope = _diff(tmp_path, served, "--exit-code")

    assert code == EXIT_SUCCESS, envelope["diagnostics"]
    assert envelope["data"]["differs"] is False


def test_a_zone_the_deployment_does_not_declare_is_a_usage_error(tmp_path: Path) -> None:
    root = _solution(tmp_path)
    zone_file = tmp_path / "example.net.zone"
    zone_file.write_text("$ORIGIN example.net.\n$TTL 300\nwww IN A 192.0.2.1\n", encoding="utf-8")

    result = CliRunner().invoke(cli, ["dns", "diff", "app-prd", "--against", str(zone_file), "--path", str(root)])

    assert result.exit_code == EXIT_USAGE
    assert "does not declare" in result.stderr


def test_the_console_marks_each_difference(tmp_path: Path) -> None:
    root = _solution(tmp_path)
    zone_file = tmp_path / "example.com.zone"
    zone_file.write_text(_SERVED, encoding="utf-8")

    result = CliRunner().invoke(cli, ["dns", "diff", "app-prd", "--against", str(zone_file), "--path", str(root)])

    assert result.exit_code == EXIT_SUCCESS, result.output
    lines = result.stdout.splitlines()
    assert any(line.startswith("  - old") for line in lines)
    assert any(line.startswith("  + ftp") for line in lines)
    assert any(line.startswith("  ~ @") and "priority 10 declared, 20 in the file" in line for line in lines)
    assert any(line.startswith("  ? api") and "${output:network.public_ip}  (not compared)" in line for line in lines)


# --- strata dns export -----------------------------------------------------------------

_DKIM = "v=DKIM1; k=rsa; p=" + "A" * 300

#: Every value resolvable from the documents, every modeled type, a TTL override and a DKIM key over 255 characters.
_EXPORTABLE = f"""  zones:
    - name: example.com
      ttl: 3600
      records:
        - name: "@"
          type: A
          value: "${{var:PUBLIC_IP}}"
        - name: "@"
          type: AAAA
          value: "2001:db8::10"
        - name: www
          type: CNAME
          value: example.com
          ttl: 300
        - name: "@"
          type: MX
          value: mail.example.com
          priority: 0
        - name: _sip._tcp
          type: SRV
          value: 60 5060 sip.example.com
          priority: 10
        - name: "@"
          type: CAA
          value: '0 issue "letsencrypt.org"'
        - name: sub
          type: NS
          value: ns.example.net
        - name: 10.2.0.192.in-addr
          type: PTR
          value: host.example.com
        - name: default._domainkey
          type: TXT
          value: "{_DKIM}"
        - name: "@"
          type: TXT
          value: 'v=spf1 include:_spf.example.net "quoted" ~all'
    - name: example.net
      records:
        - name: www
          type: A
          value: 192.0.2.40
"""


def _exportable(tmp_path: Path) -> Path:
    root = _solution(tmp_path)
    _write(root, "dns/example.yaml", "dns", "example-dns", _EXPORTABLE)
    return root


def test_export_writes_one_zone_to_stdout(tmp_path: Path) -> None:
    root = _exportable(tmp_path)

    result = CliRunner().invoke(cli, ["dns", "export", "app-prd", "example.com", "--path", str(root)])

    assert result.exit_code == EXIT_SUCCESS, result.output
    lines = result.stdout.splitlines()
    assert "$ORIGIN example.com." in lines
    assert "$TTL 3600" in lines
    assert "example.com.\t\tIN\tA\t192.0.2.10" in lines
    assert "www.example.com.\t300\tIN\tCNAME\texample.com." in lines
    assert "example.com.\t\tIN\tMX\t0 mail.example.com." in lines
    assert not any("\tSOA\t" in line for line in lines)


def test_export_then_import_gives_the_same_records(tmp_path: Path) -> None:
    root = _exportable(tmp_path)
    exported = CliRunner().invoke(cli, ["dns", "export", "app-prd", "example.com", "--path", str(root)])
    assert exported.exit_code == EXIT_SUCCESS, exported.output

    imported = read_zone_file(exported.stdout)

    records = {(record.name, record.type, record.value, record.ttl, record.priority) for record in imported.records}
    assert records == {
        ("@", "A", "192.0.2.10", 3600, None),
        ("@", "AAAA", "2001:db8::10", 3600, None),
        ("www", "CNAME", "example.com", 300, None),
        ("@", "MX", "mail.example.com", 3600, 0),
        ("_sip._tcp", "SRV", "60 5060 sip.example.com", 3600, 10),
        ("@", "CAA", '0 issue "letsencrypt.org"', 3600, None),
        ("sub", "NS", "ns.example.net", 3600, None),
        ("10.2.0.192.in-addr", "PTR", "host.example.com", 3600, None),
        ("default._domainkey", "TXT", _DKIM, 3600, None),
        ("@", "TXT", 'v=spf1 include:_spf.example.net "quoted" ~all', 3600, None),
    }


def test_several_zones_need_an_output_dir(tmp_path: Path) -> None:
    root = _exportable(tmp_path)

    result = CliRunner().invoke(cli, ["dns", "export", "app-prd", "--path", str(root)])

    assert result.exit_code == EXIT_USAGE
    assert "--output-dir" in result.stderr


def test_output_dir_writes_one_file_per_zone_and_never_overwrites(tmp_path: Path) -> None:
    root = _exportable(tmp_path)
    target = tmp_path / "zones"

    first = CliRunner().invoke(cli, ["dns", "export", "app-prd", "--output-dir", str(target), "--path", str(root)])
    again = CliRunner().invoke(cli, ["dns", "export", "app-prd", "--output-dir", str(target), "--path", str(root)])

    assert first.exit_code == EXIT_SUCCESS, first.output
    assert sorted(path.name for path in target.iterdir()) == ["example.com.zone", "example.net.zone"]
    assert read_zone_file((target / "example.net.zone").read_text(encoding="utf-8")).zone == "example.net"
    assert again.exit_code == EXIT_USAGE


def test_a_record_the_documents_cannot_resolve_stops_the_export(tmp_path: Path) -> None:
    root = _solution(tmp_path)

    result = CliRunner().invoke(cli, ["dns", "export", "app-prd", "-o", "json", "--path", str(root)])

    assert result.exit_code == EXIT_VALIDATION
    messages = [item["message"] for item in json.loads(result.stdout)["diagnostics"]]
    assert any("record api A: ${output:network.public_ip} cannot be resolved" in message for message in messages)
    assert any("record vault A: ${var:VAULT_IP} cannot be resolved" in message for message in messages)


def test_an_unknown_zone_is_a_usage_error(tmp_path: Path) -> None:
    root = _exportable(tmp_path)

    result = CliRunner().invoke(cli, ["dns", "export", "app-prd", "example.org", "--path", str(root)])

    assert result.exit_code == EXIT_USAGE
    assert "does not declare zone 'example.org'" in result.stderr


def test_a_value_that_is_not_a_valid_record_stops_the_export(tmp_path: Path) -> None:
    root = _solution(tmp_path)
    broken = """  zones:
    - name: example.com
      records:
        - name: www
          type: A
          value: not-an-address
        - name: "@"
          type: MX
          value: mail.example.com
"""
    _write(root, "dns/example.yaml", "dns", "example-dns", broken)

    result = CliRunner().invoke(cli, ["dns", "export", "app-prd", "-o", "json", "--path", str(root)])

    assert result.exit_code == EXIT_VALIDATION
    messages = [item["message"] for item in json.loads(result.stdout)["diagnostics"]]
    assert any("'not-an-address' is not a valid A record" in message for message in messages)
    assert any("an MX record needs a priority" in message for message in messages)
