#!/usr/bin/env python3
"""The AI's explanation of a failed deploy (docs/work/ai-output-review.md, P5, use case U2).

With `review.explain_failures: true` on the workspace, a failed or partial `deploy run`, `deploy apply` or
`deploy destroy` asks the workspace's `review` integration (or `review.explain_integration`, for a reasoning model)
why it failed. One call, as the plan review's (P4): strata's versioned frame plus the team's instructions, an answer
held to `EXPLAIN_SCHEMA` and checked again here.

What the model reads is the run's audit record only (D3), taken from the manifest before it is written: every step's
provisioner, how it ended and which phase failed, its recorded errors (how the tool ended and the last lines of its
stderr and stdout, masked when they were recorded) and warnings, the verify checks that did not pass, the run's own
errors, how the run was narrowed, strata's failure category, and for `deploy apply` the plan review's reasons. Every
text is masked again with the run's secret values and checked by the canary before the call.

The answer: a probable cause, at most three recorded lines that show it, and what to check. **An evidence line the
run never recorded is dropped**: the model may only quote, never invent. The explanation is kept beside the manifest
(`_explain.md`, `_explain.json`), which references it by hash; the command shows it and hands it to the job summary.
Advisory only: it never changes how the run ended or its exit code. Quiet when unavailable: one warning
(`deploy_explain_unavailable`).
"""

import hashlib
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from strata.controllers.deployment_records import EXPLAIN_JSON, EXPLAIN_MARKDOWN
from strata.controllers.review_engine import ReviewSkippedError, one_paragraph, prepare_call
from strata.controllers.review_redaction import RedactionError, check_text
from strata.controllers.solution_context import SolutionContext
from strata.integrations.errors import ReviewUnavailableError
from strata.integrations.review_types import ReviewAnswer, ReviewRequest
from strata.logging.config import get_logger
from strata.models.audit_manifest_model import (
    DeploymentManifestModel,
    FailureEvidenceModel,
    FailureExplanationModel,
    ManifestExplanationModel,
)
from strata.models.review_model import ReviewModel
from strata.utils.ci_output import neutralise
from strata.utils.diagnostics import Diagnostics
from strata.utils.markdown_text import md_code, md_text
from strata.utils.secret_values import SecretValues

log = get_logger(__name__)

#: strata's prompt frame for the explanation. Raise `PROMPT_VERSION` with every change to its meaning.
FRAME = Path(__file__).resolve().parent.parent / "templates" / "review" / "explain_system.md"
PROMPT_VERSION = "deploy-explain/1"
#: The step name an evidence line from the run's own errors or the deployment's checks carries.
RUN = "run"
CAUSE_LIMIT = 800
LINE_LIMIT = 400
CHECK_LIMIT = 300
EVIDENCE_MAX = 3
CHECKS_MAX = 5

#: What the model must answer; strict for both providers' structured outputs, counts and lengths applied here.
EXPLAIN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["cause", "evidence", "checks"],
    "properties": {
        "cause": {"type": "string"},
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["stage", "line"],
                "properties": {"stage": {"type": "string"}, "line": {"type": "string"}},
            },
        },
        "checks": {"type": "array", "items": {"type": "string"}},
    },
}

#: Keys whose values are strata's own vocabulary: not masked, not searched by the canary.
_VOCABULARY = frozenset({"action", "status", "failed_phase", "answer", "error_category"})


@dataclass(frozen=True)
class Explained:
    """An explanation written beside a run's manifest: its record, its Markdown and where that is."""

    explanation: FailureExplanationModel
    markdown: str
    path: Path


def failure_input(manifest: DeploymentManifestModel, category: str | None) -> dict[str, Any] | None:
    """What the model reads about the run `manifest` records; `None` unless it failed or was partial."""
    if manifest.status not in ("failed", "partial"):
        return None
    stages = manifest.stages or []
    recorded = {error for stage in stages for error in stage.errors or []}
    payload: dict[str, Any] = {
        "deployment": manifest.deployment,
        "action": manifest.action,
        "status": manifest.status,
        "error_category": category,
        "stages": [_stage(stage) for stage in stages],
        "run_errors": [error for error in manifest.errors or [] if error not in recorded],
        "deployment_checks": [_check(check) for check in manifest.checks or [] if check.answer not in ("pass", "warn")],
    }
    if manifest.restricted is not None:
        payload["restricted"] = {
            "stages": list(manifest.restricted.stages or []),
            "scopes": list(manifest.restricted.scopes or []),
        }
    review = manifest.review
    if review is not None and not review.withheld:
        payload["plan_review"] = {
            "person_asked": review.required,
            "reasons": list(review.reasons or []),
            "ai_risk": None if review.ai is None else review.ai.risk,
        }
    return payload


