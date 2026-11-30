#!/usr/bin/env python3
"""`promote apply --key/--dry-run` and the deployments it names (docs/work/selective-promotion.md, Phase 1).

The fixture is the doc's worked example: workspace `shop` in three rings (`ring-dev`, `ring-qas`, `ring-prd`), each
ring document pinning a platform asset every deployment uses plus one asset per customer, and an untagged `core`
document that the `billing` workspace lists too. Each customer's deployment binds its own asset to the workspace's
`api` slot, so `pinnable_targets()` sees what each deployment really uses.
"""

import difflib
import json
from datetime import date
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from strata.commands.cli import cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE
from strata.controllers.promotion_controller import (
    PromotionStatusRow,
    apply_promotion,
    filter_status_rows,
    select_keys,
)
from strata.controllers.solution_context import SolutionContext, open_solution
from strata.utils.errors import UsageError

_HEADER = "apiVersion: strata.huybrechts.xyz/v2\nkind: {kind}\nmeta:\n  name: {name}\nspec:\n"
CUSTOMERS = ("contoso", "fabrikam", "northwind")
RINGS = {"dev": 1, "qas": 2, "prd": 3}


def _write(root: Path, relative: str, kind: str, name: str, spec: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HEADER.format(kind=kind, name=name) + spec, encoding="utf-8")


def _asset(root: Path, name: str) -> None:
    _write(
        root,
        f"assets/{name}.yaml",
        "asset",
        name,
        f"  source_path: api\n  location:\n    url: https://git.example.com/{name}.git\n    reference: v1.0.0\n",
    )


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


RING_QAS = """apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: ring-qas
spec:
  promotion: {ring: qas, order: 2}
  pins:
    assets:
      platform-docs: v2.1.0
      contoso-api: v1.4.0
      fabrikam-api:
        version: v1.5.0
        status: held
        reason: hold until the March maintenance window
      northwind-api: v1.3.0
"""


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
    (root / "strata.yaml").write_text(_HEADER.format(kind="solution", name="s") + "  {}\n", encoding="utf-8")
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
        _asset(root, name)
    _workspace(root, "shop", {"api": "contoso-api", "docs": "platform-docs", "schema": "shared-schema"})
    _workspace(root, "billing", {"schema": "shared-schema"})

    _ring(root, "dev", {"platform-docs": "v2.2.0", "contoso-api": "v1.5.0", "fabrikam-api": "v1.5.0",
                        "northwind-api": "v1.3.0"})  # fmt: skip
    (root / "versions" / "ring-qas.yaml").write_text(RING_QAS, encoding="utf-8")
    _ring(root, "prd", {"platform-docs": "v2.1.0", "contoso-api": "v1.4.0", "fabrikam-api": "v1.4.0",
                        "northwind-api": "v1.3.0"})  # fmt: skip
    _write(root, "versions/core.yaml", "version", "core", "  pins:\n    assets:\n      shared-schema: v3.0.0\n")

    for ring in RINGS:
        for customer in CUSTOMERS:
            _write(
                root,
                f"deployments/{ring}-{customer}.yaml",
                "deployment",
                f"{ring}-{customer}",
                f"  workspace: shop\n  environments: [prd]\n  version: [ring-{ring}, core]\n"
                f"  assets:\n    - slot: api\n      asset: {customer}-api\n",
            )
    _write(
        root,
        "deployments/billing.yaml",
        "deployment",
        "billing-prd",
        "  workspace: billing\n  environments: [prd]\n  version: core\n",
    )
    return root


def _open(root: Path) -> SolutionContext:
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    return context


def _qas(root: Path) -> dict:
    return yaml.safe_load((root / "versions" / "ring-qas.yaml").read_text(encoding="utf-8"))["spec"]["pins"]["assets"]


def _snapshot(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted((root / "versions").glob("*.yaml"))}


# ---------------------------------------------------------------------------
# select_keys(): the one matcher (K1, K10)
# ---------------------------------------------------------------------------


