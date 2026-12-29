#!/usr/bin/env python3
"""The deployment manifest — `_manifest.json` (docs/design/audit-trail.md's "The audit files").

This is a **written
artifact**, not a discoverable `(kind, meta.name)` document — `.strata/`
(where it lives, via `layout.audit_dir()`) is permanently excluded from
solution discovery (`layout.DEFAULT_IGNORED_DIRS`), so this model carries
no `apiVersion`/`kind`/`meta` envelope, just the record itself.

Merges v1's real deploy-log and deployment-manifest models into one record,
keeping the richer side wherever the two disagreed on granularity — see the
design doc's "The audit files" table for the full field-by-field rationale.
Two structural decisions worth restating here because they change the
shape, not just the docs:

- `artifacts.platform` is a **reference** (`hash` + `path`), never an embed —
  v1's `ManifestPlatformModel.content: dict | None` (the full embedded
  `platform.json`) is dropped. Keeps every satellite artifact
  (platform, sbom) the same shape: a hash the manifest vouches for,
  a path a reader follows.
- No persisted `_event.json` — `render_manifest_event()`/
  `render_metrics_event()` (`controllers/audit_event_rendering.py`) compute
  the CloudEvents+ECS envelope fresh at dispatch time instead.
"""

from typing import Any, Literal

from pydantic import Field, model_validator

from strata.models.common_models import PlatformBaseModel, PlatformName


class ChangeReferenceModel(PlatformBaseModel):
    """Reference to an external change/ticket record justifying a deployment.

    The same instance is shared, unmodified, by the manifest and (once
    rendered) the audit event — ported directly from v1's real
    `models/change_reference_model.py`. `system` is an open string, not an
    enum: teams with internal/unsupported trackers must be able to use this
    without a strata release.

    **Three separate identities, not two.** `deployed_by`
    (`DeploymentManifestModel`, who *ran* the deploy) and `supplied_by`
    (who *typed* this reference — usually the same actor, auto-derived
    from `resolve_actor()`) both already existed; `approved_by`/
    `approved_at` close the real gap docs/design/audit-trail.md's
    compliance analysis flagged for Q3 ("who approved") — self-attestation
    by the executor is not independent authorization under ISO 27001
    A.12.1.2. **Honesty limit, stated directly rather than implied:**
    `approved_by`/`approved_at` are operator-supplied (`deploy run
    --change-approved-by`/`--change-approved-at`), the same as `reason` —
    not independently verified against the tracker, and `approved_at`
    deliberately does NOT auto-derive from the run's own clock the way
    `supplied_at` does, since the approval happened earlier, in the
    external system. A future tracker-integration lookup (fetching a real
    approval record by `system`+`id`) would be a strictly stronger
    replacement for operator-supplied values — not built here, since no
    real consumer's tracker integration exists yet to build it against.
    """

    system: str = Field(
        description="Tracker identifier, e.g. 'jira', 'azure_devops', 'servicenow', or an internal name"
    )
    id: str = Field(description="Change/ticket identifier in the tracker, e.g. 'OPS-1234'")
    reason: str = Field(description="Operator-supplied justification for this deployment")
    classification: str | None = Field(default=None, description="Change classification, e.g. 'emergency'/'normal'")
    title: str | None = Field(default=None, description="Snapshot of the record's title at invocation time")
    url: str | None = Field(default=None, description="Link to the change record")
    supplied_by: str = Field(description="Actor who supplied this reference")
    supplied_at: str = Field(description="ISO-8601 timestamp when this reference was supplied")
    approved_by: str | None = Field(
        default=None,
        description="Who approved this change in the tracker — distinct from supplied_by (who typed this "
        "reference) and deployed_by (who ran the deploy). Operator-supplied, not independently verified.",
    )
    approved_at: str | None = Field(
        default=None,
        description="ISO-8601 timestamp of the approval itself (in the tracker), not of this CLI invocation — "
        "operator-supplied, never auto-derived from the run's own clock.",
    )

    @model_validator(mode="after")
    def validate_approval_supplied_together(self) -> "ChangeReferenceModel":
        """`approved_by`/`approved_at` are a pair — one without the other is
        half an attestation, the same "supplied together or not at all"
        discipline `deploy_command.py` already enforces for `system`/`id`/
        `reason`."""
        if (self.approved_by is None) != (self.approved_at is None):
            raise ValueError("approved_by and approved_at must be supplied together, or not at all.")
        return self


