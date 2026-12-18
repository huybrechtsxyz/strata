#!/usr/bin/env python3
"""`strata values tokens` - what each value token can name, per deployment (docs/work/editor-language-features.md,
"Design: token hover and completion").

An editor shows it on a `${var:REGION}` (hover) and offers it after `${var:` (completion). Everything here is read
from the documents: no store is contacted, so a value a store holds is given as the reference the store is asked
for, never resolved. A `constant` secret's reference is the secret itself, so it is masked.

Kinds, one row per token and deployment:

- `var`, `secret`, `feature`: the declarations of the deployment's environments, merged as `values list` merges
  them; `source` is the environment whose declaration won (`value_sources()`).
- `deployment`: the `${deployment:KEY}` built-ins (`semantic_checks.deployment_tokens()`); `source` the deployment.
- `artifact`: the `${artifact:NAME.FIELD}` entries (`artifact_tokens.artifact_token_values()`); `source` the version
  document whose pin won for a tag, else the artifact.
- `output`: one row per step of the deployment's workspace, `key` the step name. Output keys exist only after a step
  ran, so none is listed.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from strata.controllers.artifact_tokens import artifact_token_values, effective_artifact_tag
from strata.controllers.deployment_resolution import deployment_workspace
from strata.controllers.semantic_checks import deployment_tokens
from strata.controllers.solution_context import SolutionContext
from strata.controllers.value_controller import (
    ValueSource,
    reachable_environments,
    resolve_deployment,
    value_sources,
)
from strata.models.common_models import PlatformKind
from strata.models.deployment_model import AnyDeploymentModel, DeploymentModel
from strata.services.environment_service import merge_environment_models
from strata.utils.value_tokens import artifact_key, split_artifact_token_key
from strata.utils.yaml_spans import Span, YamlSpans

#: What a masked `constant` secret shows: a fixed width, so the length of the secret is not told either.
MASKED = "********"

#: `${deployment:KEY}` keys that are a field of the deployment document, and where.
_DEPLOYMENT_FIELDS = {
    "name": "meta.name",
    "tenant": "spec.tenant",
    "kube_context": "spec.kube_context",
    "docker_context": "spec.docker_context",
}

#: Token kind per environment section.
_SECTIONS = (("var", "variable", "variables"), ("secret", "secret", "secrets"), ("feature", "feature", "features"))


@dataclass(frozen=True)
class TokenRow:
    """One token as one deployment resolves it."""

    token: str
    """`kind:key`, as written between `${` and `}`."""
    kind: str
    """`var`, `secret`, `feature`, `deployment`, `artifact` or `output`."""
    key: str
    deployment: str
    store: str | None = None
    """Where a `var`/`secret`/`feature` comes from: `constant`, `environment`, `artifact`, an integration..."""
    value: str | None = None
    """The value, when the documents hold it; never a secret's."""
    ref: str | None = None
    """What the store is asked for; masked for a `constant` secret."""
    description: str | None = None
    source: ValueSource | None = None
    """The document to edit."""
    span: Span | None = None
    """Where `source` declares it (`--spans`), or `None` when that file does not write it."""

    def as_dict(self) -> dict[str, Any]:
        """The JSON form: `source` as a mapping and `span` as `Span.as_dict()`."""
        return {
            "token": self.token,
            "kind": self.kind,
            "key": self.key,
            "deployment": self.deployment,
            "store": self.store,
            "value": self.value,
            "ref": self.ref,
            "description": self.description,
            "source": None
            if self.source is None
            else {"kind": self.source.kind, "name": self.source.name, "path": self.source.path},
            "span": None if self.span is None else self.span.as_dict(),
        }


@dataclass(frozen=True)
class _Declared:
    """Where a row is declared: the document, and the field or list item that declares it."""

    source: ValueSource
    location: str
    """Dotted path of the field, or of the list whose item declares it."""
    item_field: str | None = None
    """For a list: the field of the item whose value is the row's key (`key`, `name`)."""
    item_value: str | None = None


def token_deployments(context: SolutionContext, names: Iterable[str] = ()) -> list[str]:
    """`names` as given, or every deployment that is not partial, sorted."""
    given = list(names)
    if given:
        return given
    index = context.controller.index
    return sorted(
        entry.ref.name
        for entry in index.all_of(PlatformKind.DEPLOYMENT)
        if not cast(AnyDeploymentModel, entry.model).spec.partial
    )


def token_rows(context: SolutionContext, deployments: Iterable[str], *, spans: bool = False) -> list[TokenRow]:
    """Every token each of `deployments` can resolve, sorted by token then deployment.

    Raises:
        UsageError: A name is not a deployment, as `resolve_deployment()`.
    """
    files: dict[Path, YamlSpans] = {}
    rows: list[TokenRow] = []
    for name in deployments:
        deployment = resolve_deployment(context, name)
        for row, declared in _rows(context, name, deployment):
            if spans and declared is not None:
                row = _with_span(context, row, declared, files)
            rows.append(row)
    rows.sort(key=lambda row: (row.kind, row.key, row.deployment))
    return rows


def _rows(
    context: SolutionContext, name: str, deployment: DeploymentModel
) -> Iterable[tuple[TokenRow, _Declared | None]]:
    yield from _value_rows(context, name, deployment)
    yield from _deployment_rows(context, name, deployment)
    yield from _artifact_rows(context, name, deployment)
    yield from _step_rows(context, name, deployment)