def test_select_keys_matches_exact_and_glob_patterns_case_sensitively():
    keys = ["assets/contoso-api", "assets/c1001-api", "assets/c1002-api", "remotes/iac"]

    selection = select_keys(["assets/c10*", "remotes/iac", "assets/Contoso-api"], keys)

    assert selection.errors == []
    assert selection.matched["assets/c10*"] == {"assets/c1001-api", "assets/c1002-api"}
    assert selection.matched["assets/Contoso-api"] == set()
    assert selection.keys == {"assets/c1001-api", "assets/c1002-api", "remotes/iac"}


def test_select_keys_reports_an_unknown_category_but_not_a_wildcard_one():
    selection = select_keys(["asset/contoso-api", "*/contoso-api"], ["assets/contoso-api"])

    assert selection.errors == [
        "--key 'asset/contoso-api': unknown category 'asset' (images, charts, remotes, artifacts, assets)."
    ]
    assert selection.matched["*/contoso-api"] == {"assets/contoso-api"}


# ---------------------------------------------------------------------------
# Without --key, nothing changes (K2)
# ---------------------------------------------------------------------------


def test_without_key_every_ring_key_is_written_as_before(shop: Path):
    result = apply_promotion("shop", "qas", _open(shop).controller.index)

    assert {(target, owner) for _, target, _, owner in result.written} == {
        ("platform-docs", "ring-qas"),
        ("contoso-api", "ring-qas"),
        ("fabrikam-api", "ring-qas"),
        ("northwind-api", "ring-qas"),
    }
    assert result.skipped == [("assets/shared-schema", "core", "shared")]
    assert result.selection is None and (result.selected, result.total) == (5, 5)
    assert _qas(shop)["fabrikam-api"]["status"] == "current"  # the hold is cleared, as today


# ---------------------------------------------------------------------------
# One customer (K3, K4) and the deployments to redeploy (K11)
# ---------------------------------------------------------------------------


def test_one_key_changes_exactly_one_entry_and_names_one_deployment(shop: Path):
    before = (shop / "versions" / "ring-qas.yaml").read_text(encoding="utf-8")

    result = apply_promotion("shop", "qas", _open(shop).controller.index, keys=["assets/contoso-api"])

    assert result.written == [("assets", "contoso-api", "v1.5.0", "ring-qas")]
    assert result.previous == {("assets", "contoso-api", "ring-qas"): "v1.4.0"}
    assert result.skipped == []  # the shared core key is not selected, so it is not reported
    assert (result.selected, result.total, result.selection) == (1, 5, ("assets/contoso-api",))
    assert result.deployments == ["qas-contoso"]

    after = (shop / "versions" / "ring-qas.yaml").read_text(encoding="utf-8")
    changes = [line for line in difflib.ndiff(before.splitlines(), after.splitlines()) if line.startswith(("- ", "+ "))]
    assert changes == [
        "-       contoso-api: v1.4.0",
        "+       contoso-api:",
        "+         version: v1.5.0",
        "+         status: current",
        f"+         reviewed: {date.today().isoformat()}",
    ]


def test_a_glob_and_several_patterns_select_their_union(shop: Path):
    index = _open(shop).controller.index

    result = apply_promotion("shop", "qas", index, keys=["assets/c*-api", "assets/northwind-api"], dry_run=True)

    assert sorted(target for _, target, _, _ in result.written) == ["contoso-api", "northwind-api"]
    assert result.selected == 2


def test_a_platform_key_every_deployment_uses_names_all_of_them(shop: Path):
    result = apply_promotion("shop", "qas", _open(shop).controller.index, keys=["assets/platform-docs"])

    assert result.deployments == ["qas-contoso", "qas-fabrikam", "qas-northwind"]


def test_a_key_rewritten_at_the_same_value_names_no_deployment(shop: Path):
    result = apply_promotion("shop", "qas", _open(shop).controller.index, keys=["assets/northwind-api"])

    assert result.written == [("assets", "northwind-api", "v1.3.0", "ring-qas")]
    assert not result.changed(result.written[0])
    assert result.deployments == []


# ---------------------------------------------------------------------------
# Pattern errors: collected, nothing written (K3)
# ---------------------------------------------------------------------------


def test_pattern_errors_are_reported_together_and_nothing_is_written(shop: Path):
    before = _snapshot(shop)

    with pytest.raises(UsageError) as raised:
        apply_promotion("shop", "qas", _open(shop).controller.index, keys=["asset/contoso-api", "assets/wingtip-api"])

    assert str(raised.value).splitlines() == [
        "--key 'asset/contoso-api': unknown category 'asset' (images, charts, remotes, artifacts, assets).",
        "--key 'assets/wingtip-api': matches nothing in ring 'dev'.",
    ]
    assert _snapshot(shop) == before