class ManifestPipelineModel(PlatformBaseModel):
    """The CI run that did the deploy (`strata.utils.ci_run`). Its log holds the full output."""

    system: Literal["azure_devops", "github_actions"] = Field(description="Which CI system ran the deploy")
    run_id: str = Field(description="The run's id: Build.BuildId or GITHUB_RUN_ID")
    run_number: str | None = Field(default=None, description="The run's display number: Build.BuildNumber")
    pipeline: str | None = Field(default=None, description="Pipeline or workflow name")
    branch: str | None = Field(default=None, description="The branch or ref the run was queued for")
    url: str | None = Field(default=None, description="Link to the run")


class ManifestPlatformReferenceModel(PlatformBaseModel):
    """Hash + path reference to the build's platform.json — never embedded content."""

    hash: str = Field(description="SHA-256 hash of platform.json")
    path: str = Field(description="Relative path to platform.json in the build output")


class ManifestRepositoryModel(PlatformBaseModel):
    """Pinned version of a single source repository at deploy time."""

    url: str | None = Field(default=None, description="Git remote URL")
    ref: str | None = Field(default=None, description="Requested git ref (tag, branch, or commit)")
    commit: str | None = Field(default=None, description="Resolved full commit SHA")
    dirty: bool | None = Field(
        default=None,
        description="Whether the files the build took from this repository had uncommitted changes, as the build "
        "recorded it in resolved.yaml; left out when unknown",
    )


class ManifestImageModel(PlatformBaseModel):
    """A container image used during the deployment."""

    name: str = Field(description="Service or component name")
    image: str = Field(description="Full image reference including tag")
    digest: str | None = Field(default=None, description="Image content digest (sha256:...), when available")
    delivered: bool | None = Field(
        default=None,
        description="`false` when strata does not write this image into what runs (a Helm module's declared "
        "service image: the chart decides); left out when it does",
    )


class ManifestChartModel(PlatformBaseModel):
    """A Helm/ArgoCD chart used during the deployment — the effective,
    pin-resolved chart version, not the module's own bare declaration."""

    name: str = Field(description="Module document name")
    chart: str = Field(description="Chart name (SourceModel.chart_name)")
    version: str | None = Field(default=None, description="Effective chart version, when known")


class ManifestProviderModel(PlatformBaseModel):
    """Provisioner entry used in the deployment — tool, state backend, type-specific details."""

    name: str = Field(description="Provisioner name as defined in the workspace")
    type: str = Field(description="IaC tool: terraform | ansible | compose | helm | script")
    backend: dict[str, Any] | None = Field(default=None, description="State backend config, when stateful")
    details: dict[str, Any] | None = Field(default=None, description="Type-specific metadata")
    tool_version: str | None = Field(
        default=None, description="Installed version of the tool that ran, when the readiness check read it"
    )
    tool_path: str | None = Field(default=None, description="Where the tool resolved on PATH")


class ManifestArtifactsModel(PlatformBaseModel):
    """The artifact bill of materials for the deployment."""

    platform: ManifestPlatformReferenceModel = Field(description="Platform artifact hash + path reference")
    repositories: dict[str, ManifestRepositoryModel] | None = Field(
        default=None, description="Pinned source repository versions keyed by repository name"
    )
    images: list[ManifestImageModel] | None = Field(default=None, description="Container images used")
    charts: list[ManifestChartModel] | None = Field(default=None, description="Helm/ArgoCD charts used")
    providers: list[ManifestProviderModel] | None = Field(default=None, description="Provisioners invoked")


class ManifestPinModel(PlatformBaseModel):
    """One pin the deploy's build applied (docs/design/deployed-state.md, D2): its value and the version document it
    came from."""

    value: str = Field(description="The pinned value, as the build applied it")
    document: str | None = Field(
        default=None, description="The version document that owns the pin; left out for a build that did not record it"
    )


class ManifestRestrictedModel(PlatformBaseModel):
    """What narrowed a run to some of its steps (`--stage`, `--scope`). Such a run never counts as deploying the
    pins it records (docs/design/deployed-state.md, D1)."""

    stages: list[str] | None = Field(default=None, description="The `--stage` names given")
    scopes: list[str] | None = Field(default=None, description="The `--scope` labels given")


