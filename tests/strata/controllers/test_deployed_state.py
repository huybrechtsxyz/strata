#!/usr/bin/env python3
"""`strata deploy status`: deployed versus pinned (docs/design/deployed-state.md, D3-D7).

The fixture is the doc's worked example, cut down: workspace `shop` in two rings (`ring-qas`, `ring-prd`), each ring
document pinning a platform asset every deployment uses and one asset per customer, an untagged `core` document the
`billing` workspace lists too, and a git audit sink. The sink's read checkout is a folder the tests write manifests
into, standing in for `read_sink_checkout()`.
"""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE, EXIT_VALIDATION
from strata.controllers import deployed_state as deployed_state_module
from strata.controllers.deployed_state import DeployedStateRow, count_deployed, deployed_state
from strata.controllers.solution_context import SolutionContext, open_solution
from strata.utils.errors import UsageError

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"
CUSTOMERS = ("contoso", "fabrikam")
RINGS = {"qas": 2, "prd": 3}

#: What `qas-contoso` is pinned to: its own asset and the platform's from `ring-qas`, the schema from `core`.
QAS_CONTOSO = {"assets/contoso-api": "v1.4.0", "assets/platform-docs": "v2.1.0", "assets/shared-schema": "v3.0.0"}

SINK = """  audit:
    sinks:
      - name: archive
        git: {remote: audit-repo, branch: main, path: records}
"""


def _write(root: Path, relative: str, kind: str, name: str, spec: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HEADER.format(kind=kind, name=name) + spec, encoding="utf-8")


def _workspace(root: Path, name: str, slots: dict[str, str]) -> None:
    slot_lines = "".join(f"    - slot: {slot}\n      asset: {asset}\n" for slot, asset in slots.items())
    step_assets = "".join(f"        - {slot}\n" for slot in slots)
    _write(
        root,
        f"workspaces/{name}.yaml",
        "workspace",
        name,
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: infra\n      provisioner: tf\n      resources:\n        - r1\n"
        f"      assets:\n{step_assets}"
        "  resources:\n    - name: r1\n      resource: r1\n"
        f"  assets:\n{slot_lines}",
    )


def _ring(root: Path, ring: str, pins: dict[str, str]) -> None:
    lines = "".join(f"      {target}: {value}\n" for target, value in pins.items())
    _write(
        root,
        f"versions/ring-{ring}.yaml",
        "version",
        f"ring-{ring}",
        f"  promotion: {{ring: {ring}, order: {RINGS[ring]}}}\n  pins:\n    assets:\n{lines}",
    )


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    root = tmp_path / "sln"
    (root / "infra").mkdir(parents=True)
    (root / "infra" / "main.tf").write_text("# root module\n", encoding="utf-8")
    (root / "strata.yaml").write_text(
        _HEADER.format(kind="solution", name="s")
        + "  remotes:\n    - name: audit-repo\n      type: git\n      url: https://git.example.com/audit.git\n"
        "      reference: main\n",
        encoding="utf-8",
    )
    _write(root, "configuration.yaml", "configuration", "cfg", SINK)
    _write(root, "provider.yaml", "provider", "p1", "  type: local\n  region: local\n")
    _write(root, "environment.yaml", "environment", "prd", "  {}\n")
    _write(
        root,
        "resource.yaml",
        "resource",
        "r1",
        "  provider_type: local\n  resource_type: server\n  category: compute\n",
    )
    for name in ("platform-docs", "shared-schema", *(f"{customer}-api" for customer in CUSTOMERS)):
        _write(
            root,
            f"assets/{name}.yaml",
            "asset",
            name,
            f"  source_path: api\n  location:\n    url: https://git.example.com/{name}.git\n    reference: v1.0.0\n",
        )
    _workspace(root, "shop", {"api": "contoso-api", "docs": "platform-docs", "schema": "shared-schema"})
    _workspace(root, "billing", {"schema": "shared-schema"})
    _ring(root, "qas", {"platform-docs": "v2.1.0", "contoso-api": "v1.4.0", "fabrikam-api": "v1.5.0"})
    _ring(root, "prd", {"platform-docs": "v2.1.0", "contoso-api": "v1.4.0", "fabrikam-api": "v1.4.0"})
    _write(root, "versions/core.yaml", "version", "core", "  pins:\n    assets:\n      shared-schema: v3.0.0\n")
    for ring in RINGS:
        for customer in CUSTOMERS:
            _deployment(root, f"{ring}-{customer}", customer, f"[ring-{ring}, core]")
    _write(
        root,
        "deployments/billing.yaml",
        "deployment",
        "billing-prd",
        "  workspace: billing\n  environments: [prd]\n  version: core\n",
    )
    return root


