#!/usr/bin/env python3
"""Audit trail configuration models — `spec.audit` (docs/design/audit-trail.md).

The config surface only —
`AuditConfigModel`/`AuditSinkModel`/`AuditGitSinkTargetModel`. The written
artifacts themselves (the deployment manifest, metrics record) are separate
models (Phase 2), not config.

Deliberately not ported from v1's real `models/audit_config_model.py`:

- No `path`/`structure`/`journal` fields at all — `.strata/audit` is a fixed
  `layout.audit_dir()` location (not configurable, same tier as
  `REMOTES_DIRNAME`), and the per-execution directory shape is derived from
  a deployment's own `layers.segments` when declared, never a Jinja2
  template field. `journal` has no evidenced v2 consumer and is deferred
  entirely. See the design doc's "Configuration".
- No `deployments.ndjson` durable append series — real usage shows ~90% of
  deploys run in ephemeral CI, so a local-only append series never
  accumulates where it would matter; dropped rather than built and unused.
  See "Not covered".
- `AuditPolicyModel`'s `Union[bool, AuditEventPolicyModel]` object wrapper is
  not ported — its extra fields were v1's own "reserved, not read by any
  producer yet". Flattened to `event_overrides: dict[str, bool] | None`
  directly on `AuditConfigModel`. See "Events".
- The closed event-type set is scoped to what v2 actually produces
  (`deployment.completed`/`destroyed`/`measured`), not v1's full 20-type
  list spanning workitem/lock/drift/cost/secret producers v2 doesn't have.
  Grows only when a new producer is built, same discipline as `Capability`.
- No `Capability.AUDIT` yet — `AuditSinkModel.integration` is annotated
  with `References(PlatformKind.INTEGRATION)` (so the reference walker
  checks it resolves), but the capability-gated dispatch through it is
  deferred alongside the `integration` arm's dispatch itself.
"""

from typing import Annotated, ClassVar, Literal

from pydantic import Field, field_validator, model_validator

from strata.models.common_models import PlatformBaseModel, PlatformKind, PlatformName
from strata.models.reference_fields import References, RemoteReference
from strata.utils.names import check_unique_names
from strata.utils.path_safety import validate_not_option_like

#: The closed set of event types v2 actually produces, each with its
#: default enabled state. Not configurable — `event_overrides` may only
#: override keys already in this table (see `validate_known_event_types`).
#: Grows only when a new producer is built (e.g. a future policy/workitem
#: controller), same discipline as `models.integration_model.Capability`.
EVENT_DEFAULTS: dict[str, bool] = {
    "deployment.completed": True,
    "deployment.destroyed": True,
    "deployment.measured": True,
}