class ManifestStepModel(PlatformBaseModel):
    """One phase of a stage: `setup`, `check`, `plan`, `apply`, `destroy` or `verify`, the names a deployment
    stage's `timeouts` use."""

    step: str = Field(description="Phase name: 'setup', 'check', 'plan', 'apply', 'destroy' or 'verify'")
    success: bool = Field(description="Whether this phase succeeded")
    duration_seconds: float | None = Field(default=None, description="Wall-clock duration in seconds")


class ManifestCheckModel(PlatformBaseModel):
    """One verify check's final answer (docs/design/post-deploy-verification.md, D9). The message is the first line
    the check printed, secrets masked."""

    name: str = Field(description="The check's name")
    answer: Literal["pass", "warn", "fail", "unknown"] = Field(description="The final answer")
    attempts: int = Field(description="How many times the check ran")
    duration_seconds: float | None = Field(default=None, description="Wall-clock duration, waiting included")
    message: str | None = Field(default=None, description="The check's own message, secrets masked")


class ManifestStageModel(PlatformBaseModel):
    """One provisioning step of the run (docs/design/audit-trail.md, "Stages"). No output values: those stay in
    the workspace's `output_store`, out of a file sent to every sink."""

    name: PlatformName = Field(description="Provisioning step name")
    provisioner: str | None = Field(default=None, description="Provisioner used")
    status: Literal["success", "failed", "skipped"] = Field(description="Stage outcome")
    skip_reason: str | None = Field(
        default=None, description="Why the stage was skipped — set only when status is 'skipped'"
    )
    started_at: str | None = Field(default=None, description="ISO-8601 start timestamp")
    completed_at: str | None = Field(default=None, description="ISO-8601 completion timestamp")
    duration_seconds: float | None = Field(default=None, description="Wall-clock duration in seconds")
    steps: list[ManifestStepModel] | None = Field(default=None, description="Per-phase outcome and timing")
    checks: list[ManifestCheckModel] | None = Field(
        default=None, description="The answers of the stage's verify checks, when they ran"
    )
    var_files: list[str] | None = Field(
        default=None,
        description="The step's variables files as the workspace lists them, in the order Terraform read them",
    )
    errors: list[str] | None = Field(default=None, description="Error messages if the stage failed")
    warnings: list[str] | None = Field(default=None, description="Non-fatal warnings recorded for this stage")
    messages: list[str] | None = Field(default=None, description="Informational messages recorded for this stage")


class ManifestSbomReferenceModel(PlatformBaseModel):
    """Reference to the generated CycloneDX SBOM — path + hash, never embedded content."""

    path: str = Field(description="Relative path to the SBOM file")
    format: str = Field(description="SBOM format, e.g. 'cyclonedx-json'")
    sha256: str = Field(description="SHA-256 hash of the SBOM file")
    component_count: int | None = Field(default=None, description="Number of components in the SBOM")


class ManifestVersionFileModel(PlatformBaseModel):
    """Reference to the build's `version.yaml`, the pins it applied, kept beside the manifest: path + hash."""

    path: str = Field(description="Relative path to the kept copy, next to the manifest")
    sha256: str = Field(description="SHA-256 of the build's version.yaml, as kept")


class InstructionFileModel(PlatformBaseModel):
    """One of the team's `review.instructions` files, as the model read it."""

    path: str = Field(description="The file, relative to the solution root, as `review.instructions` names it")
    sha256: str = Field(description="SHA-256 of the file's bytes")


#: Where each record keeps the files: their order is the order they were joined in.
_INSTRUCTION_FILES = (
    "The team's `review.instructions` files, in the order they were joined, each with its SHA-256; when any was used"
)
_INSTRUCTIONS_SHA256 = (
    "SHA-256 of the team's `review.instructions` as the model read them (one file: that file's; several: their "
    "joined text), when any was used"
)


class ManifestReviewAiModel(PlatformBaseModel):
    """The AI section of the plan review: who wrote it and what risk it gave. Its text is in the review file."""

    integration: str = Field(description="The `review` integration document that wrote it")
    provider: str = Field(description="The integration's type, e.g. 'claude' or 'copilot'")
    model: str = Field(description="The model that answered, as the provider names it")
    risk: Literal["low", "medium", "high"] = Field(description="The AI's risk for the plan as a whole")
    prompt_version: str = Field(description="strata's prompt frame version, e.g. 'plan-review/1'")
    instructions_sha256: str | None = Field(default=None, description=_INSTRUCTIONS_SHA256)
    instructions: list[InstructionFileModel] | None = Field(default=None, description=_INSTRUCTION_FILES)


