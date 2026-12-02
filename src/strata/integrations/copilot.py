#!/usr/bin/env python3
"""GitHub Copilot's models as a `review` integration, through GitHub Models (docs/work/ai-output-review.md).

A plain HTTP call: no extra package. The request and response shapes follow GitHub's own `gh-models` CLI
(`internal/azuremodels`): `POST https://models.github.ai/inference/chat/completions`, or
`/orgs/<organization>/inference/chat/completions` to bill an organization, with a bearer token and an
OpenAI-style chat completion body; the catalog is `GET https://models.github.ai/catalog/models`.

Credentials: a `token` key reference, or without an `authentication` block `GITHUB_TOKEN` (in GitHub Actions, the
job's own token), then `GH_TOKEN`. Which permission the token needs is still to be confirmed against GitHub's
documentation (the work doc tracks it).

The answer is asked for with `response_format: json_schema`; strata validates it again anyway, since not every
model honours the format.
"""

import json
import os
import time
from collections.abc import Callable, Mapping
from typing import Any, ClassVar

from strata.integrations.capabilities import ConnectionCheckIntegration, CredentialedIntegration, ReviewIntegration
from strata.integrations.errors import IntegrationCredentialError, IntegrationError, ReviewUnavailableError
from strata.integrations.review_settings import ReviewSettings
from strata.integrations.review_types import ReviewAnswer, ReviewRequest
from strata.models.integration_model import Capability, IntegrationModel
from strata.utils.transport import NO_RESPONSE, HttpResult, http_request

_ROOT = "https://models.github.ai"
_INFERENCE_PATH = "inference/chat/completions"
_CATALOG_URL = f"{_ROOT}/catalog/models"
_CONFIGURATION_KEYS = frozenset({"model", "organization", "http_timeout", "max_retries"})
_TOKEN_ENV_VARS = ("GITHUB_TOKEN", "GH_TOKEN")
#: The name the answer's schema is given in `response_format`; the API requires one.
_SCHEMA_NAME = "strata_review"
_MAX_RETRY_AFTER = 60
_BODY_PREVIEW = 200
_ORGANIZATION_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")