def _value_rows(
    context: SolutionContext, name: str, deployment: DeploymentModel
) -> Iterable[tuple[TokenRow, _Declared | None]]:
    environments = reachable_environments(context, deployment)
    variables, secrets, features = merge_environment_models(environments)
    merged: dict[str, Mapping[str, Any]] = {"variable": variables, "secret": secrets, "feature": features}
    sources = value_sources(context, environments)
    artifacts: dict[str, str] | None = None
    for kind, noun, section in _SECTIONS:
        for key, item in merged[noun].items():
            store = item.store.value
            declared_value = None if item.value is None else str(item.value)
            value: str | None = None
            ref: str | None = declared_value
            if kind == "secret":
                if store == "constant" and ref is not None:
                    ref = MASKED
            elif store == "constant":
                value, ref = declared_value, None
            elif store == "artifact" and declared_value is not None:
                field = getattr(item, "field", None) or "image_ref"
                if artifacts is None:
                    artifacts = artifact_token_values(context.controller.index, deployment)
                value = artifacts.get(artifact_key(declared_value, field))
                ref = f"{declared_value}.{field}"
            source = sources.get((noun, key))
            row = TokenRow(
                token=f"{kind}:{key}",
                kind=kind,
                key=key,
                deployment=name,
                store=store,
                value=value,
                ref=ref,
                description=item.description,
                source=source,
            )
            declared = None if source is None else _Declared(source, f"spec.{section}", "key", key)
            yield row, declared


def _deployment_rows(
    context: SolutionContext, name: str, deployment: DeploymentModel
) -> Iterable[tuple[TokenRow, _Declared | None]]:
    index = context.controller.index
    values = deployment_tokens(index, deployment, context.root, context.controller.solution)
    source = _source(context, PlatformKind.DEPLOYMENT, name)
    for entry_key, value in values.items():
        key = entry_key.split(":", 1)[1]
        row = TokenRow(token=entry_key, kind="deployment", key=key, deployment=name, value=value, source=source)
        location = _DEPLOYMENT_FIELDS.get(key)
        yield row, None if source is None or location is None else _Declared(source, location)


def _artifact_rows(
    context: SolutionContext, name: str, deployment: DeploymentModel
) -> Iterable[tuple[TokenRow, _Declared | None]]:
    index = context.controller.index
    tags: dict[str, tuple[ValueSource | None, str | None]] = {}
    for entry_key, value in artifact_token_values(index, deployment).items():
        artifact, field = split_artifact_token_key(entry_key.split(":", 1)[1])
        if field is None:
            continue
        if artifact not in tags:
            tags[artifact] = _tag_source(context, deployment, artifact)
        source, location = _artifact_declaration(context, artifact, field, tags[artifact])
        row = TokenRow(
            token=entry_key,
            kind="artifact",
            key=f"{artifact}.{field}",
            deployment=name,
            value=value,
            source=source,
        )
        yield row, None if source is None or location is None else _Declared(source, location)


def _tag_source(
    context: SolutionContext, deployment: DeploymentModel, artifact: str
) -> tuple[ValueSource | None, str | None]:
    """The document that gives `artifact` its tag for `deployment`, and the field: a version's pin, else the
    artifact's own `image_tag`."""
    tag = effective_artifact_tag(context.controller.index, deployment, artifact, log=False)
    if tag is not None and tag.source == "pin" and tag.version is not None:
        return _source(context, PlatformKind.VERSION, tag.version), f"spec.pins.artifacts.{artifact}"
    return _source(context, PlatformKind.ARTIFACT, artifact), "spec.image_tag"


def _artifact_declaration(
    context: SolutionContext, artifact: str, field: str, tag: tuple[ValueSource | None, str | None]
) -> tuple[ValueSource | None, str | None]:
    if field == "image_name":
        return _source(context, PlatformKind.ARTIFACT, artifact), "spec.image_name"
    if field == "image_ref":
        return _source(context, PlatformKind.ARTIFACT, artifact), "meta.name"
    return tag


def _step_rows(
    context: SolutionContext, name: str, deployment: DeploymentModel
) -> Iterable[tuple[TokenRow, _Declared | None]]:
    workspace = deployment_workspace(context.controller.index, deployment)
    if workspace is None:
        return
    source = _source(context, PlatformKind.WORKSPACE, str(workspace.meta.name))
    for step in workspace.spec.execution or []:
        row = TokenRow(
            token=f"output:{step.name}",
            kind="output",
            key=step.name,
            deployment=name,
            ref=step.provisioner,
            description=getattr(step, "description", None),
            source=source,
        )
        yield row, None if source is None else _Declared(source, "spec.execution", "name", step.name)


def _source(context: SolutionContext, kind: PlatformKind, name: str) -> ValueSource | None:
    entry = context.controller.index.get(kind, name)
    if entry is None:
        return None
    try:
        path = entry.source.relative_to(context.root).as_posix()
    except ValueError:
        path = entry.source.as_posix()
    return ValueSource(kind=kind.value, name=name, path=path)


def _with_span(context: SolutionContext, row: TokenRow, declared: _Declared, files: dict[Path, YamlSpans]) -> TokenRow:
    path = Path(declared.source.path)
    if not path.is_absolute():
        path = context.root / path
    spans = files.get(path)
    if spans is None:
        try:
            spans = YamlSpans(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            spans = YamlSpans("")
        files[path] = spans
    span = spans.declaration_span(
        declared.source.kind, declared.source.name, declared.location, declared.item_field, declared.item_value
    )
    return TokenRow(**{**row.__dict__, "span": span})