class ManifestReviewModel(PlatformBaseModel):
    """The plan review the applied plan was approved on (`deploy plan --summary`): its verdict, and a reference to
    the review files kept beside the manifest. Written only by `deploy apply`, which applies the reviewed plan."""

    path: str = Field(description="Relative path to the review's Markdown, `_review.md`; `_review.json` is beside it")
    sha256: str = Field(description="SHA-256 of `_review.md` as kept")
    required: bool = Field(description="Whether the review asked for a person's approval")
    reasons: list[str] | None = Field(default=None, description="Why it asked, one line per cause")
    withheld: bool = Field(
        default=False, description="The review held a secret value and was replaced by one that only asks for a person"
    )
    plan_matches: bool | None = Field(
        default=None,
        description="Whether every applied step's saved plan is the one the review read (by SHA-256); left out when "
        "no applied step has a saved plan to compare",
    )
    ai: ManifestReviewAiModel | None = Field(default=None, description="The AI section, when one was written")
    ai_skipped: str | None = Field(
        default=None, description="Why there is no AI section although the workspace names a `review` integration"
    )


class FailureEvidenceModel(PlatformBaseModel):
    """One recorded error line that shows the cause, quoted from a failed step's errors (or the run's)."""

    stage: str = Field(description="The step whose recorded errors hold the line; `run` for a run-level error")
    line: str = Field(description="The line, as recorded (secrets masked)")


class FailureExplanationModel(PlatformBaseModel):
    """`_explain.json`, beside the manifest of a failed or partial run: the AI's explanation of the failure
    (docs/design/ai-output-review.md, P5), read from the run's record only. `_explain.md` is its rendering."""

    integration: str = Field(description="The `review` integration document that wrote it")
    provider: str = Field(description="The integration's type, e.g. 'claude' or 'copilot'")
    model: str = Field(description="The model that answered, as the provider names it")
    prompt_version: str = Field(description="strata's prompt frame version, e.g. 'deploy-explain/1'")
    instructions_sha256: str | None = Field(default=None, description=_INSTRUCTIONS_SHA256)
    instructions: list[InstructionFileModel] | None = Field(default=None, description=_INSTRUCTION_FILES)
    input_sha256: str = Field(description="SHA-256 of the input the model read, as sent")
    cause: str = Field(description="The probable cause, at most a few sentences")
    evidence: list[FailureEvidenceModel] = Field(
        default_factory=list, description="Recorded lines that show it; a line the run never recorded is dropped"
    )
    checks: list[str] = Field(default_factory=list, description="What to check first")
    input_tokens: int = Field(default=0, description="Tokens read, as the provider counts them")
    output_tokens: int = Field(default=0, description="Tokens written")
    dropped: int = Field(default=0, description="Evidence lines left out because the run never recorded them")


class ManifestExplanationModel(PlatformBaseModel):
    """The AI's explanation of this failed run, kept beside the manifest (`review.explain_failures`, P5)."""

    path: str = Field(
        description="Relative path to the explanation's Markdown, `_explain.md`; `_explain.json` beside it"
    )
    sha256: str = Field(description="SHA-256 of `_explain.md` as kept")
    integration: str = Field(description="The `review` integration document that wrote it")
    provider: str = Field(description="The integration's type, e.g. 'claude' or 'copilot'")
    model: str = Field(description="The model that answered, as the provider names it")
    prompt_version: str = Field(description="strata's prompt frame version, e.g. 'deploy-explain/1'")


class DeploymentChangesNoteModel(PlatformBaseModel):
    """One sentence about one changed pin."""

    key: str = Field(description="The pin's key, as the deploy's `pins` has it")
    note: str = Field(description="The sentence, one paragraph")


