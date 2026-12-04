#!/usr/bin/env python3
"""What every model-backed `review` integration shares (docs/design/ai-output-review.md, "The integrations").

`claude` and `copilot` differ in how they reach a model, not in what a review integration is: an Integration document
whose `configuration.model` names the model (no default, D6), `http_timeout` and `max_retries`, key references bound
before use, and an answer that must be a JSON object. That part lives here once.
"""

import json
from collections.abc import Mapping
from typing import Any, ClassVar

from strata.integrations.capabilities import ConnectionCheckIntegration, CredentialedIntegration, ReviewIntegration
from strata.integrations.errors import ReviewUnavailableError
from strata.integrations.review_settings import ReviewSettings
from strata.models.integration_model import IntegrationModel

#: The configuration keys every model-backed review integration takes; a subclass adds its own.
COMMON_CONFIGURATION_KEYS = frozenset({"model", "http_timeout", "max_retries"})


class ModelReviewIntegration(ReviewIntegration, CredentialedIntegration, ConnectionCheckIntegration):
    """A `review` integration that calls one model. Subclasses build the call; this holds the document's settings.

    After `__init__`, `self._settings` reads the subclass's own keys; `CONFIGURATION_KEYS` lists every key it
    accepts, `COMMON_CONFIGURATION_KEYS` included, so an unknown key is an error.
    """

    CONFIGURATION_KEYS: ClassVar[frozenset[str]] = COMMON_CONFIGURATION_KEYS

    def __init__(self, config: IntegrationModel | None = None) -> None:
        """
        Raises:
            IntegrationError: `integration_configuration_invalid` - an unknown or invalid configuration key, or a
                missing model.
        """
        super().__init__(config)
        self._credentials: dict[str, str] = {}
        configuration: Mapping[str, Any] = (config.spec.configuration or {}) if config is not None else {}
        self._settings = ReviewSettings(self.name, configuration, self.CONFIGURATION_KEYS)
        # Required on a document. Without one (the registry's environment-only form) a review says so when it runs.
        self._model = self._settings.required_text("model") if config is not None else None
        self._http_timeout = self._settings.integer("http_timeout", default=120, minimum=1, maximum=3600)
        self._max_retries = self._settings.integer("max_retries", default=2, minimum=0, maximum=10)

    @property
    def model(self) -> str | None:
        """The model every review asks, from `configuration.model`; None without an Integration document."""
        return self._model

    def _required_model(self) -> str:
        if self._model is None:
            raise ReviewUnavailableError(
                "not_configured", f"{self.name}: no Integration document names the model (configuration.model)"
            )
        return self._model

    def bind_credentials(self, values: Mapping[str, str]) -> None:
        """Keep the resolved key-reference values; read when a request is made."""
        self._credentials = dict(values)


def parse_answer_object(text: str | None) -> dict[str, Any] | None:
    """The model's answer as a JSON object, or None when it is empty, not JSON, or not an object."""
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