class AuditGitSinkTargetModel(PlatformBaseModel):
    """Where a git sink pushes: a `remote` declared in the solution manifest (which owns the URL and
    credentials), the `branch` to push to and a `path` prefix inside the repository.

    Design notes:
    Git push destination — routing only. Transport (url, auth) lives on `remote`.

    Distinct from `SourceModel.remote`'s read-oriented usage: `branch` is a
    mutable tip refreshed before every write, not a pinned `reference`. See
    the design doc's "The git sink".
    """

    remote: Annotated[PlatformName, RemoteReference()] = Field(
        description="Name of a remote declared in the solution manifest's spec.remotes (strata.yaml). "
        "Owns the URL and credentials (via its own `integration`); this sink never declares transport "
        "directly."
    )
    branch: str = Field(
        min_length=1,
        description="Mutable branch this sink pushes to — distinct from the remote's own (read-pinned) "
        "`reference`. With a `reference` remote, strata's own clone is refreshed (fetch + reset) immediately "
        "before every push; with a `path` remote, the pipeline's checkout is never reset, and the push names "
        "this branch (`HEAD:<branch>`), so a detached checkout works.",
    )
    path: str = Field(
        min_length=1,
        description="Folder inside the repository under which each run's audit files are written.\n\n"
        "Design notes: Root prefix under the repository. The shared per-execution "
        "relative path (see docs/design/audit-trail.md's 'Path resolution') is "
        "appended under this.",
    )
    action: Literal["none", "commit", "push"] = Field(
        default="push",
        description="How far strata goes with the audit files: `push` (default) writes, commits and pushes; "
        "`commit` writes and commits, and a later pipeline step pushes; `none` only writes the files, and a later "
        "step commits and pushes. `commit` and `none` need a remote with a `path` (a checkout the pipeline made "
        "and reads afterwards); with a `reference`, strata writes into its own clone, which nothing else reads.\n\n"
        "Design notes: docs/design/remote-commit-provenance.md, 'Writing to a path remote'. With a path remote strata "
        "writes in that "
        "checkout, commits only the files it wrote, never resets, and pushes with the checkout's own credentials, "
        "rebasing and retrying when the branch moved.",
    )
    readme: bool = Field(
        default=False,
        description="Keep a `README.md` in each deployment's folder, rewritten with every record pushed: what runs, "
        "the last deploy and its plan review, the pin changes since the deploy before it, the last attempt and the "
        "last 10 runs. Facts from the records only. A README that cannot be written is a warning "
        "(`audit_readme_failed`).\n\n"
        "Design notes: docs/design/audit-trail.md, 'The deployment README'. Rendered from the deployment's records "
        "in the synced checkout and committed with the record; the same rule as `deploy status` decides what runs.",
    )

    @field_validator("branch")
    @classmethod
    def validate_branch(cls, v: str) -> str:
        """A branch name is an argument to `git fetch`, `git clone` and `git push`, so it must not read as an option
        (`--upload-pack=...` would run a command)."""
        validate_not_option_like(v, "branch")
        return v


class AuditSinkModel(PlatformBaseModel):
    """One destination for audit events. Set exactly one target: `integration` (an Integration document) or
    `git` (a push to a git remote). `events` limits which event types the sink receives.

    Design notes:
    A configured audit event destination — exactly one of two structurally
    different arms (docs/design/audit-trail.md's "Sinks").
    """

    schema_rules: ClassVar[tuple[str, ...]] = (
        "Exactly one of `integration` or `git` must be set, never both and never neither.",
        "`events` may only list known event types (`deployment.completed`, `deployment.destroyed`, "
        "`deployment.measured`).",
    )

    name: PlatformName = Field(description="Unique sink name")
    enabled: bool = Field(default=True, description="Whether this sink is active")
    required: bool = Field(
        default=False,
        description="False (default): a delivery failure only warns. True: a delivery failure "
        "fails the run (exit code 3).\n\n"
        "Design notes: Same name/default as Integration.required. False (default): a "
        "dispatch failure warns but never fails the run. True: a dispatch failure "
        "escalates to a hard failure (deploy run exit code 3). See docs/design/audit-trail.md, "
        "'When delivery fails'.",
    )
    events: list[str] | None = Field(
        default=None, description="Event filter — None means every gate-admitted event type"
    )

    integration: Annotated[PlatformName, References(PlatformKind.INTEGRATION)] | None = Field(
        default=None,
        description="Name of an Integration document that provides the `audit` capability, such as a "
        "`webhook`, `otel` or `sentinel` integration. Each admitted event is sent through it. A delivery "
        "failure only warns unless `required` is set.\n\n"
        "Design notes: Arm 1 - references an Integration document that provides the audit "
        "capability (docs/design/audit-sink-dispatch.md). A missing, unavailable or non-audit "
        "integration is reported through the sink's own `required` flag; a disabled one is skipped.",
    )
    git: AuditGitSinkTargetModel | None = Field(
        default=None, description="Push events to a git repository instead; see `remote`, `branch` and `path`."
    )

    @model_validator(mode="after")
    def validate_exactly_one_target(self) -> "AuditSinkModel":
        """A sink is a routing reference to exactly one destination shape, never both, never neither."""
        if (self.integration is None) == (self.git is None):
            raise ValueError(f"sink '{self.name}': exactly one of 'integration' or 'git' must be set.")
        return self

    @model_validator(mode="after")
    def validate_events_known(self) -> "AuditSinkModel":
        """A sink filtering on an event type outside the closed set is a typo, not a future-proof filter."""
        if self.events:
            unknown = sorted(set(self.events) - set(EVENT_DEFAULTS))
            if unknown:
                valid = ", ".join(sorted(EVENT_DEFAULTS))
                raise ValueError(
                    f"sink '{self.name}' filters on unknown event type(s) {unknown}. Valid event types are: {valid}."
                )
        return self


