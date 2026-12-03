#!/usr/bin/env python3
"""P2 of docs/design/ai-output-review.md: reduce, count and judge the plan documents, without AI."""

import json
from pathlib import Path

import pytest
from test_deploy_controller import _context, _terraform_solution

from strata.controllers.build_controller import build_run
from strata.controllers.deploy_controller import deploy_run
from strata.controllers.plan_review import (
    LISTED,
    REASONS_LISTED,
    REVIEW_JSON,
    REVIEW_MARKDOWN,
    PlanDocumentError,
    PlannedStep,
    apply_rule,
    build_review,
    discard_review,
    pipeline_outputs,
    read_plan_document,
    reduce_plan,
    render_markdown,
    review_plans,
    review_step,
    write_review,
)
from strata.models.review_model import ReviewAskForPersonModel
from strata.utils.transport import CommandResult

SECRET = "hunter2-in-the-plan"


def _change(address, actions, *, type_=None, mode="managed", **extra):
    entry = {
        "address": address,
        "mode": mode,
        "type": type_ or address.split(".")[-2],
        "change": {"actions": actions, **extra.pop("change", {})},
    }
    entry.update(extra)
    return entry


def _plan(*changes):
    return {"format_version": "1.2", "resource_changes": list(changes)}


REPLACE = _change(
    "azurerm_postgresql_flexible_server.main",
    ["delete", "create"],
    action_reason="replace_because_cannot_update",
    change={
        "before": {"sku_name": "B1", "zone": "1", "password": SECRET},
        "after": {"sku_name": "GP2", "zone": "1", "password": SECRET},
        "after_unknown": {"id": True},
        "replace_paths": [["sku_name"]],
    },
)
UPDATE = _change(
    "azurerm_storage_account.logs",
    ["update"],
    change={"before": {"tags": {"a": SECRET}, "kind": "v2"}, "after": {"tags": {"a": "b"}, "kind": "v2"}},
)
CREATE = _change("azurerm_resource_group.rg", ["create"], change={"before": None, "after": {"name": SECRET}})
DESTROY = _change("azurerm_key_vault.old", ["delete"], action_reason="delete_because_no_resource_config")


# ---------------------------------------------------------------------------
# Reduce
# ---------------------------------------------------------------------------


def test_each_action_is_counted_once():
    changes = reduce_plan(
        _plan(
            CREATE,
            UPDATE,
            REPLACE,
            DESTROY,
            _change("azurerm_x.reversed", ["create", "delete"]),
            _change("azurerm_x.gone", ["forget"]),
        )
    )

    assert [(c.address, c.action) for c in changes] == [
        ("azurerm_resource_group.rg", "create"),
        ("azurerm_storage_account.logs", "update"),
        ("azurerm_postgresql_flexible_server.main", "replace"),
        ("azurerm_key_vault.old", "destroy"),
        ("azurerm_x.reversed", "replace"),
        ("azurerm_x.gone", "forget"),
    ]


def test_no_ops_and_data_sources_are_left_out_but_moves_and_imports_are_listed():
    changes = reduce_plan(
        _plan(
            _change("azurerm_x.same", ["no-op"]),
            _change("data.azurerm_client_config.current", ["read"], type_="azurerm_client_config", mode="data"),
            _change("azurerm_x.new_name", ["no-op"], previous_address="azurerm_x.old_name"),
            _change("azurerm_x.adopted", ["no-op"], change={"importing": {"id": "/subscriptions/1"}}),
        )
    )

    assert [(c.address, c.action) for c in changes] == [("azurerm_x.new_name", "move"), ("azurerm_x.adopted", "import")]
    assert changes[0].previous_address == "azurerm_x.old_name"
    assert changes[1].importing


def test_a_replace_keeps_terraforms_reason_and_the_paths_that_force_it():
    (change,) = reduce_plan(_plan(REPLACE))

    assert change.reason == "replace_because_cannot_update"
    assert change.reason_text == "cannot update in place"
    assert change.replace_paths == ("sku_name",)
    assert change.changed == ("id", "sku_name")


def test_replace_paths_render_indexes_and_skip_shapes_strata_does_not_know():
    (change,) = reduce_plan(
        _plan(_change("azurerm_x.a", ["delete", "create"], change={"replace_paths": [["rule", 0, "name"], [], [True]]}))
    )

    assert change.replace_paths == ("rule[0].name",)


def test_an_unknown_reason_code_is_shown_as_it_is():
    (change,) = reduce_plan(_plan(_change("azurerm_x.a", ["delete"], action_reason="delete_because_of_mars")))

    assert change.reason_text == "delete_because_of_mars"


