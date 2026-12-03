#!/usr/bin/env python3
"""`strata deploy explain`: the AI's explanation of a failed deploy, on demand, from its record in the git audit sink
(docs/design/ai-output-review.md, P5b).

P5 explains a failure at the failure itself, when the workspace sets `review.explain_failures`. This reads a failed
run's record back from the sink and explains it afterwards: a failure from before `explain_failures` was set, one
whose explanation could not be written then, or one to explain again with another model.

- **Which record** (H2): the newest deploy or destroy, when it failed or was partial; a newer success means there is
  nothing to explain. `--execution-id` picks any failed record.
- **Already explained** (H3): the record's own `_explain.json` is shown, without a call; `again` asks the model anew.
- **Nothing is written back** (H4): a pushed record is evidence. The command prints the explanation, or writes it
  where it is asked to.
- **Which model** (H5): `integration`, else the workspace's `review.explain_integration`, else `review.integration`;
  `review.explain_failures` need not be set.
- **The same call as P5**: `explain_failure()`, its frame, masking, canary and evidence guard, from the same input.
  It masks with the deployment's secret values that resolve here (H6) and the integration's own; one that does not
  resolve is an info, since the record was masked with every value when it was written.
  The failure category comes from the record's `_metrics.json`.
"""

from dataclasses import dataclass, field

from pydantic import ValidationError

from strata.controllers.audit_read import read_sink_checkout, readable_sink
from strata.controllers.deployment_explain import explain_failure, render_explanation
from strata.controllers.deployment_records import METRICS_FILENAME, decide
from strata.controllers.plan_review import review_settings
from strata.controllers.sink_records import SinkRecords
from strata.controllers.solution_context import SolutionContext
from strata.controllers.value_controller import resolve_secret_values
from strata.models.audit_manifest_model import DeploymentManifestModel, FailureExplanationModel
from strata.models.audit_metrics_model import DeploymentMetricsModel
from strata.models.common_models import PlatformKind
from strata.models.review_model import ReviewModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError
from strata.utils.secret_values import SecretValues

FAILED = ("failed", "partial")


@dataclass
class OnDemandExplanation:
    """What `deploy explain` found: the record, and its explanation (stored or asked for now), or why there is none.

    `explanation is None` with a `record`: the model gave no answer (the diagnostics hold the warning). `record is
    None`: nothing to explain, and `note` says why."""

    record: DeploymentManifestModel | None = None
    explanation: FailureExplanationModel | None = None
    markdown: str | None = None
    stored: bool = False
    note: str | None = None
    diagnostics: Diagnostics = field(default_factory=Diagnostics)


def explain_on_demand(
    context: SolutionContext,
    deployment: str,
    *,
    execution_id: str | None = None,
    again: bool = False,
    integration: str | None = None,
) -> OnDemandExplanation:
    """Explain `deployment`'s newest failed deploy or destroy, or the record `execution_id` names.

    Raises:
        UsageError: An unknown deployment or `integration`; an `execution_id` the sink does not hold or whose run did
            not fail; no integration to ask; or no (or several) readable audit sinks.
        AuditReadError: The sink's remote cannot be synced.
    """
    index = context.controller.index
    if index.get(PlatformKind.DEPLOYMENT, deployment) is None:
        raise UsageError(f"Unknown deployment '{deployment}'.")
    if integration is not None and index.get(PlatformKind.INTEGRATION, integration) is None:
        raise UsageError(f"Unknown integration '{integration}' (--integration).")
    sink = readable_sink(context)

    result = OnDemandExplanation()
    checkout = read_sink_checkout(context, sink, deployment, result.diagnostics)
    records = SinkRecords(
        checkout / sink.path if checkout is not None else None,
        result.diagnostics,
        full_read_code="deploy_explain_full_read",
    )
    record = _record(records, deployment, execution_id, result)
    if record is None:
        return result
    result.record = record

    stored = records.explanation_of(record)
    if stored is not None and not again:
        result.explanation, result.stored = stored, True
        result.markdown = render_explanation(deployment, record.action, stored)
        return result

    settings = review_settings(context, deployment) or ReviewModel()
    name = integration or settings.explain_integration or settings.integration
    if name is None:
        raise UsageError(
            f"No integration to explain the failure with: set review.explain_integration or review.integration on "
            f"the workspace of '{deployment}', or pass --integration."
        )
    explanation, found = explain_failure(
        context,
        deployment,
        settings,
        record,
        _category(records, record),
        _secrets(context, deployment, result),
        integration=name,
    )
    result.diagnostics.extend(found)
    if explanation is not None:
        result.explanation = explanation
        result.markdown = render_explanation(deployment, record.action, explanation)
    return result


def _record(
    records: SinkRecords, deployment: str, execution_id: str | None, result: OnDemandExplanation
) -> DeploymentManifestModel | None:
    """The record to explain (H2), or `None` with the reason in `result.note`."""
    if execution_id is not None:
        record = next((m for m in records.newest_first(deployment) if m.execution_id == execution_id), None)
        if record is None:
            raise UsageError(f"The audit sink holds no record of '{deployment}' with execution id '{execution_id}'.")
        if record.status not in FAILED:
            raise UsageError(
                f"The {record.action} of '{deployment}' with execution id '{execution_id}' ended '{record.status}': "
                "nothing to explain."
            )
        return record
    _, latest = decide(records.newest_first(deployment))
    if latest is None:
        result.note = f"The audit sink records no deploy or destroy of '{deployment}': nothing to explain."
        return None
    if latest.status not in FAILED:
        when = latest.completed_at or latest.started_at
        result.note = (
            f"The last {latest.action} of '{deployment}' succeeded ({when}): nothing to explain. "
            "--execution-id explains an earlier failure."
        )
        return None
    return latest


def _secrets(context: SolutionContext, deployment: str, result: OnDemandExplanation) -> SecretValues:
    """The deployment's secret values that resolve here, to mask the input with (H6); the integration's own join
    them in `prepare_call()`. One that does not resolve is an info: the record was masked when it was written."""
    secrets, unresolved = resolve_secret_values(context, deployment)
    if unresolved:
        result.diagnostics.info(
            f"{unresolved} secret value(s) of '{deployment}' could not be resolved here, so the input is masked "
            "without them; the record was masked with every value when it was written.",
            code="deploy_explain_secrets_unresolved",
        )
    return secrets


def _category(records: SinkRecords, record: DeploymentManifestModel) -> str | None:
    """strata's failure category, from the record's `_metrics.json`; `None` when it is missing or unreadable."""
    folder = records.folder_of(record)
    if folder is None:
        return None
    try:
        metrics = DeploymentMetricsModel.model_validate_json((folder / METRICS_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError):
        return None
    return None if metrics.error_category is None else metrics.error_category.value
