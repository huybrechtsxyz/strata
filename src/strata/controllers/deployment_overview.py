#!/usr/bin/env python3
"""An overview of every deployment, as Markdown, on demand (docs/work/ai-output-review.md, P8).

`strata deploy status --format markdown` renders `deploy status`'s rows as a page for a person or a team channel:
the counts per state, what needs attention (behind, never deployed, unknown, or failed since the last deploy, with
the AI's cause when the failure was explained, P5), then every deployment, grouped by ring when there are rings.
Written on demand, never by a deploy: one file rewritten by every pipeline is what the audit design rejects as an
index (docs/design/deployed-state.md).

With `--ai INTEGRATION`, a `review` integration writes an opening paragraph and a note per deployment that needs
someone, from the same facts (D3: what the audit records hold). One call, the answer held to `OVERVIEW_SCHEMA` and
checked again; a note about a deployment not on the page is dropped. Quiet when unavailable: one warning
(`deploy_status_ai_unavailable`), and the page is written without it.
"""

import hashlib
import json
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from strata.controllers.deployed_state import DeployedStateRow, State
from strata.controllers.deployment_records import PinDifference
from strata.controllers.review_engine import ReviewSkippedError, one_paragraph, prepare_call
from strata.controllers.review_redaction import RedactionError, check_text
from strata.controllers.solution_context import SolutionContext
from strata.integrations.errors import ReviewUnavailableError
from strata.integrations.review_types import ReviewAnswer, ReviewRequest
from strata.logging.config import get_logger
from strata.models.review_model import ReviewModel
from strata.utils.ci_output import neutralise
from strata.utils.diagnostics import Diagnostics
from strata.utils.markdown_text import md_code, md_text, md_when
from strata.utils.secret_values import SecretValues

log = get_logger(__name__)

#: strata's prompt frame for the overview's paragraph. Raise `PROMPT_VERSION` with every change to its meaning.
FRAME = Path(__file__).resolve().parent.parent / "templates" / "review" / "overview_system.md"
PROMPT_VERSION = "deploy-overview/1"
SUMMARY_LIMIT = 1000
NOTE_LIMIT = 300
#: The AI's cause of a failure, as the page shows it: one line.
CAUSE_LIMIT = 200
STATES: tuple[State, ...] = ("current", "behind", "never", "destroyed", "unknown")

OVERVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "attention"],
    "properties": {
        "summary": {"type": "string"},
        "attention": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["deployment", "note"],
                "properties": {"deployment": {"type": "string"}, "note": {"type": "string"}},
            },
        },
    },
}

#: Keys whose values are strata's own vocabulary: not masked, not searched by the canary.
_VOCABULARY = frozenset({"state", "change", "action", "status"})


@dataclass(frozen=True)
class OverviewNote:
    deployment: str
    note: str


@dataclass(frozen=True)
class OverviewAi:
    """The AI's paragraph and notes, with who wrote them."""

    integration: str
    provider: str
    model: str
    summary: str
    attention: tuple[OverviewNote, ...]
    input_sha256: str
    input_tokens: int = 0
    output_tokens: int = 0
    dropped: int = 0


def needs_attention(row: DeployedStateRow) -> bool:
    """Behind, never deployed or unknown, or failed since its last deploy."""
    return row.state in ("behind", "never", "unknown") or row.failed_since > 0


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