def test_a_key_only_the_source_pins_is_an_error_naming_version_set(shop: Path):
    _asset(shop, "wingtip-api")
    _ring(shop, "dev", {"platform-docs": "v2.2.0", "contoso-api": "v1.5.0", "fabrikam-api": "v1.5.0",
                        "northwind-api": "v1.3.0", "wingtip-api": "v1.0.0"})  # fmt: skip
    _write(
        shop,
        "deployments/dev-wingtip.yaml",
        "deployment",
        "dev-wingtip",
        "  workspace: shop\n  environments: [prd]\n  version: [ring-dev, core]\n"
        "  assets:\n    - slot: api\n      asset: wingtip-api\n",
    )
    index = _open(shop).controller.index

    with pytest.raises(UsageError, match=r"does not pin \(assets/wingtip-api\).*'strata version set'"):
        apply_promotion("shop", "qas", index, keys=["assets/wingtip-api"])

    # A glob still promotes the rest, and lists only the selected key qas lacks.
    result = apply_promotion("shop", "qas", index, keys=["assets/*-api"], dry_run=True)
    assert sorted(target for _, target, _, _ in result.written) == ["contoso-api", "fabrikam-api", "northwind-api"]
    assert result.skipped == [("assets/wingtip-api", "", "not pinned")]


# ---------------------------------------------------------------------------
# A selected key still meets every existing skip (K3)
# ---------------------------------------------------------------------------


def test_shared_names_every_deployment_the_shared_document_moves(shop: Path):
    """A document `--shared` writes is listed beyond the target wave: here by `billing` and by the prd ring. Every
    deployment that takes the changed pin from it is named, not only the target wave's (K11)."""
    _write(
        shop, "versions/core-next.yaml", "version", "core-next", "  pins:\n    assets:\n      shared-schema: v3.1.0\n"
    )
    for customer in CUSTOMERS:
        _write(
            shop,
            f"deployments/dev-{customer}.yaml",
            "deployment",
            f"dev-{customer}",
            "  workspace: shop\n  environments: [prd]\n  version: [ring-dev, core-next]\n"
            f"  assets:\n    - slot: api\n      asset: {customer}-api\n",
        )

    result = apply_promotion(
        "shop", "qas", _open(shop).controller.index, keys=["assets/shared-schema"], shared=True, dry_run=True
    )

    assert result.written == [("assets", "shared-schema", "v3.1.0", "core")]
    assert result.deployments == [
        "billing-prd",
        "prd-contoso",
        "prd-fabrikam",
        "prd-northwind",
        "qas-contoso",
        "qas-fabrikam",
        "qas-northwind",
    ]


def test_a_selected_shared_key_is_skipped_without_shared_and_written_with_it(shop: Path):
    index = _open(shop).controller.index

    skipped = apply_promotion("shop", "qas", index, keys=["assets/shared-schema"])
    written = apply_promotion("shop", "qas", index, keys=["assets/shared-schema"], shared=True, dry_run=True)

    assert skipped.skipped == [("assets/shared-schema", "core", "shared")] and skipped.written == []
    # dev and qas both list core, so its value cannot move: written, unchanged, nobody to redeploy.
    assert written.written == [("assets", "shared-schema", "v3.0.0", "core")]
    assert written.deployments == []


# ---------------------------------------------------------------------------
# --dry-run (K5)
# ---------------------------------------------------------------------------


def test_dry_run_reports_the_same_result_and_writes_nothing(shop: Path):
    index = _open(shop).controller.index
    before = _snapshot(shop)

    preview = apply_promotion("shop", "qas", index, keys=["assets/contoso-api"], dry_run=True)

    assert _snapshot(shop) == before
    assert preview.dry_run
    assert preview.written == [("assets", "contoso-api", "v1.5.0", "ring-qas")]
    assert preview.deployments == ["qas-contoso"]
    assert preview.paths == {"ring-qas": shop / "versions" / "ring-qas.yaml"}


