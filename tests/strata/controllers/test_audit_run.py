#!/usr/bin/env python3
"""Tests for `audit_run.finalize_and_distribute_deploy_audit()` (docs/design/
audit-trail.md's "Write once locally, then distribute").

Real
solution fixtures (same shape as `test_deploy_controller.py`'s own), a real
local bare git repository for the `git` sink dispatch tests, and mocked
`terraform`/`run_command` so no real binaries are needed.
"""

import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from strata.controllers import audit_run as audit_run_module
from strata.controllers.audit_push import PushResult
from strata.controllers.audit_run import finalize_and_distribute_deploy_audit
from strata.controllers.build_controller import build_run
from strata.controllers.deploy_controller import deploy_run
from strata.controllers.policy_results import write_policy_results
from strata.controllers.solution_context import open_solution
from strata.integrations.capabilities import AuditSinkIntegration
from strata.integrations.errors import IntegrationError
from strata.models.audit_manifest_model import (
    DeploymentManifestModel,
    ManifestCheckModel,
    ManifestPolicyResultModel,
    ManifestProviderModel,
    ManifestStageModel,
)
from strata.models.integration_model import Capability
from strata.utils import layout
from strata.utils.diagnostics import Diagnostics
from strata.utils.transport import CommandResult

pytestmark = pytest.mark.slow


MANIFEST_TEMPLATE = """apiVersion: strata.huybrechts.xyz/v2
kind: solution
meta:
  name: test-solution
spec:
{remotes}
"""


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _solution_root(tmp_path: Path, *, remote_url: str | None = None) -> Path:
    root = tmp_path / "sln"
    remotes = "  {}"
    if remote_url is not None:
        remotes = (
            f"  remotes:\n    - name: config-repo\n      type: git\n      url: {remote_url}\n      reference: main"
        )
    _write(root, "strata.yaml", MANIFEST_TEMPLATE.format(remotes=remotes))
    _write(root, "infra/main.tf", "# root module\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n      scope: infra\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  environments:\n    - prd\n",
    )
    return root


def _add_configuration(root: Path, audit_spec_yaml: str = "") -> None:
    _write(
        root,
        "configuration.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: configuration\nmeta:\n  name: cfg\nspec:\n" + audit_spec_yaml,
    )


def _context(root: Path):
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    return context.require_valid()


@pytest.fixture
def _terraform_stub(monkeypatch):
    """Stub `terraform` only — `shutil.which` is a shared module attribute
    (patching it wholesale, as `test_deploy_controller.py`'s own fixture
    does, would also break this file's *real* `git` subprocess calls for
    the audit push tests, since both modules import the same `shutil`)."""

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import shutil as real_shutil

    import strata.integrations.base as base_module

    real_which = real_shutil.which

    def _fake_which(cmd: str) -> str | None:
        return f"/usr/bin/{cmd}" if cmd == "terraform" else real_which(cmd)

    monkeypatch.setattr(base_module, "run_command", _fake_run_command)
    monkeypatch.setattr(base_module.shutil, "which", _fake_which)


def _run_deploy_and_build(root: Path, tmp_path: Path) -> Path:
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    return build_path


def _finalize(root: Path, build_path: Path, *, run_ok: bool = True, dry_run: bool = False, **change_kwargs):
    context = _context(root)
    started_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    run_diagnostics = Diagnostics()
    if not run_ok:
        run_diagnostics.error("a step failed")
    return finalize_and_distribute_deploy_audit(
        context,
        "app",
        build_path,
        execution_id="11111111-1111-1111-1111-111111111111",
        started_at=started_at,
        duration_seconds=5.0,
        run_diagnostics=run_diagnostics,
        dry_run=dry_run,
        **change_kwargs,
    )


# ---------------------------------------------------------------------------
# Zero-config default
# ---------------------------------------------------------------------------


