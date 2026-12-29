#!/usr/bin/env python3
"""A step's `var_files` in the build: where each file is and what is wrong with one
(`controllers/var_files.py`, docs/work/central-config-repositories.md, D5, D7 and D11)."""

from pathlib import Path

import pytest

from strata.controllers.build_controller import build_run
from strata.controllers.solution_context import open_solution
from strata.controllers.var_files import (
    VarFile,
    VarFileUnreadableError,
    check_var_files,
    environment_key_origins,
    var_file_keys,
    var_file_paths,
)
from strata.models.environment_model import EnvironmentModel
from strata.models.provisioning_model import ProvisioningStepModel


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _file(tmp_path: Path, name: str, content: str | None) -> VarFile:
    path = tmp_path / "assets" / "deployment_files" / name
    if content is not None:
        _write(path, content)
    return VarFile(entry=f"deployment_files/{name}", slot="deployment_files", path=path, from_root="unused")


def _environment(name: str, *keys: str, secrets: tuple[str, ...] = ()) -> EnvironmentModel:
    return EnvironmentModel.model_validate(
        {
            "meta": {"name": name},
            "spec": {
                "variables": [{"key": key, "store": "constant", "value": "x"} for key in keys],
                "secrets": [{"key": key, "store": "environment", "value": key.upper()} for key in secrets],
            },
        }
    )


def _codes(diagnostics) -> dict[str, str]:
    return {
        **{d.code: "warning" for d in diagnostics.warnings if d.code},
        **{d.code: "error" for d in diagnostics.errors if d.code},
    }


# ---------------------------------------------------------------------------
# var_file_paths()
# ---------------------------------------------------------------------------


def test_paths_keep_the_order_and_are_written_from_the_step_root(tmp_path: Path):
    step = ProvisioningStepModel.model_validate(
        {
            "name": "stack",
            "provisioner": "stack",
            "resources": ["platform"],
            "assets": ["deployment_files", "shared"],
            "var_files": ["shared/shared.tfvars", "deployment_files/sub/deployment.tfvars"],
        }
    )
    build = tmp_path / "build"

    files = var_file_paths(step, build, build / "stack")

    assert [f.entry for f in files] == ["shared/shared.tfvars", "deployment_files/sub/deployment.tfvars"]
    assert files[1].path == build / "assets" / "deployment_files" / "sub" / "deployment.tfvars"
    assert [f.from_root for f in files] == [
        "../assets/shared/shared.tfvars",
        "../assets/deployment_files/sub/deployment.tfvars",
    ]


def test_a_nested_root_climbs_further(tmp_path: Path):
    step = ProvisioningStepModel.model_validate(
        {
            "name": "stack",
            "provisioner": "stack",
            "resources": ["platform"],
            "assets": ["deployment_files"],
            "var_files": ["deployment_files/deployment.tfvars"],
        }
    )
    build = tmp_path / "build"

    [file] = var_file_paths(step, build, build / "terraform" / "stack")

    assert file.from_root == "../../assets/deployment_files/deployment.tfvars"


# ---------------------------------------------------------------------------
# environment_key_origins()
# ---------------------------------------------------------------------------


def test_each_key_comes_from_the_last_environment_that_gives_it():
    origins = environment_key_origins(
        [_environment("shared", "location", "size"), _environment("prd", "location", secrets=("db_password",))]
    )
    assert origins == {"location": "prd", "size": "shared", "db_password": "prd"}


# ---------------------------------------------------------------------------
# var_file_keys()
# ---------------------------------------------------------------------------


def test_hcl_keys_without_the_parsers_own(tmp_path: Path):
    path = _write(tmp_path / "a.tfvars", '# a comment\nlocation = "westeurope"\nnetwork = { cidr = "10.0.0.0/16" }\n')
    assert var_file_keys(path) == {"location", "network"}


def test_a_json_file_is_read_as_json(tmp_path: Path):
    path = _write(tmp_path / "a.tfvars.json", '{"location": "westeurope", "size": 3}')
    assert var_file_keys(path) == {"location", "size"}


def test_an_empty_file_sets_nothing(tmp_path: Path):
    assert var_file_keys(_write(tmp_path / "a.tfvars", "")) == set()


@pytest.mark.parametrize(("name", "content"), [("a.tfvars", "a = = 1\n"), ("a.tfvars.json", "{not json")])
def test_an_invalid_file_is_unreadable(tmp_path: Path, name: str, content: str):
    with pytest.raises(VarFileUnreadableError):
        var_file_keys(_write(tmp_path / name, content))


def test_a_json_file_that_is_not_a_map_is_unreadable(tmp_path: Path):
    with pytest.raises(VarFileUnreadableError, match="not a map"):
        var_file_keys(_write(tmp_path / "a.tfvars.json", "[1, 2]"))


# ---------------------------------------------------------------------------
# check_var_files()
# ---------------------------------------------------------------------------


def test_a_present_valid_file_is_clean(tmp_path: Path):
    files = [_file(tmp_path, "deployment.tfvars", 'size = "large"\n')]
    assert _codes(check_var_files("stack", files)) == {}


def test_a_missing_file_names_the_folder_and_the_asset(tmp_path: Path):
    found = check_var_files(
        "stack", [_file(tmp_path, "missing.tfvars", None)], assets={"deployment_files": "central1-files"}
    )

    assert _codes(found) == {"var_file_missing": "error"}
    message = found.errors[0].message
    assert "'deployment_files/missing.tfvars'" in message
    assert "copied from asset 'central1-files'" in message