def render_overview(
    rows: Sequence[DeployedStateRow],
    *,
    solution: str,
    sink: str,
    generated_at: datetime,
    ai: OverviewAi | None = None,
) -> str:
    """The overview page for `rows` (`deployed_state()`'s), with the AI's paragraph when given."""
    lines = [f"# Deployments of {md_text(solution)}", ""]
    counts = Counter(row.state for row in rows)
    tally = ", ".join(f"{counts[state]} {_state_words(state)}" for state in STATES if counts[state])
    failing = sum(1 for row in rows if row.failed_since)
    header = (
        f"From the audit sink {md_code(sink)}, {md_when(generated_at.isoformat())}. "
        f"{len(rows)} deployment{'' if len(rows) == 1 else 's'}" + (f": {tally}." if tally else ".")
    )
    if failing:
        header += f" {failing} {'has' if failing == 1 else 'have'} a failed attempt since the last deploy."
    lines += [f"*{header}*", ""]
    if ai is not None:
        lines += [f"*AI-written* (`{md_code(ai.provider)}`, `{md_code(ai.model)}`): {md_text(ai.summary)}", ""]

    attention = [row for row in rows if needs_attention(row)]
    notes = {note.deployment: note.note for note in ai.attention} if ai is not None else {}
    lines += ["## Needs attention", ""]
    if attention:
        lines += [_attention_line(row, notes.get(row.deployment)) for row in attention]
    else:
        lines.append("Nothing: every deployment runs what it is pinned to, and none failed since.")
    lines.append("")

    lines += ["## All deployments", ""]
    rings = sorted({row.ring for row in rows if row.ring is not None})
    if not rows:
        lines += ["No deployment matches.", ""]
    elif rings:
        for ring in [*rings, None]:
            group = [row for row in rows if row.ring == ring]
            if group:
                lines += [f"### {md_text(ring) if ring is not None else 'No ring'}", "", *_table(group), ""]
    else:
        lines += [*_table(rows), ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def _state_words(state: str) -> str:
    return {"never": "never deployed"}.get(state, state)


def _attention_line(row: DeployedStateRow, note: str | None) -> str:
    parts = [f"- **`{md_code(row.deployment)}`**, {_state_words(row.state)}"]
    if row.state == "behind" and row.differences:
        parts[0] += ": " + ", ".join(_difference(d) for d in row.differences)
    elif row.reason:
        parts[0] += f": {md_text(row.reason)}"
    sentence = parts[0] + "."
    attempt = row.last_attempt
    if row.failed_since and attempt is not None:
        since = f" since {md_when(row.deployed_at)}" if row.deployed_at else ""
        where = f", the last one at `{md_code(attempt.failed_step)}`" if attempt.failed_step else ""
        count = f"{row.failed_since} failed attempt{'' if row.failed_since == 1 else 's'}"
        sentence += f" {count}{since}{where} ({md_when(attempt.started_at)})."
        if row.explanation_cause:
            sentence += f" *AI: {md_text(one_paragraph(row.explanation_cause, CAUSE_LIMIT))}*"
    if note:
        sentence += f" *AI: {md_text(note)}*"
    return sentence


def _difference(difference: PinDifference) -> str:
    if difference.mark == "+":
        return f"`+ {md_code(difference.key)} {md_code(difference.pinned or '')}`"
    if difference.mark == "-":
        return f"`- {md_code(difference.key)} {md_code(difference.deployed or '')}`"
    return f"`~ {md_code(difference.key)} {md_code(difference.deployed or '')} → {md_code(difference.pinned or '')}`"


def _table(rows: Sequence[DeployedStateRow]) -> list[str]:
    lines = [
        "| Deployment | Workspace | State | Deployed | By | Last attempt |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append(
            f"| `{md_code(row.deployment)}` | {md_text(row.workspace or '-')} | {_state_words(row.state)} | "
            f"{md_when(row.deployed_at) if row.deployed_at else '-'} | {md_text(row.deployed_by or '-')} | "
            f"{_attempt_cell(row)} |"
        )
    return lines


def _attempt_cell(row: DeployedStateRow) -> str:
    attempt = row.last_attempt
    if attempt is None:
        return "-"
    if attempt.status == "success":
        return "restricted"
    text = f"{attempt.action} {attempt.status}"
    if attempt.failed_step:
        text += f" at `{md_code(attempt.failed_step)}`"
    if row.failed_since > 1:
        text += f" ({row.failed_since}×)"
    return text


def overview_input(rows: Sequence[DeployedStateRow]) -> dict[str, Any]:
    """What the model reads: the counts and every deployment's facts, as the page shows them."""
    counts = Counter(row.state for row in rows)
    return {
        "counts": {state: counts[state] for state in STATES},
        "deployments": [_deployment(row) for row in rows],
    }


def _deployment(row: DeployedStateRow) -> dict[str, Any]:
    item: dict[str, Any] = {"deployment": row.deployment, "state": row.state}
    for key, value in (
        ("workspace", row.workspace),
        ("ring", row.ring),
        ("reason", row.reason),
        ("deployed_at", row.deployed_at),
        ("deployed_by", row.deployed_by),
    ):
        if value is not None:
            item[key] = value
    if row.differences:
        item["differences"] = [
            {"key": d.key, "change": d.mark, "running": d.deployed, "pinned": d.pinned} for d in row.differences
        ]
    if row.failed_since:
        item["failed_since_last_deploy"] = row.failed_since
    attempt = row.last_attempt
    if attempt is not None:
        item["last_attempt"] = {
            "action": attempt.action,
            "status": attempt.status,
            "started_at": attempt.started_at,
            **({"failed_step": attempt.failed_step} if attempt.failed_step else {}),
            **({"restricted": [*attempt.stages, *attempt.scopes]} if attempt.restricted else {}),
        }
    if row.explanation_cause:
        item["explained_cause"] = row.explanation_cause
    return item


def _walk(value: Any, clean: Callable[[str], str], key: str = "") -> Any:
    if isinstance(value, str):
        return value if key in _VOCABULARY else clean(value)
    if isinstance(value, list):
        return [_walk(item, clean, key) for item in value]
    if isinstance(value, dict):
        return {name: _walk(item, clean, name) for name, item in value.items()}
    return value


def _texts(value: Any, key: str = "") -> Iterator[str]:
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
        RedactionError: A secret value is still there after masking.
    """
    masked: dict[str, Any] = _walk(payload, lambda text: neutralise(secrets.redact(text)))
    check_text("\n".join(_texts(masked)), secrets, what="overview input")
    return masked


def read_overview_answer(
    answer: ReviewAnswer, names: set[str], *, integration: str, provider: str, content: str
) -> OverviewAi:
    """Check the answer against `OVERVIEW_SCHEMA`, and keep only notes about deployments on the page, one each.

    Raises:
        ReviewUnavailableError: `invalid_answer`, naming where it fails, never what it says.
    """
    errors = sorted(Draft202012Validator(OVERVIEW_SCHEMA).iter_errors(dict(answer.data)), key=lambda e: list(e.path))
    if errors:
        where = "/".join(str(part) for part in errors[0].absolute_path) or "the answer"
        raise ReviewUnavailableError("invalid_answer", f"the answer does not match the schema at {where}")
    notes: list[OverviewNote] = []
    dropped = 0
    for item in answer.data["attention"]:
        if item["deployment"] not in names or any(note.deployment == item["deployment"] for note in notes):
            dropped += 1
            continue
        notes.append(OverviewNote(item["deployment"], one_paragraph(item["note"], NOTE_LIMIT)))
    return OverviewAi(
        integration=integration,
        provider=provider,
        model=answer.model,
        summary=one_paragraph(answer.data["summary"], SUMMARY_LIMIT),
        attention=tuple(notes),
        input_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        input_tokens=answer.input_tokens,
        output_tokens=answer.output_tokens,
        dropped=dropped,
    )


def narrate_overview(
    context: SolutionContext,
    integration: str,
    rows: Sequence[DeployedStateRow],
    *,
    deployment: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[OverviewAi | None, Diagnostics]:
    """The AI's paragraph for `rows`, or `None` with one warning when it cannot be written. Never raises.

    The integration's credential keys resolve for `deployment` (the command's DEPLOYMENT, which picks the sink's
    credentials too), else for the first deployment on the page. Every call or skip writes one
    `deployment_overview_ai` log event.
    """
    diagnostics = Diagnostics()
    if not rows:
        return None, diagnostics
    provider = "unknown"
    started = clock()
    secrets = SecretValues()

    def _heard(value: str) -> None:
        nonlocal provider
        provider = value

    try:
        call = prepare_call(
            context,
            deployment or rows[0].deployment,
            ReviewModel(integration=integration),
            secrets,
            frame_path=FRAME,
            on_provider=_heard,
        )
        masked = masked_input(overview_input(rows), secrets)
        content = json.dumps(masked, ensure_ascii=False, sort_keys=True)
        answer = call.integration.complete(ReviewRequest(system=call.system, content=content, schema=OVERVIEW_SCHEMA))
        names = {row.deployment for row in rows}
        section = read_overview_answer(answer, names, integration=integration, provider=provider, content=content)
    except (ReviewSkippedError, ReviewUnavailableError) as exc:
        return None, _unavailable(diagnostics, integration, provider, exc.reason, str(exc), clock() - started)
    except RedactionError as exc:
        return None, _unavailable(diagnostics, integration, provider, "redaction", str(exc), clock() - started)
    except Exception as exc:  # advisory: the page is written without it
        log.exception("deployment_overview_ai_error", integration=integration, provider=provider)
        message = f"an unexpected {type(exc).__name__}; the log has the details"
        return None, _unavailable(diagnostics, integration, provider, "error", message, clock() - started)
    log.info(
        "deployment_overview_ai",
        integration=integration,
        provider=provider,
        model=section.model,
        prompt_version=PROMPT_VERSION,
        input_tokens=section.input_tokens,
        output_tokens=section.output_tokens,
        duration_seconds=round(clock() - started, 3),
        dropped=section.dropped,
    )
    return section, diagnostics


def _unavailable(
    diagnostics: Diagnostics, integration: str, provider: str, reason: str, message: str, duration: float
) -> Diagnostics:
    log.info(
        "deployment_overview_ai",
        integration=integration,
        provider=provider,
        prompt_version=PROMPT_VERSION,
        duration_seconds=round(duration, 3),
        skipped_reason=reason,
    )
    diagnostics.warning(
        f"No AI paragraph in the overview ({reason}): {message}. The page is written without it.",
        code="deploy_status_ai_unavailable",
    )
    return diagnostics
