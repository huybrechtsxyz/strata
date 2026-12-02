#!/usr/bin/env python3
"""Per-customer scale (docs/design/asset-management.md, C6): ~300 customers, each one asset, one tenant and one
deployment, plus one version document pinning every customer.

Built on a copy of the example solution under `config/`. Absolute timings depend on the machine and on how
fast the OS opens freshly written files, so nothing here asserts a wall-clock budget for loading. What is
asserted is behaviour that must stay true at size: the solution still validates, a build touches only its
own customer, and validation/graph cost grows about linearly with the customer count (a per-reference scan
of the whole index once made both quadratic).
"""

import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from strata.controllers.build_controller import build_run
from strata.controllers.graph_controller import build_reference_graph
from strata.controllers.solution_context import SolutionContext, open_solution
from strata.models.common_models import PlatformKind

SMALL = 100
LARGE = 300

#: Linear growth from SMALL to LARGE is 3x and quadratic is 9x. Best-of-three timings measure 2-3x on linear code;
#: the per-reference index scan this guards against measured 6x for the graph.
MAX_GROWTH = 4.5


def _repo_config_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "config"


pytestmark = [
    pytest.mark.skipif(not _repo_config_dir().exists(), reason="example config not present"),
    pytest.mark.slow,
]


def _code(i: int) -> str:
    return f"c{1000 + i}"


def _generate_customers(root: Path, customers: int) -> None:
    for folder in ("customers", "assets", "deployments", "versions"):
        (root / folder).mkdir(exist_ok=True)
    pins = []
    for i in range(customers):
        code = _code(i)
        (root / "customers" / f"{code}.yaml").write_text(
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: tenant\nmeta:\n  name: {code}\nspec:\n"
            "  display_name: Customer\n  geographies: [europe]\n",
            encoding="utf-8",
        )
        (root / "assets" / f"{code}-api.yaml").write_text(
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: asset\nmeta:\n  name: {code}-api\nspec:\n"
            f"  location:\n    url: https://git.example.com/customers/{code}-api.git\n    reference: v1.0.0\n"
            "    integration: git-customers\n  source_path: openapi\n",
            encoding="utf-8",
        )
        (root / "deployments" / f"prd-{code}.yaml").write_text(
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: prd-{code}-deployment\nspec:\n"
            f"  extends: deploy-base\n  environments: [prd]\n  tenant: {code}\n  version: prd-customers\n"
            f"  assets:\n    - slot: api\n      asset: {code}-api\n",
            encoding="utf-8",
        )
        pins.append(f"      {code}-api: v1.1.0\n")
    (root / "versions" / "prd-customers.yaml").write_text(
        "apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: prd-customers\nspec:\n"
        "  pins:\n    assets:\n" + "".join(pins),
        encoding="utf-8",
    )


@dataclass
class _Scaled:
    root: Path
    customers: int
    context: SolutionContext


def _build(tmp_path_factory: pytest.TempPathFactory, customers: int) -> _Scaled:
    root = tmp_path_factory.mktemp(f"scale-{customers}") / "sln"
    shutil.copytree(_repo_config_dir(), root, ignore=shutil.ignore_patterns(".strata", "build"))
    _generate_customers(root, customers)
    for path in root.rglob("*.yaml"):  # a first read of a new file can be far slower than loading it
        path.read_bytes()
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()[:5]
    return _Scaled(root=root, customers=customers, context=context)


@pytest.fixture(scope="module")
def small(tmp_path_factory) -> _Scaled:
    return _build(tmp_path_factory, SMALL)


@pytest.fixture(scope="module")
def large(tmp_path_factory) -> _Scaled:
    return _build(tmp_path_factory, LARGE)


def _best_of(runs: int, action: Callable[[], object]) -> float:
    best = float("inf")
    for _ in range(runs):
        started = time.perf_counter()
        action()
        best = min(best, time.perf_counter() - started)
    return best