def _split_prd(shop: Path, *, canary_contoso: str = "v1.4.0") -> None:
    """prd split into a canary wave (Contoso) and a general wave (Fabrikam, Northwind), both pinning both keys."""
    for wave, contoso in (("canary", canary_contoso), ("general", "v1.4.0")):
        _write(
            shop,
            f"versions/ring-prd-{wave}.yaml",
            "version",
            f"ring-prd-{wave}",
            f"  promotion: {{ring: prd, order: 3, wave: {wave}}}\n  pins:\n    assets:\n"
            f"      contoso-api: {contoso}\n      fabrikam-api: v1.4.0\n",
        )
    (shop / "versions" / "ring-prd.yaml").unlink()
    for customer, wave in (("contoso", "canary"), ("fabrikam", "general"), ("northwind", "general")):
        _write(
            shop,
            f"deployments/prd-{customer}.yaml",
            "deployment",
            f"prd-{customer}",
            f"  workspace: shop\n  environments: [prd]\n  version: [ring-prd-{wave}, core]\n"
            f"  assets:\n    - slot: api\n      asset: {customer}-api\n",
        )


def test_wave_and_key_promote_one_key_into_one_wave_of_a_split_ring(shop: Path):
    """K7: `--key` applies inside the wave `--wave` picks; the waveless qas ring is the source for both waves."""
    _split_prd(shop)

    result = apply_promotion("shop", "prd", _open(shop).controller.index, wave="canary", keys=["assets/contoso-api"])

    assert (result.source_version, result.target_version) == ("ring-qas", "ring-prd-canary")
    assert result.written == [("assets", "contoso-api", "v1.4.0", "ring-prd-canary")]  # qas is still at v1.4.0
    assert result.deployments == []
    general = yaml.safe_load((shop / "versions" / "ring-prd-general.yaml").read_text(encoding="utf-8"))
    assert general["spec"]["pins"]["assets"]["contoso-api"] == "v1.4.0"


# ---------------------------------------------------------------------------
# The command: flags, console and JSON
# ---------------------------------------------------------------------------


def _apply(root: Path, *extra: str):
    return CliRunner().invoke(cli, ["promote", "apply", "shop", "qas", "--path", str(root), *extra])


def test_cli_dry_run_groups_by_file_and_names_the_deployment(shop: Path):
    before = _snapshot(shop)

    result = _apply(shop, "--key", "assets/contoso-api", "--dry-run")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "'qas' <- 'ring-dev' (dry run, nothing written, 1 of 5 keys selected)" in result.output
    lines = [line.rstrip() for line in result.output.splitlines()]
    at = lines.index("  versions/ring-qas.yaml")
    assert lines[at + 1] == "    ~  assets/contoso-api  v1.4.0 -> v1.5.0"
    assert "  would redeploy: qas-contoso" in lines
    assert _snapshot(shop) == before


def test_cli_without_key_shows_unchanged_keys_as_rewritten(shop: Path):
    result = _apply(shop, "--dry-run")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "=  assets/northwind-api  v1.3.0  (unchanged, rewritten)" in result.output
    assert "-  assets/shared-schema (core) not promoted" in result.output


def test_cli_json_carries_the_selection_and_the_deployments(shop: Path):
    result = _apply(shop, "--key", "assets/c*", "--key", "assets/northwind-api", "--output", "json")

    assert result.exit_code == EXIT_SUCCESS, result.output
    data = json.loads(result.output)["data"]
    assert data["selection"] == ["assets/c*", "assets/northwind-api"]
    assert data["dry_run"] is False
    assert data["deployments"] == ["qas-contoso"]
    assert data["written"] == [
        {
            "category": "assets",
            "target": "contoso-api",
            "value": "v1.5.0",
            "owner": "ring-qas",
            "previous": "v1.4.0",
            "changed": True,
        },
        {
            "category": "assets",
            "target": "northwind-api",
            "value": "v1.3.0",
            "owner": "ring-qas",
            "previous": "v1.3.0",
            "changed": False,
        },
    ]
    assert data["copied"] == [
        {"category": "assets", "target": "contoso-api", "value": "v1.5.0"},
        {"category": "assets", "target": "northwind-api", "value": "v1.3.0"},
    ]


