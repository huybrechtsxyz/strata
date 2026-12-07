#!/usr/bin/env python3
"""The references a document makes that no `References(kind)` annotation can carry (docs/design/graph-command.md).

A field is a document reference only when a sibling says so, or the name sits inside a string:

- `store`: a `store: artifact` variable's `value` names an artifact;
- `token`: an `${artifact:NAME.FIELD}` token names an artifact, a `${value:KIND.NAME.PATH}` token a document of
  any kind;
- `pin`: a version document's pin names a module (an `images` pin through the module that runs the service, a
  `charts` pin directly), an artifact or an asset. A `remotes` pin names a manifest entry, not a document, and is
  left out like every remote reference.

One walk per kind of reference, each yielding where it found the name: the graph draws edges from them
(`graph_controller.build_reference_graph()`), `artifact_usage.referenced_artifacts()` and the reachability walk
(`document_reachability`) read the same walks, so they cannot disagree about what a document names.
"""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any, Literal

from strata.models.common_models import PlatformKind
from strata.models.module_model import ModuleServiceModel
from strata.models.store_model import VariableStoreType
from strata.models.version_model import VersionModel
from strata.utils.value_tokens import extract_value_tokens, split_artifact_token_key

#: How a graph edge was found: `reference`, a field annotated `References(kind)`; `store`, a `store: artifact`
#: variable; `pin`, a version document's pin; `token`, a `${value:}` or `${artifact:}` token in a string.
EdgeVia = Literal["reference", "store", "pin", "token"]

#: The pin categories that name a document, and the kind they name. `images` is mapped through the module that runs
#: the service; `remotes` names a manifest entry and is left out.
_PIN_KINDS = {"charts": PlatformKind.MODULE, "artifacts": PlatformKind.ARTIFACT, "assets": PlatformKind.ASSET}


@dataclass(frozen=True)
class ConditionalReference:
    """One name a document gives to another document outside an annotated field."""

    location: str
    """Where, as a dotted path like `references_in()` gives (`spec.variables.2.value`)."""
    kind: str
    """The target's kind. A `${value:}` token may name a kind strata does not know; it is kept as written."""
    name: str
    via: EdgeVia
    detail: str | None = None
    """For a `store` reference, the variable's `key`."""


def _nodes(node: Any, path: str) -> Iterator[tuple[str, Any]]:
    """Every `(location, node)` under `node`, itself first, with dict keys and list positions joined by dots."""
    yield path, node
    if isinstance(node, dict):
        for key, child in node.items():
            yield from _nodes(child, f"{path}.{key}" if path else str(key))
    elif isinstance(node, list):
        for position, child in enumerate(node):
            yield from _nodes(child, f"{path}.{position}" if path else str(position))


def store_references(dumped: Any) -> list[ConditionalReference]:
    """Every `store: artifact` variable in a dumped document, as a reference from its `value` to the artifact."""
    return [
        ConditionalReference(
            location=f"{path}.value" if path else "value",
            kind=PlatformKind.ARTIFACT.value,
            name=node["value"],
            via="store",
            detail=str(node.get("key")),
        )
        for path, node in _nodes(dumped, "")
        if isinstance(node, dict)
        and node.get("store") == VariableStoreType.ARTIFACT.value
        and isinstance(node.get("value"), str)
    ]


def token_references(dumped: Any, token_kind: Literal["artifact", "value"]) -> list[ConditionalReference]:
    """Every `${artifact:NAME.FIELD}` (to the artifact) or `${value:KIND.NAME.PATH}` (to the document) token in the
    strings of a dumped document. A `${value:}` key with fewer than two parts names no document and is skipped."""
    found: list[ConditionalReference] = []
    for path, node in _nodes(dumped, ""):
        if not isinstance(node, str):
            continue
        for kind, key in extract_value_tokens(node):
            if kind != token_kind:
                continue
            if token_kind == "artifact":
                target = (PlatformKind.ARTIFACT.value, split_artifact_token_key(key)[0])
            else:
                parts = key.split(".")
                if len(parts) < 2:
                    continue
                target = (parts[0], parts[1])
            found.append(ConditionalReference(location=path, kind=target[0], name=target[1], via="token"))
    return found