def _stage(stage: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"name": stage.name, "status": stage.status}
    if stage.provisioner:
        item["provisioner"] = stage.provisioner
    if stage.skip_reason:
        item["skip_reason"] = stage.skip_reason
    failed = next((step.step for step in stage.steps or [] if not step.success), None)
    if failed is not None:
        item["failed_phase"] = failed
    if stage.errors:
        item["errors"] = list(stage.errors)
    if stage.warnings:
        item["warnings"] = list(stage.warnings)
    checks = [_check(check) for check in stage.checks or [] if check.answer not in ("pass", "warn")]
    if checks:
        item["failed_checks"] = checks
    return item


def _check(check: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"name": check.name, "answer": check.answer}
    if check.message:
        item["message"] = check.message
    return item


def _walk(value: Any, clean: Callable[[str], str], key: str = "") -> Any:
    """`value` with every text `clean`ed, except strata's own words (`_VOCABULARY`)."""
    if isinstance(value, str):
        return value if key in _VOCABULARY else clean(value)
    if isinstance(value, list):
        return [_walk(item, clean, key) for item in value]
    if isinstance(value, dict):
        return {name: _walk(item, clean, name) for name, item in value.items()}
    return value


def _texts(value: Any, key: str = "") -> Iterator[str]:
    """Every text in the payload that came from a tool, a record or configuration."""
    if isinstance(value, str):
        if key not in _VOCABULARY:
            yield value
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item, key)
    elif isinstance(value, dict):
        for name, item in value.items():
            yield from _texts(item, name)


def masked_input(payload: dict[str, Any], secrets: SecretValues) -> dict[str, Any]:
    """The payload with every secret value masked and every pipeline command broken, checked by the canary.

    Raises:
        RedactionError: A secret value is still there after masking (JSON-escaped or base64-encoded).
    """
    masked: dict[str, Any] = _walk(payload, lambda text: neutralise(secrets.redact(text)))
    check_text("\n".join(_texts(masked)), secrets, what="failure input")
    return masked


def _flat(text: str) -> str:
    return " ".join(text.split())


def _recorded_lines(masked: dict[str, Any]) -> dict[str, str]:
    """Per step (and `run`), every recorded text the model may quote from, whitespace flattened."""
    by_step: dict[str, list[str]] = {}
    for stage in masked["stages"]:
        texts = by_step.setdefault(stage["name"], [])
        texts += stage.get("errors", []) + stage.get("warnings", [])
        texts += [check.get("message", "") for check in stage.get("failed_checks", [])]
    run = by_step.setdefault(RUN, [])
    run += masked["run_errors"] + [check.get("message", "") for check in masked["deployment_checks"]]
    return {step: "\n".join(_flat(text) for text in texts) for step, texts in by_step.items()}


def read_explain_answer(
    answer: ReviewAnswer,
    masked: dict[str, Any],
    *,
    integration: str,
    provider: str,
    digest: str | None,
    content: str,
) -> FailureExplanationModel:
    """Check the answer against `EXPLAIN_SCHEMA`, and keep only evidence the run recorded, in the step named.

    Raises:
        ReviewUnavailableError: `invalid_answer`, naming where it fails, never what it says.
    """
    errors = sorted(Draft202012Validator(EXPLAIN_SCHEMA).iter_errors(dict(answer.data)), key=lambda e: list(e.path))
    if errors:
        where = "/".join(str(part) for part in errors[0].absolute_path) or "the answer"
        raise ReviewUnavailableError("invalid_answer", f"the answer does not match the schema at {where}")
    recorded = _recorded_lines(masked)
    evidence: list[FailureEvidenceModel] = []
    dropped = 0
    for item in answer.data["evidence"]:
        line = _flat(item["line"])
        haystack = recorded.get(item["stage"])
        if not line or haystack is None or line not in haystack or len(evidence) == EVIDENCE_MAX:
            dropped += 1
            continue
        evidence.append(FailureEvidenceModel(stage=item["stage"], line=one_paragraph(line, LINE_LIMIT)))
    checks = [one_paragraph(check, CHECK_LIMIT) for check in answer.data["checks"] if check.strip()][:CHECKS_MAX]
    return FailureExplanationModel(
        integration=integration,
        provider=provider,
        model=answer.model,
        prompt_version=PROMPT_VERSION,
        instructions_sha256=digest,
        input_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        cause=one_paragraph(answer.data["cause"], CAUSE_LIMIT),
        evidence=evidence,
        checks=checks,
        input_tokens=answer.input_tokens,
        output_tokens=answer.output_tokens,
        dropped=dropped,
    )


