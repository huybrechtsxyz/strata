#!/usr/bin/env python3
"""`workspace.spec.review` (docs/design/ai-output-review.md, P2)."""

import pytest
from pydantic import ValidationError

from strata.models.review_model import ReviewAskForPersonModel, ReviewModel


def test_the_defaults_ask_on_every_destroy_and_replace():
    ask = ReviewAskForPersonModel()

    assert (ask.destroy, ask.replace, ask.patterns) == (True, True, None)
    assert ReviewModel().ask_for_person is None


def test_the_ai_settings_and_their_defaults():
    review = ReviewModel.model_validate({"integration": "claude", "instructions": "reviews/plan.md"})
    ask = ReviewAskForPersonModel()

    assert (review.integration, review.instructions) == ("claude", "reviews/plan.md")
    assert (ask.ai_risk, ask.when_unavailable) == ("high", "continue")
    assert ReviewAskForPersonModel.model_validate({"ai_risk": None}).ai_risk is None


def test_patterns_are_kept():
    review = ReviewModel.model_validate({"ask_for_person": {"patterns": ["azurerm_postgresql_*"], "destroy": False}})

    assert review.ask_for_person.patterns == ["azurerm_postgresql_*"]
    assert not review.ask_for_person.destroy


def test_instructions_take_one_file_or_a_list():
    one = ReviewModel.model_validate({"instructions": "reviews/plan.md"})
    listed = ReviewModel.model_validate({"instructions": ["reviews/_shared.txt", "reviews/ring.txt"]})

    assert one.instruction_paths == ("reviews/plan.md",)
    assert listed.instruction_paths == ("reviews/_shared.txt", "reviews/ring.txt")
    assert ReviewModel().instruction_paths == ()


@pytest.mark.parametrize(
    "data",
    [
        {"ask_for_person": {"patterns": [""]}},
        {"ask_for_person": {"unknown": True}},
        {"ask_for_person": {"ai_risk": "extreme"}},
        {"ask_for_person": {"when_unavailable": "maybe"}},
        {"instructions": ""},
        {"instructions": []},
        {"instructions": ["reviews/plan.md", ""]},
        {"instructions": ["reviews/plan.md", "reviews/plan.md"]},
        {"send": "values"},
    ],
)
def test_invalid_settings_are_rejected(data):
    with pytest.raises(ValidationError):
        ReviewModel.model_validate(data)