def _deployment(root: Path, name: str, customer: str, version: str) -> None:
    _write(
        root,
        f"deployments/{name}.yaml",
        "deployment",
        name,
        f"  workspace: shop\n  environments: [prd]\n  version: {version}\n"
        f"  assets:\n    - slot: api\n      asset: {customer}-api\n",
    )


@pytest.fixture
def sink_reads() -> list[str | None]:
    """The `deployment` of every `read_sink_checkout()` call: empty when the command stopped before reading."""
    return []


@pytest.fixture
def sink(tmp_path: Path, monkeypatch, sink_reads: list[str | None]) -> Path:
    """The read checkout `read_sink_checkout()` would sync, as a plain folder; its `records` hold the manifests."""
    checkout = tmp_path / "audit-checkout"
    (checkout / "records").mkdir(parents=True)

    def fake_read(context, sink_target, deployment, diagnostics):
        sink_reads.append(deployment)
        return checkout

    monkeypatch.setattr(deployed_state_module, "read_sink_checkout", fake_read)
    return checkout


def _record(
    sink: Path,
    deployment: str,
    stamp: str,
    *,
    pins: dict[str, str] | None = None,
    status: str = "success",
    action: str = "deploy",
    version: str = "2.15.0",
    versions: list[str] | None = None,
    pinned_by: str | None = "spec.version",
    restricted: dict | None = None,
    stages: list[dict] | None = None,
    folder: str | None = None,
    workspace: str = "shop",
) -> None:
    """Write a manifest at `records/<workspace>/<deployment>/<stamp>/`, as the write side lays it out."""
    started_at = f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}+00:00"
    manifest: dict = {
        "execution_id": f"exec-{deployment}-{stamp}",
        "action": action,
        "version": version,
        "deployment": deployment,
        "workspace": workspace,
        "started_at": started_at,
        "completed_at": started_at,
        "status": status,
        "deployed_by": "svc-pipeline",
        "artifacts": {"platform": {"hash": "sha256:abc", "path": "resolved.yaml"}},
    }
    if pins is not None:
        manifest["pins"] = {key: {"value": value, "document": "ring-qas"} for key, value in pins.items()}
        manifest["versions"] = versions if versions is not None else ["ring-qas", "core"]
        manifest["pinned_by"] = pinned_by
    elif versions is not None:
        manifest["versions"] = versions
        manifest["pinned_by"] = pinned_by
    if restricted is not None:
        manifest["restricted"] = restricted
    if stages is not None:
        manifest["stages"] = stages
    path = sink / "records" / workspace / (folder or deployment) / stamp / "_manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _context(root: Path) -> SolutionContext:
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    return context.require_valid()


def _rows(root: Path, deployment: str | None = None, **filters) -> dict:
    result = deployed_state(_context(root), deployment, **filters)
    return {row.deployment: row for row in result.rows}


# ---------------------------------------------------------------------------
# The states (D4)
# ---------------------------------------------------------------------------


