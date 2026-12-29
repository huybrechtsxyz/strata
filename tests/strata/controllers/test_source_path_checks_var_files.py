#!/usr/bin/env python3
"""`strata validate` checks a step's `var_files` on disk where it can (`source_path_checks.py`,
docs/work/central-config-repositories.md, D7): in each asset the slot can hold whose path is plain."""

from pathlib import Path

from strata.controllers.solution_context import open_solution

_CODES = {"var_file_missing", "var_file_unreadable", "var_file_sets_strata", "var_file_overrides_strata_value"}


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _solution(
    tmp_path: Path,
    *,
    default_path: str = "central1/acme/001",
    var_file: str = "deployment.tfvars",
    rebind: str | None = None,
    deployed: bool = True,
) -> Path:
    root = tmp_path / "sln"
    _write(root / "strata.yaml", "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: s\nspec: {}\n")
    _write(root / "infra" / "main.tf", 'variable "size" { type = string }\n')
    rebinding = f"  assets:\n    - {{ slot: deployment_files, asset: {rebind} }}\n" if rebind else ""
    deployment = (
        f"""---
apiVersion: strata.huybrechts.xyz/v2
kind: deployment
meta: {{ name: app }}
spec:
  workspace: main
  environments: [prd]
  properties: {{ customer: acme, sequence: "001" }}
{rebinding}"""
        if deployed
        else ""
    )
    _write(
        root / "documents.yaml",
        f"""apiVersion: strata.huybrechts.xyz/v2
kind: provider
meta: {{ name: p1 }}
spec: {{ type: local, region: local }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: resource
meta: {{ name: r1 }}
spec: {{ provider_type: local, resource_type: server, category: compute }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: environment
meta: {{ name: prd }}
spec: {{}}
---
apiVersion: strata.huybrechts.xyz/v2
kind: asset
meta: {{ name: default-files }}
spec: {{ source_path: "{default_path}" }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: asset
meta: {{ name: other-files }}
spec: {{ source_path: central2/acme/002 }}
---
apiVersion: strata.huybrechts.xyz/v2
kind: workspace
meta: {{ name: main }}
spec:
  providers: [p1]
  resources: [{{ name: r1, resource: r1 }}]
  provisioners:
    - {{ name: tf_main, tool: terraform, source: {{ source_path: infra }} }}
  assets:
    - {{ slot: deployment_files, asset: default-files }}
  execution:
    - name: apply_infra
      provisioner: tf_main
      resources: [r1]
      assets: [deployment_files]
      var_files: [deployment_files/{var_file}]
{deployment}""",
    )
    _write(root / "central1" / "acme" / "001" / "deployment.tfvars", 'size = "small"\n')
    _write(root / "central1" / "acme" / "001" / "bad.tfvars", "strata = {}\n")
    _write(root / "central1" / "acme" / "001" / "broken.tfvars", "size = = 1\n")
    _write(root / "central2" / "acme" / "002" / "other.tfvars", 'size = "large"\n')
    return root


def _findings(root: Path) -> list[tuple[str, str, str | None, str]]:
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    found = context.resolve()
    return [(i.severity.value, i.code, i.location, i.message) for i in found.items if i.code in _CODES]


def test_a_present_valid_file_is_clean(tmp_path: Path):
    assert _findings(_solution(tmp_path)) == []


def test_a_missing_file_is_an_error_at_its_entry(tmp_path: Path):
    [(severity, code, location, message)] = _findings(_solution(tmp_path, var_file="missing.tfvars"))

    assert (severity, code, location) == ("error", "var_file_missing", "spec.execution.0.var_files.0")
    assert "copied from asset 'default-files'" in message
    assert "The build would stop on it." in message


def test_a_file_that_sets_strata_is_an_error(tmp_path: Path):
    assert [f[1] for f in _findings(_solution(tmp_path, var_file="bad.tfvars"))] == ["var_file_sets_strata"]


def test_an_unreadable_file_is_an_error(tmp_path: Path):
    assert [f[1] for f in _findings(_solution(tmp_path, var_file="broken.tfvars"))] == ["var_file_unreadable"]


def test_an_asset_path_with_placeholders_is_left_to_the_build(tmp_path: Path):
    root = _solution(tmp_path, default_path="central1/{customer}/{sequence}", var_file="missing.tfvars")
    assert _findings(root) == []


def test_each_asset_a_deployment_binds_the_slot_to_is_checked(tmp_path: Path):
    """`other-files` holds `other.tfvars`, not `deployment.tfvars`: the rebinding deployment's build would stop."""
    findings = _findings(_solution(tmp_path, rebind="other-files"))

    assert [(f[1], f[2]) for f in findings] == [("var_file_missing", "spec.execution.0.var_files.0")]
    assert "copied from asset 'other-files'" in findings[0][3]


def test_a_workspace_no_deployment_builds_only_warns(tmp_path: Path):
    [(severity, code, _, message)] = _findings(_solution(tmp_path, var_file="missing.tfvars", deployed=False))

    assert (severity, code) == ("warning", "var_file_missing")
    assert "No deployment builds it yet." in message