def test_an_unreadable_file_is_an_error(tmp_path: Path):
    found = check_var_files("stack", [_file(tmp_path, "broken.tfvars", "a = = 1\n")])
    assert _codes(found) == {"var_file_unreadable": "error"}


@pytest.mark.parametrize("name", ["strata", "strata_secrets"])
def test_a_file_that_sets_strata_is_an_error(tmp_path: Path, name: str):
    found = check_var_files("stack", [_file(tmp_path, "bad.tfvars", f"{name} = {{}}\n")])

    assert _codes(found) == {"var_file_sets_strata": "error"}
    assert f"sets '{name}'" in found.errors[0].message


def test_an_overlap_with_an_environment_key_the_root_declares_is_a_warning(tmp_path: Path):
    files = [_file(tmp_path, "deployment.tfvars", 'location = "westeurope"\nsize = "large"\n')]

    found = check_var_files(
        "stack",
        files,
        declared_variables={"location", "size", "strata"},
        environment_keys={"location": "prd", "unrelated": "prd"},
    )

    assert _codes(found) == {"var_file_overrides_strata_value": "warning"}
    assert "sets 'location', which environment 'prd' also gives" in found.warnings[0].message


def test_an_overlap_on_a_secret_is_a_warning_too(tmp_path: Path):
    files = [_file(tmp_path, "deployment.tfvars", 'db_password = "x"\n')]
    keys = environment_key_origins([_environment("prd", secrets=("db_password",))])

    found = check_var_files("stack", files, declared_variables={"db_password"}, environment_keys=keys)

    assert _codes(found) == {"var_file_overrides_strata_value": "warning"}


def test_no_warning_for_a_key_the_root_module_does_not_declare(tmp_path: Path):
    """Terraform reads a `TF_VAR_<key>` only for a declared variable, so nothing is overridden."""
    files = [_file(tmp_path, "deployment.tfvars", 'location = "westeurope"\n')]

    found = check_var_files("stack", files, declared_variables={"size"}, environment_keys={"location": "prd"})

    assert _codes(found) == {}


def test_two_files_that_set_the_same_key_are_not_reported(tmp_path: Path):
    """A later file overriding an earlier one is how a team layers them (D7)."""
    files = [
        _file(tmp_path, "shared.tfvars", 'size = "small"\n'),
        _file(tmp_path, "deployment.tfvars", 'size = "large"\n'),
    ]
    assert _codes(check_var_files("stack", files, declared_variables={"size"}, environment_keys={})) == {}


def test_contents_false_checks_only_that_files_are_there(tmp_path: Path):
    files = [_file(tmp_path, "bad.tfvars", "strata = {}\n"), _file(tmp_path, "missing.tfvars", None)]
    assert _codes(check_var_files("stack", files, contents=False)) == {"var_file_missing": "error"}


# ---------------------------------------------------------------------------
# build run
# ---------------------------------------------------------------------------


def _solution(tmp_path: Path, *, var_file: str, environment_variables: str = "") -> Path:
    root = tmp_path / "sln"
    _write(root / "strata.yaml", "apiVersion: strata.huybrechts.xyz/v2\nkind: solution\nmeta:\n  name: s\nspec: {}\n")
    _write(root / "infra" / "main.tf", 'variable "location" { type = string }\n')
    _write(root / "central" / "acme" / "001" / "deployment.tfvars", 'location = "westeurope"\n')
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
spec: {{{environment_variables}}}
---
apiVersion: strata.huybrechts.xyz/v2
kind: asset
meta: {{ name: central-files }}
spec:
  source_path: "central/{{customer}}/{{sequence}}"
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
    - {{ slot: deployment_files, asset: central-files }}
  execution:
    - name: apply_infra
      provisioner: tf_main
      resources: [r1]
      assets: [deployment_files]
      var_files: [{var_file}]
---
apiVersion: strata.huybrechts.xyz/v2
kind: deployment
meta: {{ name: app }}
spec:
  workspace: main
  environments: [prd]
  properties: {{ customer: acme, sequence: "001" }}
""",
    )
    return root


def _build(root: Path, build: Path):
    context = open_solution(root)
    assert context.ok, context.diagnostics.messages()
    return build_run(context, "app", build)


def test_build_run_accepts_present_var_files(tmp_path: Path):
    diagnostics = _build(_solution(tmp_path, var_file="deployment_files/deployment.tfvars"), tmp_path / "build")
    assert diagnostics.ok, diagnostics.messages()
    assert _codes(diagnostics) == {}


def test_build_run_fails_on_a_missing_var_file(tmp_path: Path):
    diagnostics = _build(_solution(tmp_path, var_file="deployment_files/other.tfvars"), tmp_path / "build")

    assert not diagnostics.ok
    assert _codes(diagnostics)["var_file_missing"] == "error"
    assert "copied from asset 'central-files'" in diagnostics.errors[0].message


def test_build_run_warns_when_a_var_file_overrides_an_environment_value(tmp_path: Path):
    root = _solution(
        tmp_path,
        var_file="deployment_files/deployment.tfvars",
        environment_variables=" variables: [{ key: location, store: constant, value: northeurope }] ",
    )

    diagnostics = _build(root, tmp_path / "build")

    assert diagnostics.ok, diagnostics.messages()
    assert _codes(diagnostics) == {"var_file_overrides_strata_value": "warning"}