def test_only_names_are_kept_never_a_value():
    reduced = json.dumps([c.to_dict() for c in reduce_plan(_plan(CREATE, UPDATE, REPLACE, DESTROY))])

    assert SECRET not in reduced
    assert '"tags"' in reduced
    assert "GP2" not in reduced


def test_a_create_lists_no_changed_attributes():
    (change,) = reduce_plan(_plan(CREATE))

    assert change.changed == ()


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"resource_changes": []}, "no 'format_version'"),
        ({"format_version": "1.2", "resource_changes": {}}, "not a list"),
        ({"format_version": "1.2", "resource_changes": [{"change": {"actions": []}}]}, "no address"),
        ({"format_version": "1.2", "resource_changes": [{"address": "a.b", "change": {}}]}, "'a.b' has no actions"),
    ],
)
def test_a_document_that_is_not_a_plan_is_an_error(document, message):
    with pytest.raises(PlanDocumentError, match=message):
        reduce_plan(document)


def test_a_plan_without_changes_has_none():
    assert reduce_plan({"format_version": "1.2"}) == ()


@pytest.mark.parametrize(("content", "message"), [("not json", "is not JSON"), ("[1]", "is not a JSON object")])
def test_reading_a_broken_file_is_an_error(tmp_path, content, message):
    path = tmp_path / "s.plan.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(PlanDocumentError, match=message):
        read_plan_document(path)


def test_reading_a_missing_file_is_an_error(tmp_path):
    with pytest.raises(PlanDocumentError, match="cannot read s.plan.json"):
        read_plan_document(tmp_path / "s.plan.json")


# ---------------------------------------------------------------------------
# A step's status
# ---------------------------------------------------------------------------


def _written(tmp_path: Path, *changes, name="infra") -> PlannedStep:
    path = tmp_path / f"{name}.plan.json"
    path.write_text(json.dumps(_plan(*changes)), encoding="utf-8")
    return PlannedStep(name, "terraform", document=path)


def test_a_step_with_a_document_is_reviewed(tmp_path):
    step = review_step(_written(tmp_path, CREATE, DESTROY))

    assert step.status == "reviewed"
    assert (step.count("create"), step.count("destroy"), step.count("update")) == (1, 1, 0)


def test_a_step_whose_tool_writes_no_document_is_listed_as_such():
    step = review_step(PlannedStep("apps", "helm"))

    assert (step.status, step.problem) == ("no_plan_document", None)


def test_a_step_whose_document_was_not_written_is_unreadable():
    step = review_step(PlannedStep("infra", "terraform", problem="no plan document — boom"))

    assert (step.status, step.problem) == ("unreadable", "no plan document — boom")


def test_a_step_whose_document_cannot_be_read_is_unreadable(tmp_path):
    path = tmp_path / "infra.plan.json"
    path.write_text("{", encoding="utf-8")

    step = review_step(PlannedStep("infra", "terraform", document=path))

    assert step.status == "unreadable"
    assert "is not JSON" in step.problem


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def test_by_default_every_destroy_and_replace_asks_for_a_person(tmp_path):
    review = build_review("qas", [_written(tmp_path, CREATE, UPDATE, REPLACE, DESTROY)], ReviewAskForPersonModel())

    assert review.required
    assert review.reasons == (
        "replace: infra: azurerm_postgresql_flexible_server.main (cannot update in place: sku_name)",
        "destroy: infra: azurerm_key_vault.old (removed from the configuration)",
    )


def test_creates_and_updates_alone_ask_for_no_one(tmp_path):
    review = build_review("qas", [_written(tmp_path, CREATE, UPDATE)], ReviewAskForPersonModel())

    assert not review.required
    assert review.reasons == ()


def test_destroy_and_replace_can_be_switched_off(tmp_path):
    ask = ReviewAskForPersonModel(destroy=False, replace=False)

    review = build_review("qas", [_written(tmp_path, REPLACE, DESTROY)], ask)

    assert not review.required


def test_a_pattern_matches_the_type_or_the_address_an_update_included(tmp_path):
    ask = ReviewAskForPersonModel(patterns=["azurerm_storage_*", "module.network.*"])
    network = _change("module.network.azurerm_subnet.app", ["create"], type_="azurerm_subnet")

    review = build_review("qas", [_written(tmp_path, UPDATE, network, CREATE)], ask)

    assert review.reasons == (
        "update, matches 'azurerm_storage_*': infra: azurerm_storage_account.logs",
        "create, matches 'module.network.*': infra: module.network.azurerm_subnet.app",
    )


def test_a_pattern_catches_a_destroy_the_destroy_rule_lets_through(tmp_path):
    ask = ReviewAskForPersonModel(destroy=False, patterns=["azurerm_key_vault"])

    review = build_review("qas", [_written(tmp_path, DESTROY)], ask)

    assert review.reasons == (
        "destroy, matches 'azurerm_key_vault': infra: azurerm_key_vault.old (removed from the configuration)",
    )