def test_a_solution_with_hundreds_of_customers_validates_clean(large: _Scaled):
    findings = large.context.resolve()

    assert [d.message for d in findings.errors] == []
    assert len(large.context.controller.index.all_of(PlatformKind.ASSET)) >= LARGE
    # Only the example's own stale pins: nothing about a generated customer.
    assert not [d for d in findings.warnings if "c1" in d.message]


def test_every_customer_deployment_reaches_its_own_asset_in_the_graph(large: _Scaled):
    edges = build_reference_graph(large.context.controller.index)

    to_assets = {(e.source_name, e.target_name) for e in edges if e.target_kind == "asset" and e.resolved}
    for i in range(LARGE):
        assert (f"prd-{_code(i)}-deployment", f"{_code(i)}-api") in to_assets
    assert all(e.resolved for e in edges if e.source_name.startswith("prd-c1"))


@pytest.fixture
def terraform_on_path(monkeypatch):
    """The example requires terraform >= 1.7 at build preflight; CI runners do not have it."""
    import strata.integrations.base as base_module
    from strata.utils.transport import CommandResult

    real_which, real_run = shutil.which, base_module.run_command

    def _which(cmd: str) -> str | None:
        return f"/usr/bin/{cmd}" if cmd == "terraform" else real_which(cmd)

    def _run(args, **kwargs):
        if Path(args[0]).stem == "terraform":
            return CommandResult(returncode=0, stdout="Terraform v1.9.2", stderr="")
        return real_run(args, **kwargs)

    monkeypatch.setattr(base_module.shutil, "which", _which)
    monkeypatch.setattr(base_module, "run_command", _run)