class CopilotIntegration(ReviewIntegration, CredentialedIntegration, ConnectionCheckIntegration):
    """GitHub Copilot's models, through GitHub Models, behind strata's provider-neutral `review` capability."""

    TYPE: ClassVar[str] = "copilot"
    CAPABILITIES: ClassVar[frozenset[str]] = frozenset({Capability.REVIEW})
    TRANSPORTS: ClassVar[frozenset[str]] = frozenset({"http"})
    COMMAND: ClassVar[str | None] = None

    def __init__(
        self,
        config: IntegrationModel | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """
        Args:
            config: The Integration document. Required in practice: `configuration.model` has no default.
            sleep: Injected for tests; the registry passes only `config`.

        Raises:
            IntegrationError: `integration_configuration_invalid` - an unknown or invalid configuration key, a
                missing model, or an authentication method or field GitHub Models cannot use.
        """
        super().__init__(config)
        self._sleep = sleep
        self._credentials: dict[str, str] = {}
        configuration: Mapping[str, Any] = (config.spec.configuration or {}) if config is not None else {}
        settings = ReviewSettings(self.name, configuration, _CONFIGURATION_KEYS)
        # Required on a document. Without one (the registry's environment-only form) a review says so when it runs.
        self._model = settings.required_text("model") if config is not None else None
        self._organization = settings.optional_text("organization")
        if self._organization is not None and not set(self._organization) <= _ORGANIZATION_CHARACTERS:
            settings.invalid("configuration.organization must be a GitHub organization name")
        self._http_timeout = settings.integer("http_timeout", default=120, minimum=1, maximum=3600)
        self._max_retries = settings.integer("max_retries", default=2, minimum=0, maximum=10)
        auth = config.spec.authentication if config is not None else None
        if auth is not None:
            if auth.method != "token":
                settings.invalid(f"authentication method '{auth.method}' is not supported (use token)")
            if auth.token is not None and auth.token.username is not None:
                settings.invalid("authentication.token.username is not used by GitHub Models")

    @property
    def model(self) -> str | None:
        """The model every review asks, as GitHub Models names it; None without an Integration document."""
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

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _token(self) -> str:
        """The bearer token; `ReviewUnavailableError("credentials")` when there is none."""
        auth = self.config.spec.authentication if self.config is not None else None
        if auth is not None and auth.token is not None:
            value = self._credentials.get(auth.token.token)
            if not value:
                raise ReviewUnavailableError(
                    "credentials", f"{self.name}: the token '{auth.token.token}' was not resolved"
                )
            return value
        for name in _TOKEN_ENV_VARS:
            value = os.environ.get(name)
            if value:
                return value
        raise ReviewUnavailableError(
            "credentials", f"{self.name}: no token: set an authentication block, or GITHUB_TOKEN or GH_TOKEN"
        )

    def _headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"}

    def _send(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResult:
        """Send with retries on no response, 429 and 5xx, waiting as the service asks (capped)."""
        attempt = 0
        while True:
            result = http_request(method, url, headers=headers, body=body, timeout=self._http_timeout)
            retryable = result.status in (NO_RESPONSE, 429) or result.status >= 500
            if not retryable or attempt >= self._max_retries:
                return result
            attempt += 1
            self._sleep(_retry_delay(result, attempt))

    # ------------------------------------------------------------------
    # review
    # ------------------------------------------------------------------

    def complete(self, request: ReviewRequest) -> ReviewAnswer:
        """One chat completion; the answer is the first choice's message, parsed as JSON."""
        model = self._required_model()
        headers = self._headers(self._token())
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.content},
            ],
            "max_tokens": request.max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": _SCHEMA_NAME, "schema": dict(request.schema)},
            },
        }
        path = f"orgs/{self._organization}/{_INFERENCE_PATH}" if self._organization else _INFERENCE_PATH
        result = self._send("POST", f"{_ROOT}/{path}", headers, json.dumps(body).encode("utf-8"))
        if not result.is_successful:
            raise self._failure(result)
        try:
            payload = result.json()
        except ValueError:
            raise ReviewUnavailableError("invalid_answer", f"{self.name}: the response is not JSON") from None
        choice = _first_choice(payload)
        finish_reason = choice.get("finish_reason") if choice is not None else None
        if finish_reason == "content_filter":
            raise ReviewUnavailableError("refused", f"{self.name}: the model's content filter declined this input")
        if finish_reason == "length":
            raise ReviewUnavailableError("truncated", f"{self.name}: the answer was cut off; raise the output limit")
        message = choice.get("message") if choice is not None else None
        content = message.get("content") if isinstance(message, Mapping) else None
        data = _parse_object(content if isinstance(content, str) else None)
        if data is None:
            raise ReviewUnavailableError("invalid_answer", f"{self.name}: the answer is not a JSON object")
        usage = payload.get("usage") if isinstance(payload, Mapping) else None
        answered_by = payload.get("model") if isinstance(payload, Mapping) else None
        return ReviewAnswer(
            data=data,
            model=str(answered_by or model),
            input_tokens=_count(usage, "prompt_tokens"),
            output_tokens=_count(usage, "completion_tokens"),
        )

    def _failure(self, result: HttpResult) -> ReviewUnavailableError:
        if result.status == NO_RESPONSE:
            return ReviewUnavailableError("unreachable", f"{self.name}: GitHub Models did not answer ({result.body})")
        if result.status in (401, 403):
            return ReviewUnavailableError(
                "credentials", f"{self.name}: GitHub Models rejected the token (HTTP {result.status})"
            )
        if result.status == 429:
            return ReviewUnavailableError("rate_limited", f"{self.name}: GitHub Models' rate limit was reached")
        if result.status >= 500:
            return ReviewUnavailableError("unreachable", f"{self.name}: GitHub Models failed (HTTP {result.status})")
        if result.status == 404:
            return ReviewUnavailableError(
                "api_error", f"{self.name}: GitHub Models does not know model {self._model!r} or the organization"
            )
        preview = result.body[:_BODY_PREVIEW]
        return ReviewUnavailableError(
            "api_error", f"{self.name}: GitHub Models answered HTTP {result.status}: {preview}"
        )

    # ------------------------------------------------------------------
    # strata integration check
    # ------------------------------------------------------------------

    def check_connection(self) -> list[str]:
        """Read the catalog with the token and find the model in it: proves the token and the model id."""
        try:
            model = self._required_model()
        except ReviewUnavailableError as error:
            raise IntegrationError(str(error)) from None
        try:
            headers = self._headers(self._token())
        except ReviewUnavailableError as error:
            raise IntegrationCredentialError(str(error)) from None
        result = self._send("GET", _CATALOG_URL, headers, None)
        if result.status in (401, 403):
            raise IntegrationCredentialError(f"{self.name}: GitHub Models rejected the token (HTTP {result.status})")
        if not result.is_successful:
            raise IntegrationError(str(self._failure(result)))
        try:
            catalog = result.json()
        except ValueError:
            raise IntegrationError(f"{self.name}: the GitHub Models catalog is not JSON") from None
        ids = (
            {entry.get("id") for entry in catalog if isinstance(entry, Mapping)} if isinstance(catalog, list) else set()
        )
        if model not in ids:
            raise IntegrationError(f"{self.name}: model {model!r} is not in the GitHub Models catalog")
        billed = f", billed to {self._organization}" if self._organization else ""
        return [f"review: GitHub Models accepted the token; model {model} is in the catalog{billed}"]


def _retry_delay(result: HttpResult, attempt: int) -> float:
    """The service's own wait (`x-ratelimit-timeremaining`, then `Retry-After`), else a backoff; capped."""
    headers = {name.lower(): value for name, value in result.headers.items()}
    for name in ("x-ratelimit-timeremaining", "retry-after"):
        raw = headers.get(name)
        if raw is not None:
            try:
                return float(min(max(int(raw), 0), _MAX_RETRY_AFTER))
            except ValueError:
                pass
    return float(min(2**attempt, _MAX_RETRY_AFTER))


def _first_choice(payload: Any) -> Mapping[str, Any] | None:
    choices = payload.get("choices") if isinstance(payload, Mapping) else None
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        return choices[0]
    return None


def _count(usage: Any, key: str) -> int:
    value = usage.get(key) if isinstance(usage, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _parse_object(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