def test_one_reason_per_change_even_when_several_rules_hit(tmp_path):
    ask = ReviewAskForPersonModel(patterns=["azurerm_postgresql_*", "*"])

    review = build_review("qas", [_written(tmp_path, REPLACE)], ask)

    assert len(review.reasons) == 1


def test_a_move_or_import_never_matches_a_pattern(tmp_path):
    ask = ReviewAskForPersonModel(patterns=["*"])
    moved = _change("azurerm_x.b", ["no-op"], previous_address="azurerm_x.a")

    assert not build_review("qas", [_written(tmp_path, moved)], ask).required


def test_an_unreadable_plan_always_asks_for_a_person(tmp_path):
    ask = ReviewAskForPersonModel(destroy=False, replace=False)

    review = build_review("qas", [PlannedStep("infra", "terraform", problem="no plan document — boom")], ask)

    assert review.reasons == ("not reviewed: infra: no plan document — boom",)


def test_a_step_without_a_plan_document_asks_for_no_one():
    assert not build_review("qas", [PlannedStep("apps", "helm")], ReviewAskForPersonModel()).required


def test_apply_rule_over_several_steps_names_each_step(tmp_path):
    steps = [review_step(_written(tmp_path, DESTROY, name="a")), review_step(_written(tmp_path, DESTROY, name="b"))]

    reasons = apply_rule(steps, ReviewAskForPersonModel())

    assert [reason.split(":")[1].strip() for reason in reasons] == ["a", "b"]


# ---------------------------------------------------------------------------
# The summary and the outputs
# ---------------------------------------------------------------------------


def test_the_summary_leads_with_the_verdict_then_the_table_then_the_list(tmp_path):
    review = build_review(
        "qas-contoso",
        [_written(tmp_path, CREATE, UPDATE, REPLACE), PlannedStep("apps", "helm")],
        ReviewAskForPersonModel(),
    )

    text = render_markdown(review, version="9.9.9")

    assert text.splitlines()[:3] == [
        "## Plan review: qas-contoso",
        "",
        "**A person should approve this plan** (1 reason(s)):",
    ]
    assert "| infra | terraform | 1 | 1 | 1 | 0 |  |" in text
    assert "| apps | helm | — | — | — | — | no plan document (helm) |" in text
    assert "- **replace** infra: `azurerm_postgresql_flexible_server.main`: cannot update in place: sku_name" in text
    assert "Written by strata 9.9.9 from the saved plans. No AI was involved." in text
    assert SECRET not in text


def test_a_summary_without_reasons_says_so(tmp_path):
    text = render_markdown(build_review("qas", [_written(tmp_path, CREATE)], ReviewAskForPersonModel()), version="1")

    assert "No destroy, replace or watched resource: strata's rule asks for no approval." in text
    assert "### Replaced and destroyed" not in text


def test_moves_imports_and_forgets_go_in_the_last_column(tmp_path):
    moved = _change("azurerm_x.b", ["no-op"], previous_address="azurerm_x.a")
    forgotten = _change("azurerm_x.c", ["forget"])

    text = render_markdown(build_review("qas", [_written(tmp_path, moved, forgotten)], ReviewAskForPersonModel()))

    assert "| infra | terraform | 0 | 0 | 0 | 0 | 1 forget, 1 move |" in text


def test_a_long_list_is_cut_in_the_summary_and_kept_whole_in_the_json(tmp_path):
    destroys = [_change(f"azurerm_x.r{i}", ["delete"]) for i in range(LISTED + 5)]
    review = build_review("qas", [_written(tmp_path, *destroys)], ReviewAskForPersonModel())

    text = render_markdown(review, version="1")

    assert f"- … and 5 more, in {REVIEW_JSON}" in text
    assert len(review.to_dict()["steps"][0]["changes"]) == LISTED + 5


def test_the_outputs_are_required_and_one_reason_per_line(tmp_path):
    review = build_review("qas", [_written(tmp_path, REPLACE, DESTROY)], ReviewAskForPersonModel())

    outputs = pipeline_outputs(review)

    assert outputs["required"] == "true"
    assert outputs["reasons"].splitlines() == list(review.reasons)


def test_the_outputs_without_reasons():
    review = build_review("qas", [], ReviewAskForPersonModel())

    assert pipeline_outputs(review) == {"required": "false", "reasons": ""}


def test_the_reasons_output_is_cut_too(tmp_path):
    destroys = [_change(f"azurerm_x.r{i}", ["delete"]) for i in range(REASONS_LISTED + 3)]
    review = build_review("qas", [_written(tmp_path, *destroys)], ReviewAskForPersonModel())

    lines = pipeline_outputs(review)["reasons"].splitlines()

    assert len(lines) == REASONS_LISTED + 1
    assert lines[-1] == "and 3 more"