def explain_failure(
    context: SolutionContext,
    deployment: str,
    settings: ReviewModel,
    manifest: DeploymentManifestModel,
    category: str | None,
    secrets: SecretValues,
    *,
    integration: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[FailureExplanationModel | None, Diagnostics]:
    """The explanation of the failed run `manifest` records, or `None`: the run did not fail, or the model gave no
    answer (one warning). Never raises: the run has ended, and its record must still be written.

    Uses `review.explain_integration`, else `review.integration`, when `review.explain_failures` asks for it. An
    `integration` asks on demand (`deploy explain`, P5b), whatever `explain_failures` says. Every call or skip writes
    one `deployment_explain_ai` log event.
    """
    diagnostics = Diagnostics()
    payload = failure_input(manifest, category)
    if payload is None or (integration is None and not settings.explain_failures):
        return None, diagnostics
    name = integration or settings.explain_integration or settings.integration or ""
    provider = "unknown"
    started = clock()

    def _heard(value: str) -> None:
        nonlocal provider
        provider = value

    try:
        call = prepare_call(
            context, deployment, settings, secrets, frame_path=FRAME, integration_name=name, on_provider=_heard
        )
        masked = masked_input(payload, secrets)
        content = json.dumps(masked, ensure_ascii=False, sort_keys=True)
        answer = call.integration.complete(ReviewRequest(system=call.system, content=content, schema=EXPLAIN_SCHEMA))
        explanation = read_explain_answer(
            answer, masked, integration=name, provider=provider, digest=call.instructions_sha256, content=content
        )
    except (ReviewSkippedError, ReviewUnavailableError) as exc:
        return None, _unavailable(diagnostics, name, provider, exc.reason, str(exc), clock() - started)
    except RedactionError as exc:
        return None, _unavailable(diagnostics, name, provider, "redaction", str(exc), clock() - started)
    except Exception as exc:  # advisory: nothing here may stop the run's record from being written
        log.exception("deployment_explain_ai_error", integration=name, provider=provider)
        message = f"an unexpected {type(exc).__name__}; the log has the details"
        return None, _unavailable(diagnostics, name, provider, "error", message, clock() - started)
    log.info(
        "deployment_explain_ai",
        integration=name,
        provider=provider,
        model=explanation.model,
        prompt_version=PROMPT_VERSION,
        instructions_sha256=explanation.instructions_sha256,
        input_tokens=explanation.input_tokens,
        output_tokens=explanation.output_tokens,
        duration_seconds=round(clock() - started, 3),
        dropped=explanation.dropped,
    )
    return explanation, diagnostics


def _unavailable(
    diagnostics: Diagnostics, integration: str, provider: str, reason: str, message: str, duration: float
) -> Diagnostics:
    log.info(
        "deployment_explain_ai",
        integration=integration,
        provider=provider,
        prompt_version=PROMPT_VERSION,
        duration_seconds=round(duration, 3),
        skipped_reason=reason,
    )
    diagnostics.warning(
        f"No AI explanation of the failure ({reason}): {message}. The run's own errors above are unchanged.",
        code="deploy_explain_unavailable",
    )
    return diagnostics


def render_explanation(deployment: str, action: str, explanation: FailureExplanationModel) -> str:
    """The explanation as Markdown, labelled with who wrote it; every text from the model or a tool escaped."""
    lines = [
        f"## Why the {action} of {md_text(deployment)} failed",
        "",
        f"*AI-written* (`{md_code(explanation.provider)}`, `{md_code(explanation.model)}`), from the run's recorded "
        "errors. The run's own report is the record; this is advice.",
        "",
        md_text(explanation.cause),
        "",
        "**Evidence**",
        "",
    ]
    if explanation.evidence:
        lines += [f"- `{md_code(item.stage)}`: `{md_code(item.line)}`" for item in explanation.evidence]
    else:
        lines.append("- No line in the recorded errors supports it: read the full log.")
    lines.append("")
    if explanation.checks:
        lines += ["**What to check**", "", *(f"- {md_text(check)}" for check in explanation.checks), ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def write_explanation(
    directory: Path, deployment: str, action: str, explanation: FailureExplanationModel
) -> tuple[Explained, ManifestExplanationModel, dict[str, Path]]:
    """Write `_explain.md` and `_explain.json` into the run's audit folder: what the command shows, the manifest's
    reference to it, and the files a git sink pushes with the record."""
    markdown = render_explanation(deployment, action, explanation)
    markdown_path = directory / EXPLAIN_MARKDOWN
    json_path = directory / EXPLAIN_JSON
    data = markdown.encode("utf-8")
    markdown_path.write_bytes(data)
    json_path.write_text(explanation.model_dump_json(indent=2, exclude_none=True) + "\n", encoding="utf-8")
    reference = ManifestExplanationModel(
        path=EXPLAIN_MARKDOWN,
        sha256=f"sha256:{hashlib.sha256(data).hexdigest()}",
        integration=explanation.integration,
        provider=explanation.provider,
        model=explanation.model,
        prompt_version=explanation.prompt_version,
    )
    return (
        Explained(explanation, markdown, markdown_path),
        reference,
        {EXPLAIN_MARKDOWN: markdown_path, EXPLAIN_JSON: json_path},
    )
