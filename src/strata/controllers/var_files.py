#!/usr/bin/env python3
"""A step's `var_files`: where each file is, and what is wrong with one
(docs/work/central-config-repositories.md, "Design: `var_files`").

A Terraform or OpenTofu step lists variables files as `<slot>/<path inside the asset>`. The build copies each
selected slot to `build/<deployment>/assets/<slot>/`; `deploy` passes the files to Terraform as `-var-file`, in order,
written relative to the step's root (D5). `build run` checks them all here, and `deploy` checks again that they are
there, since a build folder can be old or copied.

Terraform gives a `-var-file` the highest priority (D6), above `strata.auto.tfvars.json` and every `TF_VAR_<key>`
strata sets, so a file that sets `strata` or `strata_secrets` would replace strata's own values (an error), and a
file that sets a variable the deployment's environments also give silently wins (a warning).
"""

import json
import os
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from strata.models.environment_model import EnvironmentModel
from strata.models.provisioning_model import ProvisioningStepModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.hcl import load_hcl_file

#: The variables strata itself delivers to every Terraform-family root module.
STRATA_VARIABLES = ("strata", "strata_secrets")


@dataclass(frozen=True)
class VarFile:
    """One `var_files` entry, resolved for one build."""

    entry: str
    """The entry as the workspace writes it: `<slot>/<path inside the asset>`."""
    slot: str
    path: Path
    """The file in the build folder."""
    from_root: str
    """The file relative to the step's root, with `/`: what `-var-file` gets."""


def var_file_paths(step: ProvisioningStepModel, build_path: Path, step_root: Path) -> list[VarFile]:
    """The step's `var_files`, in order, each placed in `build_path` and written relative to `step_root`."""
    files: list[VarFile] = []
    for entry in step.var_files or []:
        slot, inside = entry.split("/", 1)
        path = build_path / "assets" / slot / inside
        from_root = Path(os.path.relpath(path, step_root)).as_posix()
        files.append(VarFile(entry=entry, slot=slot, path=path, from_root=from_root))
    return files


def environment_key_origins(environments: Iterable[EnvironmentModel]) -> dict[str, str]:
    """Each variable, secret and feature key, and the environment that gives it: the last one, as
    `merge_environment_models()` merges them. Every one of these keys reaches Terraform as `TF_VAR_<key>`."""
    origins: dict[str, str] = {}
    for environment in environments:
        spec = environment.spec
        keys = [
            *(v.key for v in spec.variables or []),
            *(s.key for s in spec.secrets or []),
            *(f.key for f in spec.features or []),
        ]
        origins.update(dict.fromkeys(keys, environment.meta.name))
    return origins


class VarFileUnreadableError(ValueError):
    """A variables file that is not valid HCL or JSON, or is not a map of variables."""


def var_file_keys(path: Path) -> set[str]:
    """The variables a file sets: its top-level keys.

    A name ending in `.json` is JSON, any other HCL, as Terraform reads them (D11). The HCL parser's own keys
    (`__comments__`, `__start_line__`, ...) are not variables.

    Raises:
        VarFileUnreadableError: The file is not valid, or its top level is not a map.
        OSError: The file cannot be read.
    """
    try:
        if path.name.endswith(".json"):
            content: Any = json.loads(path.read_text(encoding="utf-8"))
        else:
            content = load_hcl_file(path)
    except OSError:
        raise
    except Exception as exc:  # whatever json or python-hcl2 raises for a bad text
        first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        raise VarFileUnreadableError(first_line) from exc
    if not isinstance(content, dict):
        raise VarFileUnreadableError("its top level is not a map of variables")
    return {key for key in content if not key.startswith("__")}


def check_var_files(
    step_name: str,
    files: list[VarFile],
    *,
    assets: Mapping[str, str] | None = None,
    declared_variables: Collection[str] | None = None,
    environment_keys: Mapping[str, str] | None = None,
    contents: bool = True,
) -> Diagnostics:
    """Report what is wrong with a step's variables files (D7).

    Args:
        step_name: The step, for the messages.
        files: From `var_file_paths()`.
        assets: Slot to the asset document that filled it, to name it when a file is missing.
        declared_variables: The variables the step's root module declares. With `environment_keys`, turns on the
            overlap warning.
        environment_keys: From `environment_key_origins()`.
        contents: False checks only that each file is there (what `deploy` re-checks).
    """
    diagnostics = Diagnostics()
    for file in files:
        if not file.path.is_file():
            asset = (assets or {}).get(file.slot)
            copied_from = f", copied from asset '{asset}'" if asset else ""
            diagnostics.error(
                f"Step '{step_name}': var_files entry '{file.entry}' is not in asset slot '{file.slot}' (looked in "
                f"{file.path.parent}{copied_from}). Check the file name, and that the asset's folder holds it.",
                location=step_name,
                code="var_file_missing",
            )
            continue
        if not contents:
            continue
        try:
            keys = var_file_keys(file.path)
        except (VarFileUnreadableError, OSError) as exc:
            diagnostics.error(
                f"Step '{step_name}': var_files entry '{file.entry}' cannot be read as a variables file: {exc}",
                location=step_name,
                code="var_file_unreadable",
            )
            continue
        for name in STRATA_VARIABLES:
            if name in keys:
                diagnostics.error(
                    f"Step '{step_name}': {file.entry} sets '{name}', which strata gives every step. A variables "
                    f"file wins over strata's own value, so remove '{name}' from the file.",
                    location=step_name,
                    code="var_file_sets_strata",
                )
        if declared_variables is None or environment_keys is None:
            continue
        overlap = (keys & set(declared_variables) & set(environment_keys)) - set(STRATA_VARIABLES)
        for key in sorted(overlap):
            diagnostics.warning(
                f"Step '{step_name}': {file.entry} sets '{key}', which environment '{environment_keys[key]}' also "
                f"gives. Terraform uses the file's value; remove '{key}' from the file to use strata's.",
                location=step_name,
                code="var_file_overrides_strata_value",
            )
    return diagnostics