def test_the_review_files_are_written_and_discarded(tmp_path):
    review = build_review("qas", [_written(tmp_path, REPLACE)], ReviewAskForPersonModel())

    json_path, markdown_path = write_review(review, tmp_path, "# summary\n")

    saved = json.loads(json_path.read_text(encoding="utf-8"))
    assert (saved["format"], saved["deployment"], saved["required"]) == (1, "qas", True)
    assert saved["steps"][0]["counts"] == {
        "create": 0,
        "update": 0,
        "replace": 1,
        "destroy": 0,
        "forget": 0,
        "move": 0,
        "import": 0,
    }
    assert markdown_path.read_text(encoding="utf-8") == "# summary\n"
    assert not list(tmp_path.glob("*.tmp"))

    discard_review(tmp_path)

    assert not (tmp_path / REVIEW_JSON).exists()
    assert not (tmp_path / REVIEW_MARKDOWN).exists()


# ---------------------------------------------------------------------------
# Wired into deploy_run and the workspace
# ---------------------------------------------------------------------------


@pytest.fixture
def terraform(monkeypatch):
    """Every terraform call succeeds; `show` prints `state["show"]`."""
    state = {"show": CommandResult(returncode=0, stdout=json.dumps(_plan(REPLACE)), stderr=""), "calls": []}

    def _run(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        state["calls"].append(list(args))
        if args[1] == "show":
            return state["show"]
        return CommandResult(returncode=0, stdout="ok", stderr="")

    import strata.integrations.base as base_module

    monkeypatch.setattr(base_module, "run_command", _run)
    monkeypatch.setattr(base_module.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return state


@pytest.fixture
def built(tmp_path: Path):
    root = _terraform_solution(tmp_path)
    build_path = tmp_path / "build"
    build_run(_context(root), "app", build_path)
    return root, build_path


def test_deploy_run_reports_each_planned_step_with_its_document(built, terraform):
    root, build_path = built
    planned: list[PlannedStep] = []

    diagnostics = deploy_run(_context(root), "app", build_path, dry_run=True, on_plan=planned.append)

    assert diagnostics.ok, diagnostics.messages()
    assert planned == [PlannedStep("apply_infra", "terraform", document=build_path / "infra" / "apply_infra.plan.json")]


def test_deploy_run_reports_a_document_it_could_not_write(built, terraform):
    root, build_path = built
    terraform["show"] = CommandResult(returncode=1, stdout="", stderr="Error: boom")
    planned: list[PlannedStep] = []

    deploy_run(_context(root), "app", build_path, dry_run=True, on_plan=planned.append)

    (step,) = planned
    assert step.document is None
    assert "Error: boom" in step.problem


def test_a_destroy_preview_reports_no_plan(built, terraform):
    root, build_path = built
    planned: list[PlannedStep] = []

    deploy_run(_context(root), "app", build_path, destroy=True, dry_run=True, on_plan=planned.append)

    assert planned == []


@pytest.mark.parametrize(
    ("kwargs", "kept"),
    [
        ({"dry_run": True}, False),
        ({"force": True}, False),
        ({"use_saved_plan": True}, True),
        ({"stop_after": "check"}, True),
        ({"smoke_test": True}, True),
    ],
)
def test_a_run_that_plans_again_removes_the_old_review(built, terraform, kwargs, kept):
    root, build_path = built
    (build_path / "infra" / "apply_infra.tfplan").write_text("fake plan", encoding="utf-8")
    for name in (REVIEW_JSON, REVIEW_MARKDOWN):
        (build_path / name).write_text("old", encoding="utf-8")

    deploy_run(_context(root), "app", build_path, **kwargs)

    assert (build_path / REVIEW_JSON).exists() is kept
    assert (build_path / REVIEW_MARKDOWN).exists() is kept


def test_review_plans_reads_the_workspaces_settings(built, terraform):
    root, build_path = built
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8") + "  review:\n    ask_for_person:\n      replace: false\n",
        encoding="utf-8",
    )
    planned: list[PlannedStep] = []
    deploy_run(_context(root), "app", build_path, dry_run=True, on_plan=planned.append)

    review = review_plans(_context(root), "app", planned)

    assert not review.required
    assert review.steps[0].count("replace") == 1


def test_review_plans_without_settings_uses_the_defaults(built, terraform):
    root, build_path = built
    planned: list[PlannedStep] = []
    deploy_run(_context(root), "app", build_path, dry_run=True, on_plan=planned.append)

    review = review_plans(_context(root), "app", planned)

    assert review.required
    assert review.reasons[0].startswith("replace: apply_infra: azurerm_postgresql_flexible_server.main")