class DeploymentChangesModel(PlatformBaseModel):
    """`_changes.json`, beside the manifest of a deploy that changed a pin: the AI paragraph the deployment README
    shows under "Changes since the previous deploy" (docs/design/ai-output-review.md, P7b). Written once, when the deploy
    is recorded; the README reads it again on every later rewrite, so it never changes and nothing calls a model
    twice. Not in the manifest: the manifest is sealed before the sink is read, and the paragraph needs the previous
    deploy, which only the sink holds."""

    integration: str = Field(description="The `review` integration document that wrote it")
    provider: str = Field(description="The integration's type, e.g. 'claude' or 'copilot'")
    model: str = Field(description="The model that answered, as the provider names it")
    prompt_version: str = Field(description="strata's prompt frame version, e.g. 'deployment-changes/1'")
    instructions_sha256: str | None = Field(default=None, description=_INSTRUCTIONS_SHA256)
    instructions: list[InstructionFileModel] | None = Field(default=None, description=_INSTRUCTION_FILES)
    input_sha256: str = Field(description="SHA-256 of the input the model read, as sent")
    previous: str = Field(description="The record folder of the deploy the changes are counted from")
    summary: str = Field(description="The paragraph")
    notes: list[DeploymentChangesNoteModel] = Field(default_factory=list, description="A sentence per pin, if any")
    input_tokens: int = Field(default=0, description="Tokens read, as the provider counts them")
    output_tokens: int = Field(default=0, description="Tokens written")
    dropped: int = Field(default=0, description="Notes left out because they named a pin that did not change")


class ManifestPolicyResultModel(PlatformBaseModel):
    """Result of a single policy evaluation recorded in the manifest."""

    policy_name: str = Field(description="Policy name as declared in configuration")
    policy_type: str = Field(description="Policy type, e.g. tenant_zone, required_labels, naming_pattern")
    phase: str = Field(description="Phase when evaluated: validate | build | plan | deploy")
    enforcement: str = Field(description="Enforcement level: deny | warn | audit")
    passed: bool = Field(description="Whether the policy passed")
    violations: list[str] = Field(default_factory=list, description="Violation messages when the policy failed")


class ManifestValidationModel(PlatformBaseModel):
    """What the deploy's validation covered, when it checked only what its deployment needs."""

    scope: list[str] = Field(description="The deployments the validation was scoped to")
    outside_scope: int = Field(
        description="Errors and warnings in documents outside the scope that were not reported", ge=0
    )
    failed_outside_scope: list[str] | None = Field(
        default=None,
        description="Files of documents outside the scope that failed to load, relative to the solution root; left "
        "out when there are none",
    )


# Commented out, not deleted: no real producer populates this today (confirmed — zero
# references outside this model/docs). the removed output-store-lock-audit work doc plans to
# reactivate this as the audit record for the DeploymentOutputStore's own CAS-retry
# writes, not just a Terraform backend lock — uncomment (and restore the `lock` field
# on DeploymentManifestModel below) then.
# class ManifestLockReferenceModel(PlatformBaseModel):
#     """State lock audit trail — which backend held the lock, who, when."""
#
#     lock_id: str = Field(description="Unique lock identifier")
#     backend: str = Field(description="Lock backend type: azurerm | terraform_cloud | s3 | consul | gcs | local")
#     acquired_at: str = Field(description="ISO-8601 timestamp when the lock was acquired")
#     released_at: str | None = Field(default=None, description="ISO-8601 timestamp when the lock was released")
#     holder: str = Field(description="Identity of the lock holder")
#     hostname: str = Field(description="Hostname of the machine that acquired the lock")