def test_a_deployment_running_its_pins_is_current(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "current"
    assert row.differences == ()
    assert row.deployed_at == "2026-11-28T09:12:40+00:00"
    assert row.deployed_by == "svc-pipeline"
    assert row.execution_id == "exec-qas-contoso-20261128-091240"


def test_a_changed_pin_is_behind_with_the_deployed_and_pinned_values(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "behind"
    assert [(d.mark, d.key, d.deployed, d.pinned) for d in row.differences] == [
        ("~", "assets/contoso-api", "v1.3.0", "v1.4.0")
    ]


def test_a_pin_added_and_one_removed_since_the_deploy_are_behind(shop: Path, sink: Path):
    deployed = {key: value for key, value in QAS_CONTOSO.items() if key != "assets/platform-docs"}
    _record(sink, "qas-contoso", "20261128-091240", pins={**deployed, "remotes/iac": "v2.0.0"})

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "behind"
    assert {(d.mark, d.key) for d in row.differences} == {("+", "assets/platform-docs"), ("-", "remotes/iac")}


def test_a_deployment_with_no_record_is_never(shop: Path, sink: Path):
    assert _rows(shop, "qas-contoso")["qas-contoso"].state == "never"


def test_a_record_from_before_pins_were_recorded_is_unknown_and_says_why(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", version="2.14.0")

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "unknown"
    assert row.reason is not None and "strata 2.14.0" in row.reason and "since strata 2.15" in row.reason


def test_a_deploy_without_a_version_is_compared_with_what_the_deployment_lists_now(shop: Path, sink: Path):
    """No `pins` from a 2.15 deploy means nothing was pinned; the deployment lists documents now, so it is behind."""
    _record(sink, "qas-contoso", "20261128-091240")

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "behind"
    assert {d.mark for d in row.differences} == {"+"}
    assert {d.key for d in row.differences} == set(QAS_CONTOSO)


def test_a_spec_version_deploy_is_compared_with_the_documents_the_deployment_lists_now(shop: Path, sink: Path):
    """The deployment has since dropped `core`: its next deploy would run without the schema pin."""
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _deployment(shop, "qas-contoso", "contoso", "[ring-qas]")

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "behind"
    assert [(d.mark, d.key) for d in row.differences] == [("-", "assets/shared-schema")]


def test_a_pin_deploy_is_compared_with_the_documents_it_was_given(shop: Path, sink: Path):
    """The deployment lists only `core`, but the pipeline deploys with `--pin ring-qas --pin core`: not behind."""
    _deployment(shop, "qas-contoso", "contoso", "core")
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO, pinned_by="--pin")

    assert _rows(shop, "qas-contoso")["qas-contoso"].state == "current"


def test_a_pin_deploy_whose_document_is_gone_is_unknown_naming_it(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO, pinned_by="--pin", versions=["ring-old"])

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "unknown"
    assert row.reason is not None and "'ring-old'" in row.reason


def test_a_deployment_listing_a_missing_document_is_unknown_not_behind_on_every_pin(shop: Path, sink: Path):
    """`promote status --deployed` does not require a valid solution: composing without the missing document would
    show each of its pins as removed."""
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _deployment(shop, "qas-contoso", "contoso", "[ring-qas, ring-renamed]")
    context = open_solution(shop)  # not require_valid(): the listing is a validation error

    row = {row.deployment: row for row in deployed_state(context, "qas-contoso").rows}["qas-contoso"]

    assert (row.state, row.differences) == ("unknown", ())
    assert row.reason is not None and "'ring-renamed'" in row.reason


# ---------------------------------------------------------------------------
# Which record counts (D1, D5, D6)
# ---------------------------------------------------------------------------


def test_a_failed_deploy_after_a_success_is_the_last_attempt_not_the_state(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})
    _record(
        sink,
        "qas-contoso",
        "20261130-140211",
        pins=QAS_CONTOSO,
        status="partial",
        stages=[{"name": "infra", "status": "success"}, {"name": "apply_apps", "status": "failed"}],
    )

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "behind"  # the partial run applied some pins, maybe: it does not count
    assert row.deployed_at == "2026-11-28T09:12:40+00:00"
    assert row.last_attempt is not None
    assert (row.last_attempt.status, row.last_attempt.failed_step) == ("partial", "apply_apps")


def test_a_record_of_another_action_is_neither_the_state_nor_the_last_attempt(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(
        sink, "qas-contoso", "20261130-140211", pins={**QAS_CONTOSO, "assets/contoso-api": "v9.9.9"}, action="build"
    )

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert (row.state, row.last_attempt) == ("current", None)
    assert row.deployed_at == "2026-11-28T09:12:40+00:00"


def test_a_later_success_hides_a_fixed_failure(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO, status="failed")
    _record(sink, "qas-contoso", "20261130-140211", pins=QAS_CONTOSO)

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert (row.state, row.last_attempt) == ("current", None)


def test_a_restricted_run_never_counts_and_is_shown_as_the_last_attempt(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})
    _record(sink, "qas-contoso", "20261130-140211", pins=QAS_CONTOSO, restricted={"stages": ["infra"]})

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "behind"
    assert row.last_attempt is not None and row.last_attempt.stages == ("infra",)


def test_only_failed_runs_are_never_with_the_last_attempt(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261130-140211", pins=QAS_CONTOSO, status="failed")

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "never"
    assert row.last_attempt is not None and row.last_attempt.status == "failed"


def test_a_successful_destroy_after_the_deploy_is_destroyed(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(sink, "qas-contoso", "20261130-140211", pins=QAS_CONTOSO, action="destroy")

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "destroyed"
    assert row.deployed_at == "2026-11-30T14:02:11+00:00"


def test_a_failed_destroy_is_a_last_attempt(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(sink, "qas-contoso", "20261130-140211", pins=QAS_CONTOSO, action="destroy", status="failed")

    row = _rows(shop, "qas-contoso")["qas-contoso"]

    assert row.state == "current"
    assert row.last_attempt is not None and row.last_attempt.action == "destroy"


# ---------------------------------------------------------------------------
# Selection: filters and --key (D4)
# ---------------------------------------------------------------------------


def test_every_deployable_deployment_is_a_row(shop: Path, sink: Path):
    assert set(_rows(shop)) == {"qas-contoso", "qas-fabrikam", "prd-contoso", "prd-fabrikam", "billing-prd"}


def test_ring_and_workspace_filters(shop: Path, sink: Path):
    assert set(_rows(shop, ring="qas")) == {"qas-contoso", "qas-fabrikam"}
    assert set(_rows(shop, workspace="billing")) == {"billing-prd"}


def test_key_narrows_the_rows_to_the_deployments_that_use_a_matching_target(shop: Path, sink: Path):
    """Only the contoso deployments bind `contoso-api`; billing and fabrikam are not rows, not `never`s."""
    assert set(_rows(shop, keys=["assets/contoso-api"])) == {"qas-contoso", "prd-contoso"}


def test_key_narrows_the_comparison_to_matching_keys(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/platform-docs": "v2.0.0"})

    assert _rows(shop, "qas-contoso", keys=["assets/contoso-api"])["qas-contoso"].state == "current"
    assert _rows(shop, "qas-contoso", keys=["assets/platform-*"])["qas-contoso"].state == "behind"


def test_behind_lists_the_deployments_to_redeploy(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})
    _record(sink, "qas-fabrikam", "20261128-091400", pins={})  # pins the deployment has since gained

    result = deployed_state(_context(shop), ring="qas")

    assert sorted(result.behind) == ["qas-contoso", "qas-fabrikam"]


# ---------------------------------------------------------------------------
# Errors, before any read
# ---------------------------------------------------------------------------


def test_an_unknown_key_category_is_a_usage_error_before_the_sink_is_read(shop: Path, sink: Path, sink_reads):
    with pytest.raises(UsageError, match="unknown category 'asset'"):
        deployed_state(_context(shop), keys=["asset/contoso-api"])
    assert sink_reads == []


def test_an_unknown_deployment_is_a_usage_error(shop: Path, sink: Path):
    with pytest.raises(UsageError, match="ghost"):
        deployed_state(_context(shop), "ghost")


def test_no_audit_sink_is_a_usage_error_before_the_sink_is_read(shop: Path, sink: Path, sink_reads):
    _write(shop, "configuration.yaml", "configuration", "cfg", "  {}\n")

    with pytest.raises(UsageError, match="No audit git sink"):
        deployed_state(_context(shop))
    assert sink_reads == []


def test_a_sink_branch_not_pushed_yet_makes_every_deployment_never(shop: Path, monkeypatch):
    monkeypatch.setattr(deployed_state_module, "read_sink_checkout", lambda *args: None)

    assert {row.state for row in deployed_state(_context(shop)).rows} == {"never"}


# ---------------------------------------------------------------------------
# The layout is the index (D3)
# ---------------------------------------------------------------------------


def test_records_are_read_newest_first_only_until_the_deciding_one(shop: Path, sink: Path):
    for day in range(10, 20):
        _record(sink, "qas-contoso", f"202611{day}-090000", pins=QAS_CONTOSO)

    result = deployed_state(_context(shop), "qas-contoso")

    assert result.rows[0].execution_id == "exec-qas-contoso-20261119-090000"
    assert result.parsed == 1


def test_a_failed_newest_record_costs_one_more_parse(shop: Path, sink: Path):
    for day in range(10, 20):
        _record(sink, "qas-contoso", f"202611{day}-090000", pins=QAS_CONTOSO)
    _record(sink, "qas-contoso", "20261120-090000", pins=QAS_CONTOSO, status="failed")

    assert deployed_state(_context(shop), "qas-contoso").parsed == 2


def test_a_folder_not_named_by_timestamp_falls_back_to_reading_every_record(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    old = sink / "records" / "shop" / "qas-contoso" / "20261128-091240"
    old.rename(old.parent / "first-run")

    result = deployed_state(_context(shop), "qas-contoso")

    assert result.rows[0].state == "current"
    assert "deploy_status_full_read" in {item.code for item in result.diagnostics.items}


def test_a_manifest_in_another_deployments_folder_falls_back_to_reading_every_record(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO, folder="renamed")
    _record(sink, "qas-contoso", "20261128-101240", pins=QAS_CONTOSO, folder="qas-contoso", status="failed")
    (sink / "records" / "shop" / "renamed").rename(sink / "records" / "shop" / "qas-fabrikam")

    result = deployed_state(_context(shop), ring="qas")
    rows = {row.deployment: row for row in result.rows}

    assert rows["qas-contoso"].state == "current"  # its success sat in qas-fabrikam's folder
    assert rows["qas-fabrikam"].state == "never"
    assert "deploy_status_full_read" in {item.code for item in result.diagnostics.items}


def test_a_full_read_after_an_indexed_start_parses_no_record_twice(shop: Path, sink: Path):
    """qas-contoso is decided through the index (reading an unreadable record on the way); qas-fabrikam's folder then
    holds another deployment's record, which switches to the full read."""
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    broken = sink / "records" / "shop" / "qas-contoso" / "20261130-140211" / "_manifest.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{not json", encoding="utf-8")
    _record(sink, "qas-contoso", "20261129-091240", pins=QAS_CONTOSO, folder="renamed", status="failed")
    (sink / "records" / "shop" / "renamed").rename(sink / "records" / "shop" / "qas-fabrikam")

    result = deployed_state(_context(shop), ring="qas")

    codes = [item.code for item in result.diagnostics.items]
    assert "deploy_status_full_read" in codes
    assert codes.count("audit_read_manifest_unparseable") == 1
    assert result.parsed == 3  # every record once
    rows = {row.deployment: row for row in result.rows}
    assert rows["qas-contoso"].state == "current"
    assert rows["qas-contoso"].last_attempt is not None  # the failed run found in qas-fabrikam's folder
    assert rows["qas-fabrikam"].state == "never"


def test_an_unparseable_record_is_skipped_with_a_warning(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    broken = sink / "records" / "shop" / "qas-contoso" / "20261130-140211" / "_manifest.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{not json", encoding="utf-8")

    result = deployed_state(_context(shop), "qas-contoso")

    assert result.rows[0].state == "current"
    assert "audit_read_manifest_unparseable" in {item.code for item in result.diagnostics.items}


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def _status(root: Path, *extra: str):
    return CliRunner().invoke(cli, ["deploy", "status", "--path", str(root), *extra])


def test_cli_prints_the_state_the_difference_and_the_last_attempt(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})
    _record(
        sink,
        "qas-contoso",
        "20261130-140211",
        pins=QAS_CONTOSO,
        status="partial",
        stages=[{"name": "infra", "status": "success"}, {"name": "apply_apps", "status": "failed"}],
    )
    _record(sink, "qas-fabrikam", "20261128-091400", pins=QAS_CONTOSO | {"assets/contoso-api": "-"})

    result = _status(shop, "--ring", "qas")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "qas-contoso" in result.output and "behind" in result.output
    assert "(last deploy partial at apply_apps, 2026-11-30T14:02:11+00:00)" in result.output
    assert "~  assets/contoso-api  v1.3.0 -> v1.4.0" in result.output


def test_cli_json_carries_rows_and_the_behind_list(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})

    result = _status(shop, "--ring", "qas", "--key", "assets/contoso-api", "-o", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    data = json.loads(result.output)["data"]
    assert data["behind"] == ["qas-contoso"]
    assert data["deployments"][0]["differences"] == [
        {"key": "assets/contoso-api", "change": "~", "deployed": "v1.3.0", "pinned": "v1.4.0"}
    ]


def test_cli_check_exits_3_naming_each_deployment_behind_or_never(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})

    result = _status(shop, "--ring", "qas", "--check")

    assert result.exit_code == EXIT_VALIDATION, result.output
    assert "Deployment 'qas-contoso' is behind: assets/contoso-api v1.3.0 -> v1.4.0" in result.output
    assert "Deployment 'qas-fabrikam' is never" in result.output


def test_cli_check_passes_when_every_deployment_is_current(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)

    result = _status(shop, "qas-contoso", "--check")

    assert result.exit_code == EXIT_SUCCESS, result.output


def test_cli_a_failed_restricted_run_shows_both_its_failure_and_its_restriction(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(
        sink,
        "qas-contoso",
        "20261130-140211",
        pins=QAS_CONTOSO,
        status="failed",
        restricted={"stages": ["apply_apps"]},
        stages=[{"name": "apply_apps", "status": "failed"}],
    )
    _record(sink, "qas-fabrikam", "20261128-091400", pins=QAS_CONTOSO)
    _record(sink, "qas-fabrikam", "20261130-140300", pins=QAS_CONTOSO, restricted={"stages": ["apply_apps"]})

    result = _status(shop, "--ring", "qas")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "(last deploy failed at apply_apps, restricted to --stage apply_apps, 2026-11-30T14:02:11+00:00)" in (
        result.output
    )
    assert "(last run restricted to --stage apply_apps, 2026-11-30T14:03:00+00:00)" in result.output


def test_cli_check_fails_when_no_deployment_matches(shop: Path, sink: Path):
    """A gate that checked nothing must not pass."""
    result = _status(shop, "--ring", "qas", "--key", "assets/nobody-*", "--check")

    assert result.exit_code == EXIT_VALIDATION, result.output
    assert "verified nothing" in result.output


def test_cli_an_unknown_key_category_exits_2(shop: Path, sink: Path):
    result = _status(shop, "--key", "asset/contoso-api")

    assert result.exit_code == EXIT_USAGE, result.output


# ---------------------------------------------------------------------------
# promote status --deployed (D7, Phase 3)
# ---------------------------------------------------------------------------


def _state(deployment: str, state: str, deployed: dict[str, str] | None, used: set[str]) -> DeployedStateRow:
    return DeployedStateRow(
        deployment=deployment,
        workspace="shop",
        ring="qas",
        state=state,  # type: ignore[arg-type]
        deployed=deployed,
        used=frozenset(used),
    )


def test_count_deployed_counts_the_deployments_that_run_the_value():
    key = "assets/platform-docs"
    states = {
        "a": _state("a", "current", {key: "v2.1.0"}, {key}),
        "b": _state("b", "behind", {key: "v2.0.0"}, {key}),
        "c": _state("c", "behind", {}, {key}),
        "d": _state("d", "never", None, {key}),
        "e": _state("e", "current", {key: "v2.1.0"}, set()),  # does not use the pin: not counted
    }

    count = count_deployed(key, "v2.1.0", ["a", "b", "c", "d", "e", "not-in-states"], states)

    assert (count.running, count.total) == (1, 4)
    assert count.text() == "1/4 (b: v2.0.0, c: not pinned, d: never)"


def test_count_deployed_with_every_deployment_running_it_names_nobody():
    key = "assets/contoso-api"
    count = count_deployed(key, "v1.4.0", ["a"], {"a": _state("a", "current", {key: "v1.4.0"}, {key})})

    assert count.text() == "1/1"


def _table_header(output: str) -> str:
    """The `promote status` table's header line (the run header above it names the command line, test file and all)."""
    return next(line for line in output.splitlines() if line.split()[:2] == ["ring", "order"])


def _promote_status(root: Path, *extra: str):
    return CliRunner().invoke(cli, ["promote", "status", "shop", "--path", str(root), *extra])


def _qas_ring_records(sink: Path) -> None:
    """Contoso runs an older api; Fabrikam was never deployed; Contoso's platform and schema pins are current."""
    _record(sink, "qas-contoso", "20261128-091240", pins={**QAS_CONTOSO, "assets/contoso-api": "v1.3.0"})


def test_promote_status_deployed_adds_what_runs_next_to_what_is_pinned(shop: Path, sink: Path):
    _qas_ring_records(sink)

    result = _promote_status(shop, "--ring", "qas", "--deployed")

    assert result.exit_code == EXIT_SUCCESS, result.output
    lines = {line.split()[3]: line for line in result.output.splitlines() if line.strip().startswith("qas ")}
    assert lines["assets/contoso-api"].rstrip().endswith("0/1 (qas-contoso: v1.3.0)")
    assert lines["assets/fabrikam-api"].rstrip().endswith("0/1 (qas-fabrikam: never)")
    assert lines["assets/platform-docs"].rstrip().endswith("1/2 (qas-fabrikam: never)")
    assert lines["assets/shared-schema"].rstrip().endswith("1/2 (qas-fabrikam: never)")
    assert _table_header(result.output).split()[-1] == "deployed"


def test_promote_status_deployed_names_a_destroyed_and_an_unknown_deployment(shop: Path, sink: Path):
    _record(sink, "qas-contoso", "20261128-091240", pins=QAS_CONTOSO)
    _record(sink, "qas-contoso", "20261130-140211", pins=QAS_CONTOSO, action="destroy")
    _record(sink, "qas-fabrikam", "20261128-091400", version="2.14.0")

    result = _promote_status(shop, "--ring", "qas", "--deployed", "--key", "assets/platform-docs")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "0/2 (qas-contoso: destroyed, qas-fabrikam: unknown)" in result.output


def test_promote_status_deployed_json_carries_the_counts_and_not_the_slot_list(shop: Path, sink: Path):
    _qas_ring_records(sink)

    result = _promote_status(shop, "--ring", "qas", "--key", "assets/contoso-api", "--deployed", "-o", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    data = json.loads(result.output)["data"]
    assert data["deployed"] is True
    (row,) = data["rows"]
    assert row["deployed"] == {
        "running": 0,
        "total": 1,
        "others": [{"deployment": "qas-contoso", "runs": "v1.3.0"}],
    }
    assert "deployments" not in row


def test_promote_status_without_deployed_reads_no_sink_and_adds_no_column(shop: Path, sink: Path, sink_reads):
    _qas_ring_records(sink)

    console = _promote_status(shop, "--ring", "qas")
    as_json = _promote_status(shop, "--ring", "qas", "-o", "json")

    assert console.exit_code == EXIT_SUCCESS, console.output
    assert _table_header(console.output).split() == ["ring", "order", "wave", "target", "version", "status", "owner"]
    assert all("deployed" not in row for row in json.loads(as_json.output)["data"]["rows"])
    assert sink_reads == []


def test_promote_status_deployed_with_no_row_reads_no_sink(shop: Path, sink: Path, sink_reads):
    result = _promote_status(shop, "--key", "assets/nobody-*", "--deployed")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert sink_reads == []


def test_promote_status_deployed_without_an_audit_sink_exits_2(shop: Path, sink: Path):
    _write(shop, "configuration.yaml", "configuration", "cfg", "  {}\n")

    result = _promote_status(shop, "--deployed")

    assert result.exit_code == EXIT_USAGE, result.output
    assert "No audit git sink" in result.output