def test_a_build_touches_only_its_own_customers_asset(large: _Scaled, tmp_path: Path, terraform_on_path):
    steps: list[str] = []
    middle = _code(LARGE // 2)

    diagnostics = build_run(
        large.context, f"prd-{middle}-deployment", tmp_path / "build", dry_run=True, on_step=steps.append
    )

    assert diagnostics.ok
    text = "\n".join(steps)
    assert f"asset '{middle}-api'" in text
    assert not [i for i in range(LARGE) if _code(i) != middle and f"'{_code(i)}-api'" in text]


def test_validation_cost_grows_about_linearly_with_the_customer_count(small: _Scaled, large: _Scaled):
    def validate(scaled: _Scaled) -> Callable[[], object]:
        return lambda: SolutionContext(
            controller=scaled.context.controller, diagnostics=type(scaled.context.diagnostics)()
        ).resolve()

    growth = _best_of(3, validate(large)) / _best_of(3, validate(small))

    assert growth < MAX_GROWTH, f"{SMALL} -> {LARGE} customers made validation {growth:.1f}x slower (linear is 3x)"


def test_the_reference_graph_grows_about_linearly_with_the_customer_count(small: _Scaled, large: _Scaled):
    small_time = _best_of(5, lambda: build_reference_graph(small.context.controller.index))
    large_time = _best_of(5, lambda: build_reference_graph(large.context.controller.index))

    growth = large_time / small_time
    assert growth < MAX_GROWTH, f"{SMALL} -> {LARGE} customers made the graph {growth:.1f}x slower (linear is 3x)"


# ---------------------------------------------------------------------------
# Promoting one customer of many (docs/design/selective-promotion.md, Cost)
# ---------------------------------------------------------------------------

RINGS = (("qas", 1, "v1.5.0"), ("prd", 2, "v1.4.0"))


def _generate_rings(root: Path, customers: int) -> None:
    """Each customer in two rings: one tagged ring document per ring pins every customer's asset, and one
    deployment per customer per ring binds that customer's asset."""
    for folder in ("customers", "assets", "deployments", "versions"):
        (root / folder).mkdir(exist_ok=True)
    for i in range(customers):
        code = _code(i)
        (root / "customers" / f"{code}.yaml").write_text(
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: tenant\nmeta:\n  name: {code}\nspec:\n"
            "  display_name: Customer\n  geographies: [europe]\n",
            encoding="utf-8",
        )
        (root / "assets" / f"{code}-api.yaml").write_text(
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: asset\nmeta:\n  name: {code}-api\nspec:\n"
            f"  location:\n    url: https://git.example.com/customers/{code}-api.git\n    reference: v1.0.0\n"
            "    integration: git-customers\n  source_path: openapi\n",
            encoding="utf-8",
        )
    for ring, order, value in RINGS:
        pins = "".join(f"      {_code(i)}-api: {value}\n" for i in range(customers))
        (root / "versions" / f"ring-{ring}.yaml").write_text(
            f"apiVersion: strata.huybrechts.xyz/v2\nkind: version\nmeta:\n  name: ring-{ring}\nspec:\n"
            f"  promotion: {{ring: {ring}, order: {order}}}\n  pins:\n    assets:\n" + pins,
            encoding="utf-8",
        )
        for i in range(customers):
            code = _code(i)
            (root / "deployments" / f"{ring}-{code}.yaml").write_text(
                f"apiVersion: strata.huybrechts.xyz/v2\nkind: deployment\nmeta:\n  name: {ring}-{code}\nspec:\n"
                f"  extends: deploy-base\n  environments: [prd]\n  tenant: {code}\n  version: ring-{ring}\n"
                f"  assets:\n    - slot: api\n      asset: {code}-api\n",
                encoding="utf-8",
            )


@pytest.fixture(scope="module")
def rings(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("rings") / "sln"
    shutil.copytree(_repo_config_dir(), root, ignore=shutil.ignore_patterns(".strata", "build"))
    _generate_rings(root, LARGE)
    return root


def test_promoting_one_customer_of_hundreds_changes_one_entry_and_walks_each_deployment_once(rings: Path, monkeypatch):
    """`promote apply --key` over 300 customers in two rings: one pin changes, one deployment is named, and every
    deployment is walked once (the matrix the view and K11 share), however many customers there are."""
    import strata.controllers.pinnable_targets as pinnable_targets_module
    from strata.controllers.promotion_controller import apply_promotion

    context = open_solution(rings)
    assert context.ok, context.diagnostics.messages()[:5]
    calls: list[str] = []
    original = pinnable_targets_module.documents_reached_by_deployment

    def counting(index, deployment, source, *, enabled_only=False):
        calls.append(deployment.meta.name)
        return original(index, deployment, source, enabled_only=enabled_only)

    monkeypatch.setattr(pinnable_targets_module, "documents_reached_by_deployment", counting)
    path = rings / "versions" / "ring-prd.yaml"
    before = path.read_text(encoding="utf-8").splitlines()
    middle = _code(LARGE // 2)

    result = apply_promotion("main", "prd", context.controller.index, keys=[f"assets/{middle}-api"])

    after = path.read_text(encoding="utf-8").splitlines()
    assert [line for line in before if line not in after] == [f"      {middle}-api: v1.4.0"]
    assert (result.selected, result.total) == (1, LARGE)
    assert result.deployments == [f"prd-{middle}"]
    assert len(calls) == len(set(calls)), "a deployment was walked more than once"
    assert {f"qas-{_code(i)}" for i in range(LARGE)} <= set(calls)


# ---------------------------------------------------------------------------
# Deployed versus pinned over a long audit history (docs/design/deployed-state.md, D3 and Cost)
# ---------------------------------------------------------------------------

#: Records per deployment in the sink: about a year of weekly deploys.
HISTORY = 50


def _add_audit_sink(root: Path) -> None:
    """A git audit remote and sink on the example solution, as the real consumer has."""
    import yaml

    solution_path = root / "strata.yaml"
    solution = yaml.safe_load(solution_path.read_text(encoding="utf-8"))
    solution["spec"]["remotes"].append(
        {"name": "audit-repo", "type": "git", "url": "https://git.example.com/audit.git", "reference": "main"}
    )
    solution_path.write_text(yaml.safe_dump(solution, sort_keys=False), encoding="utf-8")
    configuration_path = root / "configuration.yaml"
    configuration = yaml.safe_load(configuration_path.read_text(encoding="utf-8"))
    configuration["spec"]["audit"] = {
        "sinks": [{"name": "archive", "git": {"remote": "audit-repo", "branch": "main", "path": "records"}}]
    }
    configuration_path.write_text(yaml.safe_dump(configuration, sort_keys=False), encoding="utf-8")


def _write_history(checkout: Path, customers: int) -> None:
    """`HISTORY` deploys of every qas deployment, laid out as the write side lays them out; the newest ran the pin."""
    import json

    for i in range(customers):
        deployment = f"qas-{_code(i)}"
        for week in range(HISTORY):
            stamp = f"2026{1 + week // 28:02d}{1 + week % 28:02d}-090000"
            started = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}T09:00:00+00:00"
            value = "v1.5.0" if week == HISTORY - 1 else f"v1.{week // 10}.0"
            folder = checkout / "records" / "main" / deployment / stamp
            folder.mkdir(parents=True)
            (folder / "_manifest.json").write_text(
                json.dumps(
                    {
                        "execution_id": f"{deployment}-{week}",
                        "action": "deploy",
                        "version": "2.15.0",
                        "deployment": deployment,
                        "workspace": "main",
                        "started_at": started,
                        "status": "success",
                        "artifacts": {"platform": {"hash": "sha256:abc", "path": "resolved.yaml"}},
                        "pins": {f"assets/{_code(i)}-api": {"value": value, "document": "ring-qas"}},
                        "versions": ["ring-qas"],
                        "pinned_by": "spec.version",
                    }
                ),
                encoding="utf-8",
            )


@pytest.fixture(scope="module")
def audited_rings(tmp_path_factory) -> tuple[Path, Path]:
    base = tmp_path_factory.mktemp("audited")
    root = base / "sln"
    shutil.copytree(_repo_config_dir(), root, ignore=shutil.ignore_patterns(".strata", "build"))
    _generate_rings(root, LARGE)
    _add_audit_sink(root)
    checkout = base / "audit-checkout"
    _write_history(checkout, LARGE)
    return root, checkout


def test_deploy_status_over_a_long_history_parses_about_one_record_per_deployment(
    audited_rings: tuple[Path, Path], monkeypatch
):
    """300 deployments with 50 records each (15,000 manifests): the layout index parses the newest record of each
    deployment only, and each deployment is walked once. The time is recorded, not asserted (Q2 is decided from it)."""
    import strata.controllers.deployed_state as deployed_state_module
    import strata.controllers.pinnable_targets as pinnable_targets_module

    root, checkout = audited_rings
    monkeypatch.setattr(deployed_state_module, "read_sink_checkout", lambda *args: checkout)
    calls: list[str] = []
    original = pinnable_targets_module.documents_reached_by_deployment

    def counting(index, deployment, source, *, enabled_only=False):
        calls.append(deployment.meta.name)
        return original(index, deployment, source, enabled_only=enabled_only)

    monkeypatch.setattr(pinnable_targets_module, "documents_reached_by_deployment", counting)
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()[:5]

    started = time.perf_counter()
    result = deployed_state_module.deployed_state(context, ring="qas")
    elapsed = time.perf_counter() - started

    assert len(result.rows) == LARGE
    assert {row.state for row in result.rows} == {"current"}
    assert result.parsed == LARGE, "more than the newest record of a deployment was parsed"
    assert len(calls) == len(set(calls)), "a deployment was walked more than once"
    print(f"\ndeploy status: {LARGE} deployments, {LARGE * HISTORY} records, {result.parsed} parsed, {elapsed:.2f}s")