def test_cli_pattern_errors_exit_usage_and_write_nothing(shop: Path):
    before = _snapshot(shop)

    result = _apply(shop, "--key", "asset/contoso-api", "--key", "assets/wingtip-api")

    assert result.exit_code == EXIT_USAGE
    assert "unknown category 'asset'" in result.output
    assert "matches nothing in ring 'dev'" in result.output
    assert _snapshot(shop) == before


def test_an_end_of_line_comment_on_a_rewritten_scalar_pin(shop: Path):
    """Records what `ruamel.yaml` does when a scalar pin with a trailing comment becomes a map: the comment stays on
    the key's line (`contoso-api:         # waiting on ...`)."""
    path = shop / "versions" / "ring-qas.yaml"
    path.write_text(
        RING_QAS.replace("contoso-api: v1.4.0\n", "contoso-api: v1.4.0  # waiting on a customer sign-off\n"),
        encoding="utf-8",
    )

    apply_promotion("shop", "qas", _open(shop).controller.index, keys=["assets/contoso-api"])

    line = next(line for line in path.read_text(encoding="utf-8").splitlines() if "contoso-api" in line)
    assert line.split() == ["contoso-api:", "#", "waiting", "on", "a", "customer", "sign-off"]
    assert _qas(shop)["contoso-api"]["version"] == "v1.5.0"


# ---------------------------------------------------------------------------
# --changed-only (K6, Phase 2)
# ---------------------------------------------------------------------------


def test_changed_only_writes_the_changed_keys_and_leaves_a_held_pin_alone(shop: Path):
    """Worked example step 7 before Contoso moved: platform-docs and contoso-api change; fabrikam (held, already at
    dev's v1.5.0) and northwind (v1.3.0 in both) do not, and keep their entries byte for byte."""
    before = (shop / "versions" / "ring-qas.yaml").read_text(encoding="utf-8")

    result = apply_promotion("shop", "qas", _open(shop).controller.index, changed_only=True)

    assert sorted(target for _, target, _, _ in result.written) == ["contoso-api", "platform-docs"]
    assert ("assets/fabrikam-api", "ring-qas", "unchanged") in result.skipped
    assert ("assets/northwind-api", "ring-qas", "unchanged") in result.skipped
    assert result.changed_only
    assert result.deployments == ["qas-contoso", "qas-fabrikam", "qas-northwind"]  # platform-docs moves all

    after = (shop / "versions" / "ring-qas.yaml").read_text(encoding="utf-8")
    assert after.split("      fabrikam-api:")[1] == before.split("      fabrikam-api:")[1]
    fabrikam = _qas(shop)["fabrikam-api"]
    assert (fabrikam["status"], fabrikam["reason"]) == ("held", "hold until the March maintenance window")
    assert "reviewed" not in fabrikam


def test_changed_only_composes_with_key(shop: Path):
    result = apply_promotion(
        "shop", "qas", _open(shop).controller.index, keys=["assets/*-api"], changed_only=True, dry_run=True
    )

    assert [target for _, target, _, _ in result.written] == ["contoso-api"]
    assert sorted(target for target, _, reason in result.skipped if reason == "unchanged") == [
        "assets/fabrikam-api",
        "assets/northwind-api",
    ]
    assert result.deployments == ["qas-contoso"]


def test_changed_only_with_nothing_changed_is_a_reported_outcome(shop: Path):
    before = _snapshot(shop)

    result = apply_promotion(
        "shop", "qas", _open(shop).controller.index, keys=["assets/northwind-api"], changed_only=True
    )

    assert result.written == [] and result.copied == [] and result.deployments == []
    assert result.skipped == [("assets/northwind-api", "ring-qas", "unchanged")]
    assert _snapshot(shop) == before


def test_without_changed_only_an_unchanged_held_pin_is_still_rewritten(shop: Path):
    """The default stays every common key (K6): a whole-ring promotion means the ring was reviewed."""
    apply_promotion("shop", "qas", _open(shop).controller.index, keys=["assets/fabrikam-api"])

    fabrikam = _qas(shop)["fabrikam-api"]
    assert fabrikam["status"] == "current" and "reason" not in fabrikam