class AuditConfigModel(PlatformBaseModel):
    """Deployment audit trail settings. Everything is optional: `event_overrides` switches event types on
    or off and `sinks` sends events to a git repository or an Integration.

    Design notes:
    `spec.audit` — fully optional; every field either derives a default or is dropped
    (docs/design/audit-trail.md's "Configuration").
    """

    schema_rules: ClassVar[tuple[str, ...]] = (
        "`event_overrides` keys must be known event types.",
        "Sink names must be unique.",
        "A sink may not filter on an event type that `event_overrides` has switched off.",
    )

    event_overrides: dict[str, bool] | None = Field(
        default=None,
        description="Switch event types on or off. Keys must be known event types: "
        "`deployment.completed`, `deployment.destroyed` and `deployment.measured`, all "
        "on by default. Example: `{deployment.measured: false}`.\n\n"
        "Design notes: Overrides over EVENT_DEFAULTS, e.g. {'deployment.measured': "
        "false}. Keys must already be in the closed event-type set.",
    )
    sinks: list[AuditSinkModel] | None = Field(default=None, description="Configured audit event destinations")
    require_remote_commits: bool = Field(
        default=False,
        description="Fail `deploy run` when the build does not record a clean commit for the solution and for every "
        "git remote it took files from. The build records each commit in `resolved.yaml`, and warns, whatever "
        "this says; only the deploy fails, so building an uncommitted edit still works. A build made by a strata "
        "without the record fails too.\n\n"
        "Design notes: docs/design/remote-commit-provenance.md, '`spec.audit.require_remote_commits`'.",
    )

    @model_validator(mode="after")
    def validate_known_event_types(self) -> "AuditConfigModel":
        """A typo'd override key (e.g. `deployment.completd`) is a validation error, not a silent no-op."""
        if self.event_overrides:
            unknown = sorted(set(self.event_overrides) - set(EVENT_DEFAULTS))
            if unknown:
                valid = ", ".join(sorted(EVENT_DEFAULTS))
                raise ValueError(
                    f"spec.audit.event_overrides: unknown event type(s) {unknown}. Valid event types are: {valid}."
                )
        return self

    @model_validator(mode="after")
    def validate_unique_sink_names(self) -> "AuditConfigModel":
        """Same discipline as ConfigurationSpecModel's providers/topologies/paths."""
        if self.sinks:
            check_unique_names([s.name for s in self.sinks], "sink names in audit configuration")
        return self

    @model_validator(mode="after")
    def validate_sink_filters_against_gate(self) -> "AuditConfigModel":
        """A sink naming an event the gate has disabled is unrepresentable, not just diagnosable.

        Rejected outright rather than admitted silently — the alternative (a sink filter implicitly
        re-enabling an event type the gate disabled) reopens the gate/filter drift v1's own ADR-0066
        catalogued as problem 8. Ported from v1's real
        `AuditConfigModel.validate_sink_filters_against_gate`, scoped to this smaller event-type set.
        """
        if not self.sinks:
            return self
        merged = {**EVENT_DEFAULTS, **(self.event_overrides or {})}
        for sink in self.sinks:
            if not sink.events:
                continue
            for event_type in sink.events:
                if event_type in merged and not merged[event_type]:
                    raise ValueError(
                        f"sink '{sink.name}' filters on '{event_type}', but "
                        f"spec.audit.event_overrides.{event_type} is false. Either enable the event type "
                        "or remove it from the sink filter."
                    )
        return self