def pin_references(
    version: VersionModel, services: dict[str, list[tuple[str, ModuleServiceModel]]]
) -> list[ConditionalReference]:
    """Every pin of a version document that names a document. An `images` pin names the module of every service by
    that name (`version_pins.services_by_name()`), and nothing when no module runs it (`stale_pin` reports that)."""
    found: list[ConditionalReference] = []
    for category, name, _pin in version.spec.pins.iter_pins():
        location = f"spec.pins.{category}.{name}"
        if category == "images":
            for module, _service in services.get(name, []):
                found.append(
                    ConditionalReference(location=location, kind=PlatformKind.MODULE.value, name=module, via="pin")
                )
        elif category in _PIN_KINDS:
            found.append(ConditionalReference(location=location, kind=_PIN_KINDS[category].value, name=name, via="pin"))
    return found


def _raw_references(
    model: Any, services: dict[str, list[tuple[str, ModuleServiceModel]]]
) -> list[ConditionalReference]:
    """`conditional_references()` before a name still holding `${...}` is dropped or filled in."""
    dumped = model.model_dump(by_alias=True, mode="json")
    without_meta = {key: value for key, value in dumped.items() if key != "meta"}
    found = (
        store_references(without_meta) + token_references(without_meta, "artifact") + token_references(dumped, "value")
    )
    if isinstance(model, VersionModel):
        found += pin_references(model, services)
    return found


def conditional_references(
    model: Any,
    services: dict[str, list[tuple[str, ModuleServiceModel]]],
    *,
    resolved: Any | None = None,
) -> list[ConditionalReference]:
    """Every conditional reference of one document: `store` and artifact `token` references outside `meta` (as
    `artifact_usage.referenced_artifacts()` reads them), `${value:}` tokens anywhere (as reachability reads them),
    then the pins of a version document.

    A name that still holds a `${...}` token is a template's value before its parameter sets fill it in: a
    `store: artifact` variable's `value: ${param:...}` (a token cannot nest one, so only a `store` name can be
    templated). With `resolved` (the document resolution made of `model`), the name is read from there, at the same
    place (a list item matched by its `key`, since an `extends` merge can reorder a list), and the reference keeps
    the location as written. Without it, or when the place is not found, the name is left out: it names no document
    yet."""
    found = _raw_references(model, services)
    kept = [reference for reference in found if "${" not in reference.name]
    templated = [reference for reference in found if "${" in reference.name and reference.via == "store"]
    if resolved is None or not templated:
        return kept
    written_dump = model.model_dump(by_alias=True, mode="json")
    resolved_dump = resolved.model_dump(by_alias=True, mode="json")
    for reference in templated:
        name = _same_place(reference.location, written_dump, resolved_dump)
        if isinstance(name, str) and name and "${" not in name:
            kept.append(replace(reference, name=name))
    return kept


def _same_place(location: str, written: Any, resolved: Any) -> Any:
    """The node of `resolved` at the place `location` names in `written`, or `None`. A list position is matched by
    the item's `key` when the written item has one (an environment's `variables`, say), else taken as is."""
    written_node, resolved_node = written, resolved
    for part in location.split(".") if location else []:
        if isinstance(written_node, dict) and isinstance(resolved_node, dict):
            written_node, resolved_node = written_node.get(part), resolved_node.get(part)
        elif isinstance(written_node, list) and isinstance(resolved_node, list) and part.isdigit():
            position = int(part)
            if position >= len(written_node):
                return None
            written_node = written_node[position]
            key = written_node.get("key") if isinstance(written_node, dict) else None
            if isinstance(key, str):
                matches = [item for item in resolved_node if isinstance(item, dict) and item.get("key") == key]
                resolved_node = matches[0] if matches else None
            else:
                resolved_node = resolved_node[position] if position < len(resolved_node) else None
        else:
            return None
    return resolved_node