class DeploymentManifestModel(PlatformBaseModel):
    """`_manifest.json` — the one substantive persisted audit record for a run."""

    # Identity
    execution_id: str = Field(description="Fresh UUID4, fixed at the top of the run")
    action: Literal["build", "deploy", "destroy"] = Field(description="Action performed")
    version: str | None = Field(default=None, description="strata CLI version that produced this record")
    deployment: PlatformName = Field(description="Deployment document name")
    workspace: PlatformName = Field(description="Workspace document name")
    environment: str | None = Field(default=None, description="Environment label")
    file: str | None = Field(
        default=None,
        description="The deployment document's file, relative to the solution root (absolute when it lives elsewhere)",
    )

    # Timing — started_at fixed at the top of the run, never changes once set
    started_at: str = Field(description="ISO-8601 timestamp when the run started")
    completed_at: str | None = Field(default=None, description="ISO-8601 timestamp when the run completed")
    duration_seconds: float | None = Field(default=None, description="Total wall-clock duration in seconds")

    # Outcome — tri-state, not a bare bool: 'partial' is real signal a bool can't carry
    status: Literal["success", "partial", "failed"] = Field(description="Overall outcome")

    # Flags. No `force`: `deploy run --force` has no effect.
    dry_run: bool = Field(default=False, description="Whether this was a dry run")

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_force(cls, data: Any) -> Any:
        """A manifest written before `force` was removed holds `force: false` (it defaulted to `False`, so
        `exclude_none` kept it).
        It is dropped on read, so `strata audit status` and `changes` still list those records."""
        if isinstance(data, dict) and "force" in data:
            return {key: value for key, value in data.items() if key != "force"}
        return data

    # Actor + git context. No commit author or message: the deployed HEAD is often not the commit that made the
    # change, so they would name the wrong person; `git show <commit_sha>` has both.
    deployed_by: str | None = Field(default=None, description="Resolved actor identity")
    commit_sha: str | None = Field(
        default=None,
        description="Git commit SHA of the solution: the build's record in resolved.yaml, else read at deploy time",
    )
    commit_dirty: bool | None = Field(
        default=None,
        description="Whether the solution had uncommitted changes when it was built; left out when unknown",
    )
    commit_ref: str | None = Field(
        default=None,
        description="The tag the solution's checkout was exactly on when it was built, else its branch, as the build "
        "recorded it in resolved.yaml; left out when unknown or on a detached commit",
    )

    validation: ManifestValidationModel | None = Field(
        default=None,
        description="The deploy validated only what its deployment needs: the scope, and what it left out; left out "
        "when the whole solution was validated",
    )

    pipeline: ManifestPipelineModel | None = Field(
        default=None, description="The CI run that did the deploy; left out for a run outside CI"
    )

    # No pull request: deploys are not PR-triggered, and the deployed HEAD is often not a PR's merge commit.
    change_reference: ChangeReferenceModel | None = Field(
        default=None, description="External change/ticket record, when supplied"
    )

    # Artifacts (BOM)
    artifacts: ManifestArtifactsModel = Field(description="Complete artifact bill of materials")

    # The pins the build applied, keyed as pins are (docs/design/deployed-state.md, D2), so a reader compares them with
    # the pins now without mapping the BOM back.
    pins: dict[str, ManifestPinModel] | None = Field(
        default=None,
        description="The pins the build applied, keyed 'category/target' (from the build's version.yaml); left out "
        "when the build had no version",
    )
    versions: list[str] | None = Field(
        default=None, description="The version documents the build composed, in order; left out without a version"
    )
    version_file: ManifestVersionFileModel | None = Field(
        default=None,
        description="The build's version.yaml, hashed and kept beside the manifest; left out when the build wrote none",
    )
    pinned_by: Literal["spec.version", "--pin"] | None = Field(
        default=None,
        description="Where those documents came from: the deployment's spec.version or the run's --pin",
    )
    restricted: ManifestRestrictedModel | None = Field(
        default=None,
        description="Set when --stage or --scope narrowed the run to some of its steps; left out for a run of every "
        "step",
    )

    # Stages
    stages: list[ManifestStageModel] | None = Field(default=None, description="Results of each deployment stage")

    # Verification (docs/design/post-deploy-verification.md, D9): the stages' checks are in `stages[].checks`
    checks: list[ManifestCheckModel] | None = Field(
        default=None, description="The answers of the deployment's own `spec.verify` checks, when they ran"
    )
    verified: bool | None = Field(
        default=None,
        description="Whether every verify check that ran answered pass or warn; left out when no check ran (none "
        "declared, or `--no-verify`), so 'not checked' is never read as 'verified'",
    )

    # Satellite references — reference-only pattern, applied consistently
    # No `outputs` (step outputs go to the workspace's output store, not a file) and no `signatures` (nothing signs).
    sbom: ManifestSbomReferenceModel | None = Field(default=None, description="Reference to the generated SBOM")
    review: ManifestReviewModel | None = Field(
        default=None,
        description="The plan review the applied plan was approved on, with `_review.md` and `_review.json` kept "
        "beside the manifest; left out when the build path holds no review",
    )
    explanation: ManifestExplanationModel | None = Field(
        default=None,
        description="The AI's explanation of a failed or partial run (`review.explain_failures`), with `_explain.md` "
        "and `_explain.json` kept beside the manifest; left out when none was written",
    )
    policy_results: list[ManifestPolicyResultModel] | None = Field(
        default=None, description="Policy evaluation results from all phases run during this deployment"
    )
    # lock: ManifestLockReferenceModel | None = Field(default=None, description="State lock audit trail")
    # — commented out alongside the class above; same reactivation plan.

    # The run's own findings, by severity
    errors: list[str] | None = Field(default=None, description="Run-level error messages")
    warnings: list[str] | None = Field(default=None, description="Run-level warnings")
    messages: list[str] | None = Field(default=None, description="Run-level informational messages")