def test_cli_changed_only_prints_one_count_line_and_carries_the_flag_in_json(shop: Path):
    console = _apply(shop, "--changed-only", "--dry-run")

    assert console.exit_code == EXIT_SUCCESS, console.output
    assert "2 unchanged, left as they are (assets/fabrikam-api, assets/northwind-api)" in console.output
    assert "unchanged, rewritten" not in console.output
    assert "-  assets/shared-schema (core) not promoted" in console.output

    data = json.loads(_apply(shop, "--changed-only", "--dry-run", "--output", "json").output)["data"]
    assert data["changed_only"] is True
    assert {"target": "assets/northwind-api", "owner": "ring-qas", "reason": "unchanged"} in data["skipped"]


def test_cli_changed_only_with_nothing_to_change_says_so(shop: Path):
    result = _apply(shop, "--key", "assets/northwind-api", "--changed-only")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "'qas' <- 'ring-dev' in versions/ring-qas.yaml" in result.output  # nothing written: the header names it
    assert "(nothing written)" in result.output
    assert "1 unchanged, left as they are (assets/northwind-api)" in result.output
    assert "redeploy:" not in result.output


# ---------------------------------------------------------------------------
# promote status --key (K9, Phase 3)
# ---------------------------------------------------------------------------


def _status(root: Path, *extra: str):
    return CliRunner().invoke(cli, ["promote", "status", *extra, "--path", str(root)])


def _status_rows(root: Path, *extra: str) -> list[dict]:
    result = _status(root, *extra, "--output", "json")
    assert result.exit_code == EXIT_SUCCESS, result.output
    return json.loads(result.output)["data"]["rows"]


def test_status_key_shows_one_customer_across_rings(shop: Path):
    result = _status(shop, "shop", "--key", "assets/contoso-api")

    assert result.exit_code == EXIT_SUCCESS, result.output
    rows = [line.split() for line in result.output.splitlines() if "assets/contoso-api" in line]
    assert [(row[0], row[3], row[4]) for row in rows] == [
        ("dev", "assets/contoso-api", "v1.5.0"),
        ("qas", "assets/contoso-api", "v1.4.0"),
        ("prd", "assets/contoso-api", "v1.4.0"),
    ]
    assert "fabrikam" not in result.output


def test_status_key_hides_rows_and_never_changes_one(shop: Path):
    """The filtered rows are exactly the unfiltered rows that match: `behind` included."""
    _split_prd(shop, canary_contoso="v1.5.0")  # general's Contoso pin now trails canary's

    everything = _status_rows(shop, "shop")
    filtered = _status_rows(shop, "shop", "--key", "assets/c*")

    assert filtered == [row for row in everything if row["target"] == "contoso-api"]
    assert [(row["wave"], row["behind"]) for row in filtered if row["ring"] == "prd"] == [
        ("canary", False),
        ("general", True),
    ]


def test_status_key_combines_with_ring_and_with_no_workspace(shop: Path):
    data = json.loads(
        _status(shop, "--ring", "qas", "--key", "assets/shared-schema", "--key", "assets/northwind-api", "--output",
                "json").output
    )["data"]  # fmt: skip

    assert (data["workspace"], data["rings"], data["keys"]) == (
        None,
        ["qas"],
        ["assets/shared-schema", "assets/northwind-api"],
    )
    assert sorted((row["workspace"], row["target"]) for row in data["rows"]) == [
        ("shop", "northwind-api"),
        ("shop", "shared-schema"),
    ]


def test_status_key_matching_nothing_prints_a_note_and_exits_zero(shop: Path):
    result = _status(shop, "shop", "--key", "assets/wingtip-api")

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "(no row matches --key 'assets/wingtip-api')" in result.output
    assert _status_rows(shop, "shop", "--key", "assets/wingtip-api") == []


def test_status_key_with_an_unknown_category_exits_usage(shop: Path):
    result = _status(shop, "shop", "--key", "asset/contoso-api")

    assert result.exit_code == EXIT_USAGE
    assert "unknown category 'asset'" in result.output


def test_status_key_never_matches_the_placeholder_row_of_an_empty_document():
    placeholder = PromotionStatusRow("prd", 3, None, None, None, None, None, behind=False)
    pinned = PromotionStatusRow("prd", 3, None, "assets", "contoso-api", "v1.4.0", "current", behind=False)

    assert filter_status_rows([placeholder, pinned], ["*"]) == [pinned]
