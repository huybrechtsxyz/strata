#!/usr/bin/env python3
"""`workspace.spec.review` (docs/work/ai-output-review.md, P2)."""

import pytest
from pydantic import ValidationError

from strata.models.review_model import ReviewAskForPersonModel, ReviewModel


def test_the_defaults_ask_on_every_destroy_and_replace():
    ask = ReviewAskForPersonModel()

    assert (ask.destroy, ask.replace, ask.patterns) == (True, True, None)
    assert ReviewModel().ask_for_person is None


def test_patterns_are_kept():
    review = ReviewModel.model_validate({"ask_for_person": {"patterns": ["azurerm_postgresql_*"], "destroy": False}})

    assert review.ask_for_person.patterns == ["azurerm_postgresql_*"]
    assert not review.ask_for_person.destroy


@pytest.mark.parametrize(
    "data",
    [
        {"ask_for_person": {"patterns": [""]}},
        {"ask_for_person": {"unknown": True}},
        {"integration": "claude"},
    ],
)
def test_invalid_settings_are_rejected(data):
    with pytest.raises(ValidationError):
        ReviewModel.model_validate(data)