def test_zero_config_writes_manifest_and_metrics_locally(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok
    audit_dir = layout.audit_dir(root)
    manifest_files = list(audit_dir.rglob("_manifest.json"))
    metrics_files = list(audit_dir.rglob("_metrics.json"))
    assert len(manifest_files) == 1
    assert len(metrics_files) == 1
    assert manifest_files[0].parent.parent == layout.audit_dir(root) / "main" / "app"


def test_manifest_records_each_provisioners_tool_version_and_path(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    provider = ManifestProviderModel(name="p1", type="terraform", tool_version="1.9.2", tool_path="/usr/bin/terraform")

    assert _finalize(root, build_path, providers=[provider]).ok

    [manifest_file] = layout.audit_dir(root).rglob("_manifest.json")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    [recorded] = manifest["artifacts"]["providers"]
    assert recorded["name"] == "p1" and recorded["type"] == "terraform"
    assert recorded["tool_version"] == "1.9.2" and recorded["tool_path"] == "/usr/bin/terraform"


def test_manifest_without_providers_omits_them(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    assert _finalize(root, build_path).ok

    [manifest_file] = layout.audit_dir(root).rglob("_manifest.json")
    assert json.loads(manifest_file.read_text(encoding="utf-8"))["artifacts"].get("providers") is None


def test_zero_config_manifest_reflects_run_outcome(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, run_ok=False)

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    assert '"status": "failed"' in manifest_path.read_text()


def test_duration_is_the_one_measured_and_completed_at_follows_from_it(tmp_path: Path, _terraform_stub):
    # The command measures the run on a monotonic clock; the record does not re-read the wall clock, so a clock
    # jump cannot skew the duration, the audit step's own work is not counted, and the three fields always agree.
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    assert _finalize(root, build_path).ok

    [manifest_file] = layout.audit_dir(root).rglob("_manifest.json")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    started_at = datetime.fromisoformat(manifest["started_at"])
    assert manifest["duration_seconds"] == 5.0
    assert datetime.fromisoformat(manifest["completed_at"]) == started_at + timedelta(seconds=5)
    [metrics_file] = layout.audit_dir(root).rglob("_metrics.json")
    assert json.loads(metrics_file.read_text(encoding="utf-8"))["measures"]["duration_seconds"] == 5.0


def test_dry_run_writes_nothing(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path, dry_run=True)

    assert diagnostics.ok
    assert not layout.audit_dir(root).exists()


def test_missing_resolved_yaml_warns_and_skips(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    (build_path / "resolved.yaml").unlink()

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok  # a warning, not an error
    assert any("resolved.yaml" in w.message for w in diagnostics.warnings)
    assert not layout.audit_dir(root).exists()


def test_manifest_includes_sbom_reference_when_present(tmp_path: Path, _terraform_stub):
    """`build run` writes a real `sbom.json` unconditionally (gap #18 Phase 1)
    — the manifest's `sbom` reference should pick it up, re-hashed fresh."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    assert (build_path / "sbom.json").is_file()  # confirms the fixture actually exercises this path

    _finalize(root, build_path)

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"path": "sbom.json"' in manifest_text
    assert '"format": "cyclonedx-1.6"' in manifest_text
    assert '"sha256": "sha256:' in manifest_text


def test_the_audit_folder_keeps_the_very_resolved_yaml_the_manifest_hashes(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok and not diagnostics.warnings, diagnostics.messages()
    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    kept = manifest_path.parent / "resolved.yaml"
    assert kept.read_bytes() == (build_path / "resolved.yaml").read_bytes()
    platform = json.loads(manifest_path.read_text(encoding="utf-8"))["artifacts"]["platform"]
    assert platform["hash"] == f"sha256:{hashlib.sha256(kept.read_bytes()).hexdigest()}"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (
            "variables:\n  API_TOKEN: {store: environment, value: s3cr3t}\n"
            "features:\n  BETA: {store: environment, value: true}\n",
            "features.BETA, variables.API_TOKEN carry a value read from the build's environment",
        ),
        ("variables: [unclosed\n", "it does not read as YAML"),
    ],
)
def test_a_resolved_yaml_from_an_older_build_with_environment_values_is_not_kept(
    tmp_path: Path, _terraform_stub, content: str, reason: str
):
    """A build before 2026-11-23 wrote environment-store values; the deploy may run on such a build folder."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    (build_path / "resolved.yaml").write_text(content, encoding="utf-8")

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok
    [warning] = diagnostics.warnings
    assert warning.code == "audit_resolved_not_kept" and reason in warning.message
    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    assert not (manifest_path.parent / "resolved.yaml").exists()
    assert '"path": "resolved.yaml"' in manifest_path.read_text()  # still referenced by hash


def test_the_audit_folder_keeps_the_very_sbom_the_manifest_hashes(tmp_path: Path, _terraform_stub):
    """The build directory is thrown away on CI: a hash of a file nobody keeps cannot be checked later."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    assert _finalize(root, build_path).ok

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    kept = manifest_path.parent / "sbom.json"  # where the manifest's `sbom.path` points, next to it
    assert kept.read_bytes() == (build_path / "sbom.json").read_bytes()
    recorded = json.loads(manifest_path.read_text(encoding="utf-8"))["sbom"]["sha256"]
    assert recorded == f"sha256:{hashlib.sha256(kept.read_bytes()).hexdigest()}"


def test_finalize_and_distribute_deploy_audit_includes_policy_results_in_the_manifest(
    tmp_path: Path, _terraform_stub, monkeypatch
):
    """docs/design/audit-trail.md's "Policy results" — a `build run`'s own `policy_results.json` sidecar (written
    because `cve_policy` is configured and breaches) ends up folded into
    the `deploy run`-produced `_manifest.json`."""
    import strata.controllers.sbom_controller as sbom_controller_module
    from strata.models.sbom_model import CveAuditResultModel

    class _FakeScanner:
        def is_available(self) -> bool:
            return True

        def scan_sbom(self, sbom_path: Path, *, severity_threshold: str) -> CveAuditResultModel:
            return CveAuditResultModel(
                scanner="trivy", scanner_version="1.0", sbom_path=str(sbom_path), total_findings=1, critical=1
            )

    monkeypatch.setattr(sbom_controller_module, "CveScannerIntegration", lambda: _FakeScanner())

    root = _solution_root(tmp_path)
    workspace_path = root / "workspace.yaml"
    workspace_text = workspace_path.read_text()
    workspace_path.write_text(
        workspace_text.rstrip("\n")
        + "\n  cve_policy:\n    max_severity: HIGH\n    max_count: 0\n    enforcement: warn\n"
    )
    build_path = _run_deploy_and_build(root, tmp_path)
    assert (build_path / "policy_results.json").is_file()  # confirms the fixture actually exercises this path

    _finalize(root, build_path)

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"policy_name": "cve_policy"' in manifest_text
    assert '"phase": "build"' in manifest_text


# ---------------------------------------------------------------------------
# artifacts.repositories/.images/.charts (docs/archive/version-lifecycle.md
# Phase 6 — the audit gap: effective, pin-resolved values, not the SBOM's
# own index-sourced (never pin-overlaid) components).
# ---------------------------------------------------------------------------


def _solution_with_workload(
    tmp_path: Path, *, version_doc: str = "", reference_version_from_deployment: bool = True
) -> Path:
    """Like `_solution_root()`, but the workspace also reaches a chart-based
    (helm) module and an image-based (compose) module through one
    namespace, plus a `fetch: strata` remote the chart-based module's
    source names — enough surface to exercise all three new BOM fields at
    once."""
    root = tmp_path / "sln"
    _write(
        root,
        "strata.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: test-solution\nspec:\n"
        "  remotes:\n    - name: infra-remote\n      type: git\n"
        "      url: https://example.com/org/infra.git\n      reference: main\n",
    )
    _write(root, "infra/main.tf", "# root module\n")
    _write(root, "charts/authentik/Chart.yaml", "name: authentik\n")
    _write(root, "services/redis/docker-compose.yml", "# stand-in\n")
    _write(
        root,
        "provider.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: provider\nmeta:\n  name: p1\nspec:\n"
        "  type: local\n  region: local\n",
    )
    _write(
        root,
        "resource.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: resource\nmeta:\n  name: r1\nspec:\n"
        "  provider_type: local\n  resource_type: server\n  category: compute\n"
        "  default_tags:\n    managed-by: strata\n",
    )
    _write(
        root,
        "module-authentik.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: authentik\nspec:\n"
        "  source:\n    remote: infra-remote\n    chart_name: authentik\n    chart_version: 2024.1.0\n"
        "  type: helm\n  default_labels:\n    app: authentik\n  services:\n    - name: server\n",
    )
    _write(
        root,
        "module-redis.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: module\nmeta:\n  name: redis\nspec:\n"
        "  source:\n    source_path: services/redis\n  type: compose\n"
        "  default_labels:\n    app: redis\n  services:\n    - name: redis\n      image: redis:7\n",
    )
    _write(
        root,
        "namespace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: namespace\nmeta:\n  name: apps\nspec:\n"
        "  default_labels:\n    app: apps\n"
        "  modules:\n    - name: auth\n      module: authentik\n    - name: redis\n      module: redis\n",
    )
    _write(
        root,
        "workspace.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: workspace\nmeta:\n  name: main\nspec:\n"
        "  providers:\n    - p1\n"
        "  namespaces:\n    - apps\n"
        "  provisioners:\n    - name: tf_main\n      tool: terraform\n      source:\n        source_path: infra\n"
        "  execution:\n    - name: apply_infra\n      provisioner: tf_main\n      resources:\n        - r1\n      scope: infra\n"
        "  resources:\n    - name: r1\n      resource: r1\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec: {}\n",
    )
    version_line = "  version: prd\n" if (version_doc and reference_version_from_deployment) else ""
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        f"  workspace: main\n{version_line}  environments:\n    - prd\n",
    )
    if version_doc:
        _write(root, "version.yaml", version_doc)
    return root


_WORKLOAD_VERSION_DOC = (
    "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
    "  pins:\n"
    "    remotes:\n      infra-remote: v2.0.0\n"
    "    charts:\n      authentik: 2024.2.0\n"
    "    images:\n      redis: redis:7.2\n"
)


def test_manifest_records_effective_repositories_images_and_charts(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    import json as _json

    manifest = _json.loads(manifest_path.read_text())
    artifacts = manifest["artifacts"]
    assert artifacts["repositories"]["infra-remote"]["ref"] == "v2.0.0"
    assert {"name": "redis", "image": "redis:7.2"} in artifacts["images"]
    assert {"name": "authentik", "chart": "authentik", "version": "2024.2.0"} in artifacts["charts"]


def test_manifest_without_any_pin_records_the_declared_values(tmp_path: Path, _terraform_stub):
    """Control case: with no `kind: version` document at all, the manifest
    still records every reachable target's own declared value — "the
    effective value for every actually-deployed target, not only pinned
    ones" (this doc's own Phase 6 requirement)."""
    root = _solution_with_workload(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    import json as _json

    manifest = _json.loads(manifest_path.read_text())
    artifacts = manifest["artifacts"]
    assert artifacts["repositories"]["infra-remote"]["ref"] == "main"
    assert {"name": "redis", "image": "redis:7"} in artifacts["images"]
    assert {"name": "authentik", "chart": "authentik", "version": "2024.1.0"} in artifacts["charts"]


def test_manifest_pin_records_the_pinned_effective_values_not_the_on_disk_ones(tmp_path: Path, _terraform_stub):
    """`--pin`'s own "Done when" extended to the audit record: the manifest
    reflects what was *actually* deployed (the pin), not `spec.version` as
    hand-written on disk (absent here entirely)."""
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC, reference_version_from_deployment=False)
    assert "version" not in (root / "deployment.yaml").read_text(encoding="utf-8")
    build_path = _run_deploy_and_build(root, tmp_path)

    context = _context(root)
    started_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    finalize_and_distribute_deploy_audit(
        context,
        "app",
        build_path,
        execution_id="11111111-1111-1111-1111-111111111111",
        started_at=started_at,
        duration_seconds=5.0,
        run_diagnostics=Diagnostics(),
        pin="prd",
    )

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    import json as _json

    manifest = _json.loads(manifest_path.read_text())
    artifacts = manifest["artifacts"]
    assert artifacts["repositories"]["infra-remote"]["ref"] == "v2.0.0"
    assert {"name": "redis", "image": "redis:7.2"} in artifacts["images"]
    assert {"name": "authentik", "chart": "authentik", "version": "2024.2.0"} in artifacts["charts"]


# ---------------------------------------------------------------------------
# The pins the build applied (docs/design/deployed-state.md, D2)
# ---------------------------------------------------------------------------

_WORKLOAD_PINS = {
    "charts/authentik": {"value": "2024.2.0", "document": "prd"},
    "images/redis": {"value": "redis:7.2", "document": "prd"},
    "remotes/infra-remote": {"value": "v2.0.0", "document": "prd"},
}


def _latest_manifest(root: Path) -> dict:
    return json.loads(next(layout.audit_dir(root).rglob("_manifest.json")).read_text(encoding="utf-8"))


def test_the_manifest_records_the_pins_the_build_applied_keyed_as_pins(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    manifest = _latest_manifest(root)
    assert manifest["pins"] == _WORKLOAD_PINS
    assert manifest["versions"] == ["prd"]
    assert manifest["pinned_by"] == "spec.version"
    assert "restricted" not in manifest


def test_a_pin_run_records_that_its_documents_came_from_the_pin(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC, reference_version_from_deployment=False)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path, pin="prd")

    _finalize(root, build_path, pin="prd")

    manifest = _latest_manifest(root)
    assert manifest["pins"] == _WORKLOAD_PINS
    assert manifest["versions"] == ["prd"]
    assert manifest["pinned_by"] == "--pin"


def test_a_build_without_a_version_records_no_pins(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    manifest = _latest_manifest(root)
    assert {"pins", "versions", "pinned_by"}.isdisjoint(manifest)


def test_the_pins_are_the_builds_not_the_version_document_as_it_is_at_deploy(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)
    _write(root, "version.yaml", _WORKLOAD_VERSION_DOC.replace("redis:7.2", "redis:7.4"))

    _finalize(root, build_path)

    assert _latest_manifest(root)["pins"]["images/redis"] == {"value": "redis:7.2", "document": "prd"}


def test_a_version_the_deployment_uses_no_pin_of_records_an_empty_pin_set(tmp_path: Path, _terraform_stub):
    """`{}` is "the build had a version, and none of its pins applied", not "unknown" like a missing key."""
    unused = (
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd\nspec:\n"
        "  pins:\n    images:\n      nothing-uses-this: example/unused:1.0.0\n"
    )
    root = _solution_with_workload(tmp_path, version_doc=unused)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    manifest = _latest_manifest(root)
    assert manifest["pins"] == {}
    assert manifest["versions"] == ["prd"]


def test_an_unreadable_version_file_keeps_the_record_without_its_pins(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)
    (build_path / "version.yaml").write_text("spec: [not a version\n", encoding="utf-8")

    diagnostics = _finalize(root, build_path)

    assert "audit_pins_unreadable" in {item.code for item in diagnostics.items}
    manifest = _latest_manifest(root)
    assert "pins" not in manifest
    assert manifest["versions"] == ["prd"]


def test_the_audit_folder_keeps_the_builds_version_file_the_manifest_hashes(tmp_path: Path, _terraform_stub):
    """The one file that says what the deploy ran: the build's own `version.yaml`, sealed by the manifest's hash."""
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)

    assert _finalize(root, build_path).ok

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    kept = manifest_path.parent / "version.yaml"
    assert kept.read_bytes() == (build_path / "version.yaml").read_bytes()
    recorded = _latest_manifest(root)["version_file"]
    assert recorded == {"path": "version.yaml", "sha256": f"sha256:{hashlib.sha256(kept.read_bytes()).hexdigest()}"}


def test_the_kept_version_file_is_the_builds_not_the_solutions_at_deploy(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)
    _write(root, "version.yaml", _WORKLOAD_VERSION_DOC.replace("redis:7.2", "redis:7.4"))

    _finalize(root, build_path)

    kept = next(layout.audit_dir(root).rglob("_manifest.json")).parent / "version.yaml"
    assert "redis:7.2" in kept.read_text(encoding="utf-8")


def test_a_build_without_a_version_keeps_no_version_file(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok and not diagnostics.warnings
    assert "version_file" not in _latest_manifest(root)
    assert not (next(layout.audit_dir(root).rglob("_manifest.json")).parent / "version.yaml").exists()


def test_a_version_file_that_does_not_parse_is_still_kept_as_on_disk(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)
    (build_path / "version.yaml").write_text("spec: [not a version\n", encoding="utf-8")

    diagnostics = _finalize(root, build_path)

    assert [w.code for w in diagnostics.warnings] == ["audit_pins_unreadable"]
    assert _latest_manifest(root)["version_file"]["path"] == "version.yaml"
    kept = next(layout.audit_dir(root).rglob("_manifest.json")).parent / "version.yaml"
    assert kept.read_text(encoding="utf-8") == "spec: [not a version\n"


def test_a_version_file_that_cannot_be_read_is_left_out_with_a_warning(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)
    real_read_bytes = Path.read_bytes

    def locked(self, *args, **kwargs):
        if self.name == "version.yaml":
            raise PermissionError("locked by a scanner")
        return real_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", locked)
    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok
    assert [w.code for w in diagnostics.warnings] == ["audit_version_unreadable"]
    manifest = _latest_manifest(root)
    assert "version_file" not in manifest and "pins" not in manifest
    assert not (next(layout.audit_dir(root).rglob("_manifest.json")).parent / "version.yaml").exists()


def test_a_git_sink_gets_the_builds_version_file(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    solution = root / "strata.yaml"
    solution.write_text(
        solution.read_text(encoding="utf-8")
        + "    - name: config-repo\n      type: git\n      url: https://example.invalid/x.git\n      reference: main\n",
        encoding="utf-8",
    )
    _add_configuration(root, _git_sink_config("deployment.completed"))
    build_path = _run_deploy_and_build(root, tmp_path)
    pushed: dict[str, Path] = {}
    monkeypatch.setattr(
        audit_run_module,
        "push_audit_files",
        lambda _r, _s, _sol, files, *a, **k: pushed.update(files) or PushResult(True),
    )

    assert _finalize(root, build_path).ok

    assert "version.yaml" in pushed
    assert pushed["version.yaml"].read_bytes() == (build_path / "version.yaml").read_bytes()


@pytest.mark.parametrize(
    ("stages", "scopes", "expected"),
    [
        (("apply_infra",), (), {"stages": ["apply_infra"]}),
        ((), ("infra",), {"scopes": ["infra"]}),
        (("apply_infra",), ("infra",), {"stages": ["apply_infra"], "scopes": ["infra"]}),
    ],
)
def test_a_run_narrowed_by_stage_or_scope_is_recorded_as_restricted(
    tmp_path: Path, _terraform_stub, stages, scopes, expected
):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, selected_stages=stages, selected_scopes=scopes)

    manifest = _latest_manifest(root)
    assert manifest["restricted"] == expected
    assert manifest["pins"] == _WORKLOAD_PINS  # recorded all the same; a reader decides it does not count


def test_a_destroy_records_the_pins_of_the_build_it_read(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, action="destroy")

    manifest = _latest_manifest(root)
    assert manifest["action"] == "destroy"
    assert manifest["pins"] == _WORKLOAD_PINS


def test_a_manifest_written_before_the_pins_still_reads(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)
    _finalize(root, build_path)
    older = {
        key: value
        for key, value in _latest_manifest(root).items()
        if key not in {"pins", "versions", "version_file", "pinned_by", "restricted"}
    }

    parsed = DeploymentManifestModel.model_validate(older)

    assert (parsed.pins, parsed.versions, parsed.version_file, parsed.pinned_by, parsed.restricted) == (None,) * 5


def _add_artifact_image(root: Path, *, pin: str | None) -> None:
    """A `store: artifact` variable on `prd` for an artifact with no tag of its own, plus (optionally) its pin."""
    _write(
        root,
        "artifact.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: artifact\nmeta:\n  name: catalog\nspec:\n"
        "  image_name: example/catalog-api\n",
    )
    _write(
        root,
        "environment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: environment\nmeta:\n  name: prd\nspec:\n"
        "  variables:\n    - key: CATALOG_TAG\n      store: artifact\n      value: catalog\n      field: image_tag\n",
    )
    if pin is not None:
        version = root / "version.yaml"
        version.write_text(version.read_text() + f"    artifacts:\n      catalog: '{pin}'\n")


def test_manifest_records_an_artifact_image_with_its_pinned_tag(tmp_path: Path, _terraform_stub):
    """A `store: artifact` image reaches no module, so the module-only walk used to leave it out."""
    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    _add_artifact_image(root, pin="1.2.3")
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    import json as _json

    manifest = _json.loads(next(layout.audit_dir(root).rglob("_manifest.json")).read_text())
    images = manifest["artifacts"]["images"]
    assert {"name": "catalog", "image": "example/catalog-api:1.2.3"} in images
    assert {"name": "redis", "image": "redis:7.2"} in images


def test_sbom_lists_the_pinned_module_image_and_the_artifact_image(tmp_path: Path, _terraform_stub):
    """`sbom.json` used to list `redis:7` (the declared image) and no artifact at all."""
    import json as _json

    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    _add_artifact_image(root, pin="1.2.3")
    build_path = _run_deploy_and_build(root, tmp_path)

    components = _json.loads((build_path / "sbom.json").read_text())["components"]
    containers = {c["name"]: c for c in components if c["type"] == "container"}

    assert containers["redis"]["version"] == "7.2"
    assert containers["catalog"]["version"] == "1.2.3"
    assert not any(p["name"] == "strata:tag-stability" for p in containers["catalog"].get("properties", []))


def test_sbom_applies_the_chart_pin_too(tmp_path: Path, _terraform_stub):
    import json as _json

    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    build_path = _run_deploy_and_build(root, tmp_path)

    components = _json.loads((build_path / "sbom.json").read_text())["components"]

    assert any(c["name"] == "authentik" and c.get("version") == "2024.2.0" for c in components)


def test_sbom_flags_an_artifact_image_with_no_tag_as_floating(tmp_path: Path, _terraform_stub):
    import json as _json

    root = _solution_with_workload(tmp_path, version_doc=_WORKLOAD_VERSION_DOC)
    _add_artifact_image(root, pin=None)
    build_path = _run_deploy_and_build(root, tmp_path)

    components = _json.loads((build_path / "sbom.json").read_text())["components"]
    catalog = next(c for c in components if c["name"] == "catalog")

    assert {"name": "strata:tag-stability", "value": "floating"} in catalog["properties"]


def test_manifest_artifacts_bom_absent_when_workspace_reaches_nothing(tmp_path: Path, _terraform_stub):
    """The base `_solution_root()` fixture (no namespaces/modules/remotes
    reachable) must not regress — repositories/images/charts stay unset,
    exactly as before this phase, not empty lists/dicts."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"repositories"' not in manifest_text
    assert '"images"' not in manifest_text
    assert '"charts"' not in manifest_text


# ---------------------------------------------------------------------------
# change_reference (docs/design/audit-trail.md, "Change reference")
# ---------------------------------------------------------------------------


def test_change_reference_absent_by_default(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    assert "change_reference" not in manifest_path.read_text()


def test_change_reference_populated_when_system_id_reason_all_given(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(
        root,
        build_path,
        change_system="jira",
        change_id="OPS-1234",
        change_reason="planned maintenance",
        change_classification="normal",
    )

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"system": "jira"' in manifest_text
    assert '"id": "OPS-1234"' in manifest_text
    assert '"reason": "planned maintenance"' in manifest_text
    assert '"classification": "normal"' in manifest_text


def test_change_reference_supplied_by_and_at_are_auto_derived_not_accepted_as_input(tmp_path: Path, _terraform_stub):
    """`supplied_by`/`supplied_at` are never CLI-supplied — always the run's
    own actor/clock, same pattern `deployed_by`/`started_at` already use.
    The actual value is environment-dependent (`resolve_actor()`'s own
    chain) — only presence is asserted, matching how `deployed_by` itself
    is never asserted against a literal elsewhere in this file."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, change_system="jira", change_id="OPS-1234", change_reason="planned maintenance")

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"supplied_by": "' in manifest_text
    assert '"supplied_at": "' in manifest_text


def test_change_reference_approved_by_and_at_are_populated_when_given(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(
        root,
        build_path,
        change_system="jira",
        change_id="OPS-1234",
        change_reason="planned maintenance",
        change_approved_by="jsmith",
        change_approved_at="2026-10-04T09:00:00+00:00",
    )

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert '"approved_by": "jsmith"' in manifest_text
    assert '"approved_at": "2026-10-04T09:00:00+00:00"' in manifest_text


def test_change_reference_approval_fields_absent_by_default(tmp_path: Path, _terraform_stub):
    """Approval is opt-in — a change_reference with no approval info supplied
    writes no approved_by/approved_at at all (exclude_none on write)."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, change_system="jira", change_id="OPS-1234", change_reason="planned maintenance")

    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    manifest_text = manifest_path.read_text()
    assert "approved_by" not in manifest_text
    assert "approved_at" not in manifest_text


def test_manifest_omits_sbom_reference_without_error_when_absent(tmp_path: Path, _terraform_stub):
    """Unlike `resolved.yaml`, a missing SBOM is not an error — SBOM
    generation is itself optional."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    (build_path / "sbom.json").unlink()

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok
    assert not diagnostics.warnings
    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    assert '"sbom"' not in manifest_path.read_text()
    assert not (manifest_path.parent / "sbom.json").exists()


def test_a_corrupt_sbom_is_referenced_and_warned_about_never_failing_the_audit(tmp_path: Path, _terraform_stub):
    """The deploy has already run: a corrupt SBOM must not lose its audit record. The file is still referenced
    and hashed (what was on disk), without a component count, and a warning says why."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    (build_path / "sbom.json").write_text("{truncated", encoding="utf-8")

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok
    assert [w.code for w in diagnostics.warnings] == ["audit_sbom_unreadable"]
    manifest_text = next(layout.audit_dir(root).rglob("_manifest.json")).read_text()
    assert '"path": "sbom.json"' in manifest_text
    assert '"sha256": "sha256:' in manifest_text
    assert '"component_count"' not in manifest_text
    # Kept as it was on disk: the record shows what the hash vouches for, corrupt or not.
    kept = next(layout.audit_dir(root).rglob("_manifest.json")).parent / "sbom.json"
    assert kept.read_text(encoding="utf-8") == "{truncated"


def test_an_sbom_that_cannot_be_read_is_left_out_with_a_warning(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    real_read_bytes = Path.read_bytes

    def locked(self, *args, **kwargs):
        if self.name == "sbom.json":
            raise PermissionError("locked by a scanner")
        return real_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", locked)
    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok
    assert [w.code for w in diagnostics.warnings] == ["audit_sbom_unreadable"]
    manifest_path = next(layout.audit_dir(root).rglob("_manifest.json"))
    assert '"sbom"' not in manifest_path.read_text()
    assert not (manifest_path.parent / "sbom.json").exists()  # no copy of a file the manifest does not vouch for


# ---------------------------------------------------------------------------
# event_overrides gate
# ---------------------------------------------------------------------------


def test_event_override_disables_measured_dispatch_but_not_local_write(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_root(tmp_path, remote_url="https://example.invalid/does-not-matter.git")
    _add_configuration(
        root,
        "  audit:\n    event_overrides:\n      deployment.measured: false\n"
        "    sinks:\n      - name: config-repo\n        git:\n          remote: config-repo\n"
        "          branch: main\n          path: audit\n        events: [deployment.completed]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    captured_files = {}

    def _fake_push(root_arg, sink, solution, files, relative_path, actor, **kwargs):
        captured_files.update(files)
        return PushResult(True)

    monkeypatch.setattr(audit_run_module, "push_audit_files", _fake_push)

    _finalize(root, build_path)

    # Metrics file is still written locally...
    assert len(list(layout.audit_dir(root).rglob("_metrics.json"))) == 1
    # ...but not included in what gets pushed, since the sink's own filter
    # only names deployment.completed anyway (measured already gated off too).
    assert "_metrics.json" not in captured_files
    assert "_manifest.json" in captured_files
    # The files the manifest references go with it, whatever the sink's events.
    assert {"sbom.json", "resolved.yaml"} <= set(captured_files)


def test_a_git_sink_gets_no_sbom_when_the_build_wrote_none(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_root(tmp_path, remote_url="https://example.invalid/does-not-matter.git")
    _add_configuration(root, _git_sink_config("deployment.completed"))
    build_path = _run_deploy_and_build(root, tmp_path)
    (build_path / "sbom.json").unlink()
    pushed: dict[str, Path] = {}
    monkeypatch.setattr(
        audit_run_module,
        "push_audit_files",
        lambda _r, _s, _sol, files, *a, **k: pushed.update(files) or PushResult(True),
    )

    assert _finalize(root, build_path).ok

    assert sorted(pushed) == ["_manifest.json", "resolved.yaml"]


# ---------------------------------------------------------------------------
# git sink dispatch — real local bare repository
# ---------------------------------------------------------------------------


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, timeout=10, check=False)
        return True
    except FileNotFoundError:
        return False


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_configured_git_sink_pushes_to_real_bare_repo(tmp_path: Path, _terraform_stub):
    bare_repo = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare_repo)], check=True, capture_output=True)

    root = _solution_root(tmp_path, remote_url=str(bare_repo))
    _add_configuration(
        root,
        "  audit:\n    sinks:\n      - name: config-repo\n        git:\n          remote: config-repo\n"
        "          branch: main\n          path: audit\n        events: [deployment.completed, deployment.measured]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert not diagnostics.warnings, diagnostics.messages()
    assert diagnostics.ok, diagnostics.messages()
    verify_dir = tmp_path / "verify"
    subprocess.run(["git", "clone", str(bare_repo), str(verify_dir)], check=True, capture_output=True)
    pushed = list((verify_dir / "audit").rglob("_manifest.json"))
    assert len(pushed) == 1
    assert list((verify_dir / "audit").rglob("_metrics.json"))
    assert (pushed[0].parent / "sbom.json").read_bytes() == (build_path / "sbom.json").read_bytes()
    assert (pushed[0].parent / "resolved.yaml").read_bytes() == (build_path / "resolved.yaml").read_bytes()


def _path_remote_sink_solution(tmp_path: Path, *, required: bool, action: str = "push") -> tuple[Path, Path, Path]:
    """A solution whose audit sink writes to `repos/config`, a pipeline's clone of a bare repository.

    docs/design/remote-commit-provenance.md, "Writing to a path remote". Returns `(root, bare, checkout)`.
    """
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    _git(seed, "commit", "--allow-empty", "-m", "seed")
    _git(seed, "push", "origin", "HEAD:main")

    root = _solution_root(tmp_path)
    _write(
        root,
        "strata.yaml",
        MANIFEST_TEMPLATE.format(
            remotes="  remotes:\n    - name: config-repo\n      type: git\n"
            "      url: https://git.example.com/config.git\n      path: repos/config"
        ),
    )
    _add_configuration(
        root,
        f"  audit:\n    sinks:\n      - name: config-repo\n        required: {'true' if required else 'false'}\n"
        "        git:\n          remote: config-repo\n          branch: main\n          path: audit\n"
        f"          action: {action}\n        events: [deployment.completed]\n",
    )
    checkout = root / "repos" / "config"
    subprocess.run(["git", "clone", str(bare), str(checkout)], check=True, capture_output=True)
    _git(checkout, "checkout", "--detach")
    return root, bare, checkout


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_a_git_sink_on_a_path_remote_pushes_from_the_pipeline_checkout(tmp_path: Path, _terraform_stub):
    root, bare, checkout = _path_remote_sink_solution(tmp_path, required=True)
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok, diagnostics.messages()
    verify = tmp_path / "verify"
    subprocess.run(["git", "clone", str(bare), str(verify)], check=True, capture_output=True)
    assert len(list((verify / "audit").rglob("_manifest.json"))) == 1
    assert not layout.audit_push_checkout_path(root, "config-repo", "main").exists()  # no clone of its own


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_a_git_sink_on_a_path_remote_that_stops_before_the_push_says_so(tmp_path: Path, _terraform_stub):
    root, _, checkout = _path_remote_sink_solution(tmp_path, required=True, action="commit")
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok, diagnostics.messages()
    [info] = [d for d in diagnostics.infos if d.code == "audit_sink_not_pushed"]
    assert "not pushed (action: commit)" in info.message
    assert _git(checkout, "log", "-1", "--format=%s").startswith("audit: ")


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_a_required_git_sink_on_a_path_remote_fails_the_run_when_the_push_fails(tmp_path: Path, _terraform_stub):
    root, _, checkout = _path_remote_sink_solution(tmp_path, required=True)
    _git(checkout, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert [e.code for e in diagnostics.errors] == ["audit_sink_push_failed"]


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_push_failure_warns_when_not_required(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_root(tmp_path, remote_url="https://example.invalid/does-not-exist.git")
    _add_configuration(
        root,
        "  audit:\n    sinks:\n      - name: config-repo\n        required: false\n        git:\n"
        "          remote: config-repo\n          branch: main\n          path: audit\n"
        "        events: [deployment.completed]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    monkeypatch.setattr(audit_run_module, "push_audit_files", lambda *a, **k: PushResult(False, "network down"))

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok  # warning only, command still succeeds
    assert any("network down" in w.message for w in diagnostics.warnings)


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_push_failure_fails_command_when_required(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_root(tmp_path, remote_url="https://example.invalid/does-not-exist.git")
    _add_configuration(
        root,
        "  audit:\n    sinks:\n      - name: config-repo\n        required: true\n        git:\n"
        "          remote: config-repo\n          branch: main\n          path: audit\n"
        "        events: [deployment.completed]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    monkeypatch.setattr(audit_run_module, "push_audit_files", lambda *a, **k: PushResult(False, "network down"))

    diagnostics = _finalize(root, build_path)

    assert not diagnostics.ok
    assert any("network down" in e.message for e in diagnostics.errors)


# ---------------------------------------------------------------------------
# integration sink — not dispatched, explicit info finding
# ---------------------------------------------------------------------------


def _add_webhook_integration(root: Path, *, name: str = "audit-hook", integration_type: str = "webhook") -> None:
    _write(
        root,
        f"config/integrations/{name}.yaml",
        f"apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: {name}\nspec:\n"
        f"  type: {integration_type}\n  capabilities: [audit]\n  required: false\n  enabled: true\n"
        "  endpoints:\n    address: https://siem.example.com/collect\n",
    )


class _FakeSink(AuditSinkIntegration):
    """Records what it was asked to send; never touches the network."""

    TYPE = "webhook"
    CAPABILITIES = frozenset({Capability.AUDIT})
    TRANSPORTS = frozenset({"http"})

    sent: list[dict] = []
    fail_with: str | None = None

    def send(self, event: dict) -> None:
        if type(self).fail_with is not None:
            raise IntegrationError(type(self).fail_with)
        type(self).sent.append(event)


@pytest.fixture
def _fake_sink(monkeypatch):
    _FakeSink.sent = []
    _FakeSink.fail_with = None
    monkeypatch.setattr(audit_run_module.registry, "get", lambda t, c=None: _FakeSink(c))
    return _FakeSink


def test_integration_sink_dispatches_rendered_event(tmp_path: Path, _terraform_stub, _fake_sink):
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(
        root,
        "  audit:\n    sinks:\n      - name: prod-siem\n        integration: audit-hook\n"
        "        events: [deployment.completed]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok
    assert len(_fake_sink.sent) == 1
    event = _fake_sink.sent[0]
    assert event["type"] == "xyz.huybrechts.strata.deployment.completed"
    assert event["specversion"] == "1.0"
    assert event["data"]["manifest"]["path"].endswith("_manifest.json")
    assert event["data"]["manifest"]["sha256"].startswith("sha256:")


def test_integration_sink_respects_event_filter(tmp_path: Path, _terraform_stub, _fake_sink):
    """No `events` filter means every admitted type — both events dispatch."""
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(root, "  audit:\n    sinks:\n      - name: prod-siem\n        integration: audit-hook\n")
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    sent_types = sorted(e["type"] for e in _fake_sink.sent)
    assert sent_types == [
        "xyz.huybrechts.strata.deployment.completed",
        "xyz.huybrechts.strata.deployment.measured",
    ]


def test_integration_sink_send_failure_warns_when_not_required(tmp_path: Path, _terraform_stub, _fake_sink):
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(
        root,
        "  audit:\n    sinks:\n      - name: prod-siem\n        integration: audit-hook\n"
        "        events: [deployment.completed]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)
    _fake_sink.fail_with = "endpoint refused the connection"

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok  # a warning never fails the run
    assert any("endpoint refused" in w.message for w in diagnostics.warnings)


def test_integration_sink_send_failure_fails_run_when_required(tmp_path: Path, _terraform_stub, _fake_sink):
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(
        root,
        "  audit:\n    sinks:\n      - name: prod-siem\n        integration: audit-hook\n"
        "        required: true\n        events: [deployment.completed]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)
    _fake_sink.fail_with = "endpoint refused the connection"

    diagnostics = _finalize(root, build_path)

    assert not diagnostics.ok
    assert any("endpoint refused" in e.message for e in diagnostics.errors)


def test_integration_sink_without_audit_capability_is_reported(tmp_path: Path, _terraform_stub, monkeypatch):
    """A terraform Integration wired to an audit sink is a config error, not a crash."""
    root = _solution_root(tmp_path)
    _write(
        root,
        "config/integrations/tf.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: tf-tool\nspec:\n"
        "  type: terraform\n  capabilities: [infrastructure]\n  enabled: true\n",
    )
    _add_configuration(
        root,
        "  audit:\n    sinks:\n      - name: prod-siem\n        integration: tf-tool\n"
        "        events: [deployment.completed]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok  # not required -> warning
    assert any("does not provide" in w.message and "audit" in w.message for w in diagnostics.warnings)


def test_disabled_integration_document_dispatches_nothing(tmp_path: Path, _terraform_stub, _fake_sink):
    """`spec.enabled: false` on the Integration is a deliberate off-switch, not a failure."""
    root = _solution_root(tmp_path)
    _write(
        root,
        "config/integrations/audit-hook.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: integration\nmeta:\n  name: audit-hook\nspec:\n"
        "  type: webhook\n  capabilities: [audit]\n  enabled: false\n"
        "  endpoints:\n    address: https://siem.example.com/collect\n",
    )
    _add_configuration(
        root,
        "  audit:\n    sinks:\n      - name: prod-siem\n        integration: audit-hook\n"
        "        events: [deployment.completed]\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert diagnostics.ok
    assert not diagnostics.warnings
    assert _fake_sink.sent == []


# ---------------------------------------------------------------------------
# action="destroy" (docs/design/deploy-destroy.md)
# ---------------------------------------------------------------------------


def _audit_json(root: Path, filename: str) -> dict:
    return json.loads(next(layout.audit_dir(root).rglob(filename)).read_text())


def _policy_result() -> ManifestPolicyResultModel:
    return ManifestPolicyResultModel(
        policy_name="image_tag_policy",
        policy_type="image_tag",
        phase="deploy",
        enforcement="deny",
        passed=True,
        violations=[],
    )


def test_a_deploy_records_the_deploy_action_by_default(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    assert _audit_json(root, "_manifest.json")["action"] == "deploy"
    assert _audit_json(root, "_metrics.json")["dimensions"]["action"] == "deploy"


def test_a_destroy_records_the_destroy_action_in_the_manifest_and_the_metrics(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path, action="destroy")

    assert diagnostics.ok
    assert _audit_json(root, "_manifest.json")["action"] == "destroy"
    assert _audit_json(root, "_metrics.json")["dimensions"]["action"] == "destroy"


def test_a_failed_destroy_is_recorded_as_failed(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, run_ok=False, action="destroy")

    manifest = _audit_json(root, "_manifest.json")
    assert (manifest["action"], manifest["status"]) == ("destroy", "failed")


def test_a_destroy_dry_run_writes_nothing(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    diagnostics = _finalize(root, build_path, dry_run=True, action="destroy")

    assert diagnostics.ok
    assert not layout.audit_dir(root).exists()


def test_a_deploy_manifest_carries_the_policy_results_a_build_recorded(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    write_policy_results(build_path, [_policy_result()])

    _finalize(root, build_path)

    assert _audit_json(root, "_manifest.json")["policy_results"][0]["policy_name"] == "image_tag_policy"


def test_a_destroy_manifest_claims_no_policy_evaluation(tmp_path: Path, _terraform_stub):
    """A destroy skips every policy, so the results left in the build directory by the earlier deploy are
    not this run's and must not be attached to its record."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    write_policy_results(build_path, [_policy_result()])

    _finalize(root, build_path, action="destroy")

    assert "policy_results" not in _audit_json(root, "_manifest.json")


_SIEM = "  audit:\n    sinks:\n      - name: prod-siem\n        integration: audit-hook\n"


def test_a_destroy_sends_destroyed_and_measured_to_an_unfiltered_integration_sink(
    tmp_path: Path, _terraform_stub, _fake_sink
):
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(root, _SIEM)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, action="destroy")

    assert sorted(e["type"] for e in _fake_sink.sent) == [
        "xyz.huybrechts.strata.deployment.destroyed",
        "xyz.huybrechts.strata.deployment.measured",
    ]


def test_a_destroy_sends_only_destroyed_to_a_sink_that_lists_it(tmp_path: Path, _terraform_stub, _fake_sink):
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(root, _SIEM + "        events: [deployment.destroyed]\n")
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, action="destroy")

    assert [e["type"] for e in _fake_sink.sent] == ["xyz.huybrechts.strata.deployment.destroyed"]
    assert _fake_sink.sent[0]["data"]["event"]["action"] == "deployment-destroyed"


def test_a_destroy_sends_nothing_to_a_sink_that_lists_only_completed(tmp_path: Path, _terraform_stub, _fake_sink):
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(root, _SIEM + "        events: [deployment.completed]\n")
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, action="destroy")

    assert _fake_sink.sent == []


def test_a_deploy_sends_nothing_to_a_sink_that_lists_only_destroyed(tmp_path: Path, _terraform_stub, _fake_sink):
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(root, _SIEM + "        events: [deployment.destroyed]\n")
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    assert _fake_sink.sent == []


def test_disabling_the_destroyed_event_stops_a_destroy_from_being_sent(tmp_path: Path, _terraform_stub, _fake_sink):
    root = _solution_root(tmp_path)
    _add_webhook_integration(root)
    _add_configuration(
        root,
        "  audit:\n    event_overrides:\n      deployment.destroyed: false\n"
        "    sinks:\n      - name: prod-siem\n        integration: audit-hook\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path, action="destroy")

    assert [e["type"] for e in _fake_sink.sent] == ["xyz.huybrechts.strata.deployment.measured"]
    assert len(list(layout.audit_dir(root).rglob("_manifest.json"))) == 1  # the local write is not gated


def _git_sink_config(events: str) -> str:
    return (
        "  audit:\n    sinks:\n      - name: config-repo\n        git:\n          remote: config-repo\n"
        f"          branch: main\n          path: audit\n        events: [{events}]\n"
    )


def test_a_destroy_pushes_the_manifest_to_a_git_sink_that_lists_destroyed(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_root(tmp_path, remote_url="https://example.invalid/does-not-matter.git")
    _add_configuration(root, _git_sink_config("deployment.destroyed"))
    build_path = _run_deploy_and_build(root, tmp_path)
    pushed: list[dict] = []

    def _fake_push(root_arg, sink, solution, files, relative_path, actor, **kwargs):
        pushed.append(dict(files))
        return PushResult(True)

    monkeypatch.setattr(audit_run_module, "push_audit_files", _fake_push)

    _finalize(root, build_path, action="destroy")

    assert len(pushed) == 1
    # The manifest still references what was destroyed.
    assert set(pushed[0]) == {"_manifest.json", "sbom.json", "resolved.yaml"}


def test_a_destroy_pushes_nothing_to_a_git_sink_that_lists_only_completed(tmp_path: Path, _terraform_stub, monkeypatch):
    root = _solution_root(tmp_path, remote_url="https://example.invalid/does-not-matter.git")
    _add_configuration(root, _git_sink_config("deployment.completed"))
    build_path = _run_deploy_and_build(root, tmp_path)
    pushed: list[dict] = []
    monkeypatch.setattr(audit_run_module, "push_audit_files", lambda *a, **k: pushed.append(k) or PushResult(True))

    _finalize(root, build_path, action="destroy")

    assert pushed == []


# ---------------------------------------------------------------------------
# A git remote's commit, and the solution's: copied from the build's record in resolved.yaml
# (docs/design/remote-commit-provenance.md, "The audit manifest copies the record"); read at deploy only for an older
# build without one
# ---------------------------------------------------------------------------

_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
_COMMIT_VARS = (
    "STRATA_COMMIT_SHA",
    "GITHUB_SHA",
    "BUILD_SOURCEVERSION",
    "CI_COMMIT_SHA",
    "BITBUCKET_COMMIT",
    "GIT_COMMIT",
)


@pytest.fixture
def _no_ci_commit(monkeypatch):
    for name in _COMMIT_VARS:
        monkeypatch.delenv(name, raising=False)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run([*_GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit_all(repo: Path, message: str = "commit") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _init_repository(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    return _commit_all(path, "first")


def _with_path_remote(root: Path, location: str = "repos/infra", *, take_source: bool = True) -> Path:
    """Turn `_solution_with_workload()`'s remote into one a pipeline checked out at `location`.

    With `take_source`, the provisioner's `infra` folder comes from that checkout, so the build takes files from it.
    Without, only the chart-based module names it, and the build copies nothing from it. Returns the checkout.
    """
    manifest = root / "strata.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("reference: main", f"path: {location}"), encoding="utf-8"
    )
    checkout = (root / location).resolve()
    checkout.mkdir(parents=True, exist_ok=True)
    if take_source:
        workspace = root / "workspace.yaml"
        workspace.write_text(
            workspace.read_text(encoding="utf-8").replace(
                "      source:\n        source_path: infra\n",
                "      source:\n        remote: infra-remote\n        source_path: infra\n",
            ),
            encoding="utf-8",
        )
        _write(checkout, "infra/main.tf", "# from the remote\n")
    return checkout


def _build(root: Path, tmp_path: Path) -> tuple[Path, Diagnostics]:
    build_path = tmp_path / "build"
    return build_path, build_run(_context(root), "app", build_path)


def _commit_warnings(diagnostics: Diagnostics) -> list:
    return [d for d in diagnostics.warnings if d.code == "audit_remote_commit_unavailable"]


def _manifest(root: Path) -> dict:
    return json.loads(next(layout.audit_dir(root).rglob("_manifest.json")).read_text())


def _manifest_repository(root: Path) -> dict:
    return _manifest(root)["artifacts"]["repositories"]["infra-remote"]


def _as_an_older_build(build_path: Path) -> None:
    """Remove the record, as in a `resolved.yaml` written before it existed."""
    resolved_path = build_path / "resolved.yaml"
    resolved = yaml.safe_load(resolved_path.read_text(encoding="utf-8"))
    assert "remotes" in resolved and "solution" in resolved
    del resolved["remotes"], resolved["solution"]
    resolved_path.write_text(yaml.safe_dump(resolved, sort_keys=True), encoding="utf-8")


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_manifest_records_the_commit_of_a_path_remote(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path)
    head = _init_repository(_with_path_remote(root))
    build_path, _ = _build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    repository = _manifest_repository(root)
    assert repository["commit"] == head
    assert repository["dirty"] is False
    assert _commit_warnings(diagnostics) == []
    assert repository["ref"] == "main"  # what the pipeline's checkout is on, as the build recorded it
    assert repository["url"] == "https://example.com/org/infra.git"


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_manifest_records_the_tags_the_solution_and_a_path_remote_were_built_at(
    tmp_path: Path, _terraform_stub, _no_ci_commit
):
    """R3: "which version ran" from the audit trail alone, with both repositories checked out at release tags."""
    root = _solution_with_workload(tmp_path)
    checkout = _with_path_remote(root, "../infra-sibling")
    _init_repository(checkout)
    _git(checkout, "tag", "-a", "v1.4.0", "-m", "1.4.0")
    _git(checkout, "checkout", "--detach", "v1.4.0")
    _init_repository(root)
    _git(root, "tag", "v2.3.0")
    _git(root, "checkout", "--detach", "v2.3.0")
    build_path, _ = _build(root, tmp_path)

    _finalize(root, build_path)

    manifest = _manifest(root)
    assert manifest["commit_ref"] == "v2.3.0"
    assert manifest["artifacts"]["repositories"]["infra-remote"]["ref"] == "v1.4.0"


def test_manifest_records_a_scoped_validation_and_what_it_left_out(tmp_path: Path, _terraform_stub):
    """docs/design/scoped-validation.md: the deploy's own validation, scoped to its deployment, beside a broken
    sibling."""
    root = _solution_with_workload(tmp_path)
    build_path, _ = _build(root, tmp_path)
    _write(
        root,
        "sibling.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: sibling\nspec:\n  workspace: [ghost]\n",
    )

    finalize_and_distribute_deploy_audit(
        open_solution(root).require_valid(deployments=["app"]),
        "app",
        build_path,
        execution_id="11111111-1111-1111-1111-111111111111",
        started_at=datetime.now(timezone.utc) - timedelta(seconds=5),
        duration_seconds=5.0,
        run_diagnostics=Diagnostics(),
    )

    assert _manifest(root)["validation"] == {
        "scope": ["app"],
        "outside_scope": 1,
        "failed_outside_scope": ["sibling.yaml"],
    }


def test_manifest_has_no_validation_record_for_a_whole_solution_check(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path)
    build_path, _ = _build(root, tmp_path)

    _finalize(root, build_path)

    assert "validation" not in _manifest(root)


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_manifest_records_the_commit_of_a_path_remote_beside_the_solution(tmp_path: Path, _terraform_stub):
    """`path: ../infra-sibling` is resolved from the solution root, the same way `build run` finds it."""
    root = _solution_with_workload(tmp_path)
    head = _init_repository(_with_path_remote(root, "../infra-sibling"))
    build_path, _ = _build(root, tmp_path)

    _finalize(root, build_path)

    assert _manifest_repository(root)["commit"] == head


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_the_manifest_keeps_the_built_commit_after_the_checkout_moves(tmp_path: Path, _terraform_stub):
    """G1: build and deploy as separate jobs, the checkout moved in between. The deploy ran the build output."""
    root = _solution_with_workload(tmp_path)
    checkout = _with_path_remote(root)
    built = _init_repository(checkout)
    build_path, _ = _build(root, tmp_path)
    _write(checkout, "infra/main.tf", "# a later change\n")
    moved = _commit_all(checkout, "later")

    _finalize(root, build_path)

    assert _manifest_repository(root)["commit"] == built != moved


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_the_manifest_records_that_a_remote_was_built_with_uncommitted_changes(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path)
    checkout = _with_path_remote(root)
    _init_repository(checkout)
    _write(checkout, "infra/main.tf", "# edited, not committed\n")
    build_path, _ = _build(root, tmp_path)

    _finalize(root, build_path)

    assert _manifest_repository(root)["dirty"] is True


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_a_remote_the_build_took_nothing_from_is_listed_without_a_commit(tmp_path: Path, _terraform_stub):
    """Only the chart-based module names it: the build copied no file from it, so there is no tree to record."""
    root = _solution_with_workload(tmp_path)
    _init_repository(_with_path_remote(root, take_source=False))
    build_path, _ = _build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert _manifest_repository(root) == {"url": "https://example.com/org/infra.git"}
    assert _commit_warnings(diagnostics) == []


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_a_path_remote_inside_the_solutions_own_git_tree_records_no_commit(tmp_path: Path, _terraform_stub):
    """A plain folder inside the solution's repository has no commit of its own: `git rev-parse` would walk up and
    report the solution's, so the checkout must hold its own `.git`. The build warns; the deploy does not repeat it."""
    root = _solution_with_workload(tmp_path)
    _with_path_remote(root)
    _init_repository(root)
    build_path, build_diagnostics = _build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert "commit" not in _manifest_repository(root)
    assert len(_commit_warnings(build_diagnostics)) == 1
    assert _commit_warnings(diagnostics) == []


def test_a_path_remote_that_is_not_a_git_checkout_records_no_commit(tmp_path: Path, _terraform_stub):
    """A plain copy has no commit of its own."""
    root = _solution_with_workload(tmp_path)
    _with_path_remote(root)
    build_path, build_diagnostics = _build(root, tmp_path)

    diagnostics = _finalize(root, build_path)

    assert "commit" not in _manifest_repository(root)
    [warning] = _commit_warnings(build_diagnostics)
    assert "infra-remote" in warning.message
    assert "not a git checkout" in warning.message
    assert _commit_warnings(diagnostics) == []


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_the_solution_commit_is_the_one_the_build_recorded(tmp_path: Path, _terraform_stub, _no_ci_commit):
    root = _solution_with_workload(tmp_path)
    built = _init_repository(root)
    build_path, _ = _build(root, tmp_path)
    _write(root, "notes.md", "# a later change\n")
    moved = _commit_all(root, "later")

    _finalize(root, build_path)

    manifest = _manifest(root)
    assert manifest["commit_sha"] == built != moved
    assert manifest["commit_dirty"] is False


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_the_manifest_records_that_the_solution_was_built_with_uncommitted_changes(
    tmp_path: Path, _terraform_stub, _no_ci_commit
):
    root = _solution_with_workload(tmp_path)
    _init_repository(root)
    _write(root, "environment.yaml", (root / "environment.yaml").read_text(encoding="utf-8") + "# edited\n")
    build_path, _ = _build(root, tmp_path)

    _finalize(root, build_path)

    assert _manifest(root)["commit_dirty"] is True


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_an_older_build_without_the_record_is_read_at_deploy(tmp_path: Path, _terraform_stub, _no_ci_commit):
    """R2's fallback: a deploy of a build made before the record keeps today's deploy-time read."""
    root = _solution_with_workload(tmp_path)
    checkout = _with_path_remote(root, "../infra-sibling")
    _init_repository(checkout)
    _init_repository(root)
    build_path, _ = _build(root, tmp_path)
    _as_an_older_build(build_path)
    _write(checkout, "infra/main.tf", "# a later change\n")
    remote_now = _commit_all(checkout, "later")
    _write(root, "notes.md", "# a later change\n")
    solution_now = _commit_all(root, "later")

    _finalize(root, build_path)

    manifest = _manifest(root)
    assert manifest["artifacts"]["repositories"]["infra-remote"] == {
        "url": "https://example.com/org/infra.git",
        "commit": remote_now,
    }
    assert manifest["commit_sha"] == solution_now
    assert "commit_dirty" not in manifest
    assert manifest["commit_ref"] == "main"  # read with the commit, from the same checkout


def test_an_older_build_with_a_path_remote_that_is_not_a_checkout_warns_at_deploy(tmp_path: Path, _terraform_stub):
    root = _solution_with_workload(tmp_path)
    _with_path_remote(root)
    build_path, _ = _build(root, tmp_path)
    _as_an_older_build(build_path)

    diagnostics = _finalize(root, build_path)

    assert "commit" not in _manifest_repository(root)
    assert len(_commit_warnings(diagnostics)) == 1


# ---------------------------------------------------------------------------
# spec.audit.require_remote_commits: the build warns, only the deploy fails
# (docs/design/remote-commit-provenance.md, "`spec.audit.require_remote_commits`")
# ---------------------------------------------------------------------------


def _requiring_commits(tmp_path: Path, *, required: bool = True) -> Path:
    """`_solution_root()` (Terraform only, so `deploy_run()` gets past readiness), in git, with the option set."""
    root = _solution_root(tmp_path)
    _add_configuration(root, f"  audit:\n    require_remote_commits: {'true' if required else 'false'}\n")
    _init_repository(root)
    return root


def _error_codes(diagnostics: Diagnostics) -> list:
    return [d.code for d in diagnostics.errors]


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_a_clean_build_deploys_with_the_option_on(tmp_path: Path, _terraform_stub, _no_ci_commit):
    root = _requiring_commits(tmp_path)
    build_path, build_diagnostics = _build(root, tmp_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert {d.code for d in build_diagnostics.warnings}.isdisjoint(
        {"remote_checkout_dirty", "audit_remote_commit_unavailable"}
    )
    assert diagnostics.ok, diagnostics.messages()


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_an_uncommitted_edit_builds_but_does_not_deploy_with_the_option_on(
    tmp_path: Path, _terraform_stub, _no_ci_commit, monkeypatch
):
    root = _requiring_commits(tmp_path)
    _write(root, "infra/main.tf", "# edited, not committed\n")
    build_path, build_diagnostics = _build(root, tmp_path)
    ran: list = []
    monkeypatch.setattr("strata.integrations.base.run_command", lambda *a, **k: ran.append(a))

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert build_diagnostics.ok
    assert "remote_checkout_dirty" in [d.code for d in build_diagnostics.warnings]
    assert _error_codes(diagnostics) == ["remote_checkout_dirty"]
    assert diagnostics.errors[0].hint is not None
    assert ran == []  # failed before any tool ran


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_an_uncommitted_edit_deploys_with_the_option_off(tmp_path: Path, _terraform_stub, _no_ci_commit):
    root = _requiring_commits(tmp_path, required=False)
    _write(root, "infra/main.tf", "# edited, not committed\n")
    build_path, _ = _build(root, tmp_path)

    assert deploy_run(_context(root), "app", build_path, force=True).ok


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
def test_an_older_build_does_not_deploy_with_the_option_on(tmp_path: Path, _terraform_stub, _no_ci_commit):
    root = _requiring_commits(tmp_path)
    build_path, _ = _build(root, tmp_path)
    _as_an_older_build(build_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert _error_codes(diagnostics) == ["build_remote_provenance_missing"]


def test_a_solution_outside_git_does_not_deploy_with_the_option_on(tmp_path: Path, _terraform_stub, _no_ci_commit):
    root = _solution_root(tmp_path)
    _add_configuration(root, "  audit:\n    require_remote_commits: true\n")
    build_path, build_diagnostics = _build(root, tmp_path)

    diagnostics = deploy_run(_context(root), "app", build_path, force=True)

    assert build_diagnostics.ok
    assert _error_codes(diagnostics) == ["audit_remote_commit_unavailable"]


def test_manifest_marks_an_image_strata_does_not_deliver(tmp_path: Path, _terraform_stub):
    """A Helm module's declared service image is recorded with `delivered: false`; a Compose image carries no
    such key, so a manifest without Helm images is unchanged (docs/design/helm-image-delivery.md, "The SBOM: the declared-only marker")."""
    root = _solution_with_workload(tmp_path)
    module = root / "module-authentik.yaml"
    module.write_text(
        module.read_text().replace(
            "    - name: server\n", "    - name: server\n      image: goauthentik/server:2024.1\n"
        )
    )
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    import json as _json

    manifest = _json.loads(next(layout.audit_dir(root).rglob("_manifest.json")).read_text())
    images = manifest["artifacts"]["images"]
    assert {"name": "server", "image": "goauthentik/server:2024.1", "delivered": False} in images
    assert {"name": "redis", "image": "redis:7"} in images


# ---------------------------------------------------------------------------
# file, warnings, messages and pipeline (docs/design/audit-trail.md, "The audit files")
# ---------------------------------------------------------------------------

_CI_VARIABLES = ("TF_BUILD", "BUILD_BUILDID", "GITHUB_ACTIONS", "GITHUB_RUN_ID")


def _finalize_with(root: Path, build_path: Path, run_diagnostics: Diagnostics):
    return finalize_and_distribute_deploy_audit(
        _context(root),
        "app",
        build_path,
        execution_id="11111111-1111-1111-1111-111111111111",
        started_at=datetime.now(timezone.utc),
        duration_seconds=5.0,
        run_diagnostics=run_diagnostics,
    )


def test_the_manifest_names_the_deployment_file_and_keeps_the_runs_warnings_and_infos(
    tmp_path: Path, _terraform_stub, monkeypatch
):
    for name in _CI_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    run_diagnostics = Diagnostics()
    run_diagnostics.warning("checkout has uncommitted changes")
    run_diagnostics.info("gitops output committed, not pushed")

    _finalize_with(root, build_path, run_diagnostics)

    manifest = _audit_json(root, "_manifest.json")
    assert manifest["file"] == "deployment.yaml"
    assert manifest["warnings"] == ["checkout has uncommitted changes"]
    assert manifest["messages"] == ["gitops output committed, not pushed"]
    assert "errors" not in manifest
    assert "pipeline" not in manifest  # not running in CI


def test_the_manifest_links_the_azure_pipelines_run_that_deployed(tmp_path: Path, _terraform_stub, monkeypatch):
    for name in _CI_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TF_BUILD", "True")
    monkeypatch.setenv("BUILD_BUILDID", "4711")
    monkeypatch.setenv("BUILD_DEFINITIONNAME", "deploy-int")
    monkeypatch.setenv("SYSTEM_COLLECTIONURI", "https://dev.azure.com/acme/")
    monkeypatch.setenv("SYSTEM_TEAMPROJECT", "ops")
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize_with(root, build_path, Diagnostics())

    pipeline = _audit_json(root, "_manifest.json")["pipeline"]
    assert pipeline["system"] == "azure_devops"
    assert (pipeline["run_id"], pipeline["pipeline"]) == ("4711", "deploy-int")
    assert pipeline["url"] == "https://dev.azure.com/acme/ops/_build/results?buildId=4711"


# ---------------------------------------------------------------------------
# stages and the partial status (docs/design/audit-trail.md, "Stages")
# ---------------------------------------------------------------------------


def _stage(name: str, status: str) -> ManifestStageModel:
    return ManifestStageModel(name=name, provisioner="tf_main", status=status)


@pytest.mark.parametrize(
    ("statuses", "run_failed", "expected", "total", "failed"),
    [
        (["success", "success"], False, "success", 2, 0),
        (["success", "failed"], True, "partial", 2, 1),
        (["failed", "skipped"], True, "failed", 1, 1),
        ([], True, "failed", 0, 0),
    ],
)
def test_the_stages_decide_partial_and_the_metrics_count_them(
    tmp_path: Path, _terraform_stub, statuses, run_failed, expected, total, failed
):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    run_diagnostics = Diagnostics()
    if run_failed:
        run_diagnostics.error("Step 'second': deploy failed", location="second")
    stages = [_stage(name, status) for name, status in zip(("first", "second")[: len(statuses)], statuses, strict=True)]

    finalize_and_distribute_deploy_audit(
        _context(root),
        "app",
        build_path,
        execution_id="11111111-1111-1111-1111-111111111111",
        started_at=datetime.now(timezone.utc),
        duration_seconds=5.0,
        run_diagnostics=run_diagnostics,
        stages=stages,
    )

    manifest = _audit_json(root, "_manifest.json")
    metrics = _audit_json(root, "_metrics.json")
    assert manifest["status"] == expected
    assert [s["status"] for s in manifest.get("stages", [])] == statuses
    assert metrics["dimensions"]["outcome"] == ("success" if expected == "success" else "failed")
    assert (metrics["measures"]["stages_total"], metrics["measures"]["stages_failed"]) == (total, failed)


@pytest.mark.parametrize("verified", [True, False, None])
def test_the_manifest_records_the_deployment_checks_and_whether_it_was_verified(
    tmp_path: Path, _terraform_stub, verified
):
    """docs/design/post-deploy-verification.md, D9: `verified` is left out when no check ran."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    checks = [] if verified is None else [ManifestCheckModel(name="e2e", answer="pass", attempts=2)]

    finalize_and_distribute_deploy_audit(
        _context(root),
        "app",
        build_path,
        execution_id="11111111-1111-1111-1111-111111111111",
        started_at=datetime.now(timezone.utc),
        duration_seconds=5.0,
        run_diagnostics=Diagnostics(),
        checks=checks,
        verified=verified,
    )

    manifest = _audit_json(root, "_manifest.json")
    assert manifest.get("verified") is verified
    assert manifest.get("checks") == ([{"name": "e2e", "answer": "pass", "attempts": 2}] if checks else None)
    metrics = _audit_json(root, "_metrics.json")
    state = {True: "verified", False: "verification_failed", None: "not_verified"}[verified]
    assert metrics["dimensions"]["verification"] == state
    assert "verification" in metrics["label_safe"]


def test_the_metrics_count_every_check_and_a_run_failed_only_by_a_check_is_a_verification_failure(
    tmp_path: Path, _terraform_stub
):
    """docs/design/post-deploy-verification.md, D9: `checks_total`/`checks_failed` over the stages' and the
    deployment's checks; a run whose only errors are check answers is `error_category: verification`."""
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    run_diagnostics = Diagnostics()
    run_diagnostics.error("Step 'first': verify check 'web' failed after 3 attempt(s).", code="verify_check_failed")
    stage = ManifestStageModel(
        name="first",
        provisioner="tf_main",
        status="failed",
        checks=[
            ManifestCheckModel(name="web", answer="fail", attempts=3),
            ManifestCheckModel(name="disk", answer="warn", attempts=1),
        ],
    )

    finalize_and_distribute_deploy_audit(
        _context(root),
        "app",
        build_path,
        execution_id="11111111-1111-1111-1111-111111111111",
        started_at=datetime.now(timezone.utc),
        duration_seconds=5.0,
        run_diagnostics=run_diagnostics,
        stages=[stage],
        checks=[ManifestCheckModel(name="e2e", answer="unknown", attempts=1)],
        verified=False,
    )

    metrics = _audit_json(root, "_metrics.json")
    assert (metrics["measures"]["checks_total"], metrics["measures"]["checks_failed"]) == (3, 2)
    assert metrics["error_category"] == "verification"


def test_the_metrics_leave_the_check_counts_out_when_no_check_ran(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    _finalize(root, _run_deploy_and_build(root, tmp_path), run_ok=False)

    metrics = _audit_json(root, "_metrics.json")
    assert "checks_total" not in metrics["measures"] and "checks_failed" not in metrics["measures"]
    assert metrics["error_category"] == "unknown"  # a plain step failure is not a verification failure


# ---------------------------------------------------------------------------
# metrics dimensions and policy counts (docs/design/audit-trail.md, "The audit files")
# ---------------------------------------------------------------------------


def test_the_metrics_name_the_tenant_and_commit_and_count_the_policy_checks(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    _write(
        root,
        "tenant.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: tenant\nmeta:\n  name: acme\nspec:\n"
        "  display_name: Acme\n  geographies: [europe]\n",
    )
    _write(
        root,
        "deployment.yaml",
        "apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: app\nspec:\n"
        "  workspace: main\n  tenant: acme\n  environments:\n    - prd\n",
    )
    build_path = _run_deploy_and_build(root, tmp_path)
    failing = _policy_result().model_copy(update={"policy_name": "checkov_policy", "passed": False})
    write_policy_results(build_path, [_policy_result(), failing])

    _finalize(root, build_path)

    manifest = _audit_json(root, "_manifest.json")
    metrics = _audit_json(root, "_metrics.json")
    assert metrics["dimensions"]["tenant"] == "acme"
    assert metrics["dimensions"].get("commit_sha") == manifest.get("commit_sha")
    assert (metrics["measures"]["policy_checks_total"], metrics["measures"]["policy_checks_failed"]) == (2, 1)


def test_the_metrics_leave_the_policy_counts_out_when_no_policy_was_judged(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    measures = _audit_json(root, "_metrics.json")["measures"]
    assert "policy_checks_total" not in measures and "policy_checks_failed" not in measures


def test_the_metrics_say_why_a_run_failed(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)
    denied = _policy_result().model_copy(update={"enforcement": "deny", "passed": False})
    write_policy_results(build_path, [denied])

    _finalize(root, build_path, run_ok=False)

    assert _audit_json(root, "_metrics.json")["error_category"] == "policy"


def test_a_successful_run_has_no_error_category(tmp_path: Path, _terraform_stub):
    root = _solution_root(tmp_path)
    build_path = _run_deploy_and_build(root, tmp_path)

    _finalize(root, build_path)

    assert "error_category" not in _audit_json(root, "_metrics.json")
