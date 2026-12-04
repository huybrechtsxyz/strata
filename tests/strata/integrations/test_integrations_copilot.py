#!/usr/bin/env python3
"""Tests for the `copilot` review integration, through GitHub Models (docs/design/ai-output-review.md).

Offline: `strata.integrations.copilot.http_request` is replaced by a scripted fake and `sleep` is injected. The
shapes follow GitHub's `gh-models` CLI (`internal/azuremodels`).
"""

import json
from types import SimpleNamespace

import pytest

from strata.integrations import copilot as copilot_module
from strata.integrations import registry
from strata.integrations.copilot import CopilotIntegration
from strata.integrations.errors import IntegrationCredentialError, IntegrationError, ReviewUnavailableError
from strata.integrations.review_types import ReviewRequest
from strata.models.integration_model import IntegrationModel
from strata.utils.transport import NO_RESPONSE, HttpResult

INFERENCE_URL = "https://models.github.ai/inference/chat/completions"
CATALOG_URL = "https://models.github.ai/catalog/models"
SCHEMA = {"type": "object", "properties": {"risk": {"type": "string"}}, "required": ["risk"]}
ANSWER = {"risk": "low"}


class _FakeHttp:
    """Answers each request with the next scripted result and records what was sent."""

    def __init__(self, *results: HttpResult) -> None:
        self.results = list(results)
        self.calls: list[SimpleNamespace] = []

    def __call__(self, method, url, *, headers=None, body=None, timeout=30):
        self.calls.append(SimpleNamespace(method=method, url=url, headers=dict(headers or {}), body=body))
        if not self.results:
            raise AssertionError(f"unexpected request: {method} {url}")
        return self.results.pop(0)


def _completion(content: str | None, *, finish_reason: str = "stop", usage: dict | None = None) -> HttpResult:
    payload = {
        "model": "openai/gpt-4.1-mini",
        "choices": [{"index": 0, "finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}],
        "usage": usage if usage is not None else {"prompt_tokens": 900, "completion_tokens": 40},
    }
    return HttpResult(status=200, body=json.dumps(payload))


def _document(configuration=None, authentication=None) -> IntegrationModel:
    spec: dict = {
        "type": "copilot",
        "capabilities": ["review"],
        "configuration": {"model": "openai/gpt-4.1-mini"} if configuration is None else configuration,
    }
    if authentication is not None:
        spec["authentication"] = authentication
    return IntegrationModel.model_validate({"meta": {"name": "copilot"}, "spec": spec})


_TOKEN_AUTH = {"method": "token", "token": {"token": "GITHUB_MODELS_TOKEN"}}


@pytest.fixture
def http(monkeypatch):
    def install(*results: HttpResult) -> _FakeHttp:
        fake = _FakeHttp(*results)
        monkeypatch.setattr(copilot_module, "http_request", fake)
        return fake

    return install


@pytest.fixture
def no_token_env(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)


def _integration(document=None, sleeps: list[float] | None = None, **credentials) -> CopilotIntegration:
    record = sleeps if sleeps is not None else []
    integration = CopilotIntegration(document or _document(), sleep=record.append)
    integration.bind_credentials(credentials or {"GITHUB_MODELS_TOKEN": "ghp_test"})
    return integration


def _request() -> ReviewRequest:
    return ReviewRequest(system="You review plans.", content='{"changes": []}', schema=SCHEMA, max_output_tokens=700)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_the_registry_builds_the_class():
    integration = registry.get("copilot", _document())

    assert isinstance(integration, CopilotIntegration) and integration.model == "openai/gpt-4.1-mini"


@pytest.mark.parametrize(
    ("configuration", "fragment"),
    [
        ({}, "configuration.model is required"),
        ({"model": "m", "endpoint": "x"}, "unknown configuration key(s) endpoint"),
        ({"model": "m", "organization": "not/an org"}, "must be a GitHub organization name"),
        ({"model": "m", "http_timeout": 0}, "configuration.http_timeout must be an integer 1-3600"),
    ],
)
def test_invalid_configuration_names_the_key(configuration, fragment):
    with pytest.raises(IntegrationError, match="integration_configuration_invalid") as raised:
        CopilotIntegration(_document(configuration))
    assert fragment in str(raised.value)


def test_without_a_document_the_class_builds_and_a_review_says_what_is_missing(http):
    fake = http()
    integration = registry.get("copilot")

    assert integration.model is None
    with pytest.raises(ReviewUnavailableError) as raised:
        integration.complete(_request())
    assert raised.value.reason == "not_configured" and not fake.calls
    with pytest.raises(IntegrationError, match="configuration.model"):
        integration.check_connection()


def test_only_a_token_authenticates():
    with pytest.raises(IntegrationError, match="'api_key' is not supported"):
        CopilotIntegration(_document(authentication={"method": "api_key", "api_key": {"api_key": "K"}}))
    with pytest.raises(IntegrationError, match="username is not used"):
        CopilotIntegration(_document(authentication={"method": "token", "token": {"token": "T", "username": "u"}}))


# ---------------------------------------------------------------------------
# platform: cli - configuration (docs/work/copilot-cli-review.md, Phase 1)
# ---------------------------------------------------------------------------

_CLI = {"platform": "cli", "model": "claude-sonnet-5"}


def _cli_document(authentication=None, transport=None, **configuration) -> IntegrationModel:
    document = _document({**_CLI, **configuration}, authentication)
    if transport is not None:
        document = document.model_copy(update={"spec": document.spec.model_copy(update={"transport": transport})})
    return document


@pytest.fixture
def no_copilot_token_env(monkeypatch):
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN", raising=False)


@pytest.mark.parametrize(
    ("configuration", "fragment"),
    [
        ({"model": "m", "platform": "api"}, "configuration.platform must be one of models, cli"),
        ({"model": "m", "host": "contoso.ghe.com"}, "configuration.host is only used with platform: cli"),
        ({**_CLI, "organization": "contoso"}, "configuration.organization is only used with platform: models"),
        ({**_CLI, "max_retries": 1}, "configuration.max_retries is not used with platform: cli"),
        ({**_CLI, "host": "https://contoso.ghe.com"}, "configuration.host must be a host name only"),
        ({**_CLI, "host": "contoso.ghe.com:443"}, "configuration.host must be a host name only"),
        ({**_CLI, "host": "contoso.ghe.com/path"}, "configuration.host must be a host name only"),
        ({**_CLI, "host": "user@contoso.ghe.com"}, "configuration.host must be a host name only"),
        ({**_CLI, "host": "-contoso.ghe.com"}, "configuration.host must be a host name only"),
        ({**_CLI, "host": "contoso..ghe.com"}, "configuration.host must be a host name only"),
        ({**_CLI, "model": "openai/gpt-4.1"}, "configuration.model must be a Copilot model id"),
        ({**_CLI, "model": "m --yolo"}, "configuration.model must be a Copilot model id"),
        ({**_CLI, "model": "%COMSPEC%"}, "configuration.model must be a Copilot model id"),
    ],
)
def test_a_configuration_the_platform_does_not_use_names_the_key(configuration, fragment):
    with pytest.raises(IntegrationError, match="integration_configuration_invalid") as raised:
        CopilotIntegration(_document(configuration))
    assert fragment in str(raised.value)


def test_models_stays_the_default_and_keeps_its_transport_with_copilot_on_path(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda command, *a, **k: f"/usr/bin/{command}")
    integration = CopilotIntegration(_document())

    assert (integration.platform, integration.transport, integration.host) == ("models", "http", None)
    assert integration.endpoint == INFERENCE_URL


def test_cli_is_reached_over_the_cli_and_signs_in_to_its_host():
    integration = CopilotIntegration(_cli_document(host="Contoso.GHE.com"))

    assert (integration.platform, integration.transport, integration.command) == ("cli", "cli", "copilot")
    assert (integration.host, integration.endpoint) == ("contoso.ghe.com", "https://contoso.ghe.com")
    assert CopilotIntegration(_cli_document()).endpoint == "https://github.com"


@pytest.mark.parametrize(
    ("configuration", "transport"),
    [({"model": "m"}, "cli"), (_CLI, "http"), (_CLI, "sdk")],
)
def test_a_transport_that_contradicts_the_platform_is_rejected(configuration, transport):
    document = _document(configuration)
    document = document.model_copy(update={"spec": document.spec.model_copy(update={"transport": transport})})
    with pytest.raises(IntegrationError, match="contradicts platform"):
        CopilotIntegration(document)


def test_a_transport_that_matches_the_platform_is_accepted():
    assert CopilotIntegration(_cli_document(transport="cli")).transport == "cli"


def test_document_transports_follow_the_platform():
    assert CopilotIntegration.document_transports(_document().spec) == frozenset({"http"})
    assert CopilotIntegration.document_transports(_cli_document().spec) == frozenset({"cli"})
    assert CopilotIntegration.document_transports(_document({"model": "m", "platform": 3}).spec) == frozenset(
        {"http", "cli"}
    )


def _cli_integration(document=None, **credentials) -> CopilotIntegration:
    integration = CopilotIntegration(document or _cli_document())
    integration.bind_credentials(credentials)
    return integration


def test_cli_rejects_a_classic_pat_before_anything_runs(http, no_copilot_token_env):
    fake = http()
    integration = _cli_integration(_cli_document(_TOKEN_AUTH), GITHUB_MODELS_TOKEN="ghp_classic")

    with pytest.raises(ReviewUnavailableError) as raised:
        integration.complete(_request())
    assert raised.value.reason == "credentials" and "classic personal access token" in str(raised.value)
    assert "ghp_classic" not in str(raised.value) and not fake.calls
    with pytest.raises(IntegrationCredentialError, match="classic personal access token"):
        integration.check_connection()


def test_cli_rejects_a_classic_pat_from_copilot_github_token(monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "ghp_classic")
    with pytest.raises(ReviewUnavailableError) as raised:
        _cli_integration().complete(_request())
    assert raised.value.reason == "credentials"


def test_cli_reports_an_unresolved_token_reference(no_copilot_token_env):
    with pytest.raises(ReviewUnavailableError) as raised:
        _cli_integration(_cli_document(_TOKEN_AUTH)).complete(_request())
    assert raised.value.reason == "credentials" and "'GITHUB_MODELS_TOKEN' was not resolved" in str(raised.value)


@pytest.mark.parametrize(
    ("authentication", "credentials", "env", "expected"),
    [
        (_TOKEN_AUTH, {"GITHUB_MODELS_TOKEN": "github_pat_reference"}, {}, "github_pat_reference"),
        (
            _TOKEN_AUTH,
            {"GITHUB_MODELS_TOKEN": "github_pat_reference"},
            {"COPILOT_GITHUB_TOKEN": "gho_env"},
            "github_pat_reference",
        ),
        (None, {}, {"COPILOT_GITHUB_TOKEN": "gho_env"}, "gho_env"),
        (None, {}, {"GITHUB_TOKEN": "ghs_actions", "GH_TOKEN": "gho_gh"}, None),
    ],
)
def test_cli_token_never_reads_github_token_or_gh_token(monkeypatch, authentication, credentials, env, expected):
    for name in ("COPILOT_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    integration = _cli_integration(_cli_document(authentication), **credentials)

    assert integration._cli_token() == expected


def test_cli_review_is_skipped_until_the_run_is_built(http, no_copilot_token_env):
    fake = http()
    integration = _cli_integration(_cli_document(_TOKEN_AUTH), GITHUB_MODELS_TOKEN="github_pat_x")

    with pytest.raises(ReviewUnavailableError) as raised:
        integration.complete(_request())
    assert raised.value.reason == "not_installed" and "platform: cli" in str(raised.value) and not fake.calls
    with pytest.raises(IntegrationError, match="platform: cli is not available"):
        integration.check_connection()


# ---------------------------------------------------------------------------
# complete()
# ---------------------------------------------------------------------------


def test_complete_posts_one_chat_completion_with_the_schema(http):
    fake = http(_completion(json.dumps(ANSWER)))
    integration = _integration(_document(authentication=_TOKEN_AUTH))

    answer = integration.complete(_request())

    assert answer.data == ANSWER
    assert (answer.model, answer.input_tokens, answer.output_tokens) == ("openai/gpt-4.1-mini", 900, 40)
    (call,) = fake.calls
    assert (call.method, call.url) == ("POST", INFERENCE_URL)
    assert call.headers["Authorization"] == "Bearer ghp_test"
    assert json.loads(call.body) == {
        "model": "openai/gpt-4.1-mini",
        "messages": [
            {"role": "system", "content": "You review plans."},
            {"role": "user", "content": '{"changes": []}'},
        ],
        "max_tokens": 700,
        "response_format": {"type": "json_schema", "json_schema": {"name": "strata_review", "schema": SCHEMA}},
    }


def test_an_organization_bills_the_org_endpoint(http):
    fake = http(_completion(json.dumps(ANSWER)))
    document = _document({"model": "openai/gpt-4.1-mini", "organization": "contoso"}, _TOKEN_AUTH)

    integration = _integration(document)
    integration.complete(_request())

    assert fake.calls[0].url == "https://models.github.ai/orgs/contoso/inference/chat/completions"
    assert integration.endpoint == fake.calls[0].url  # what the log event names
    assert _integration(_document()).endpoint == "https://models.github.ai/inference/chat/completions"


def test_without_authentication_github_token_is_used(http, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_from_actions")
    fake = http(_completion(json.dumps(ANSWER)))

    integration = CopilotIntegration(_document())
    integration.bind_credentials({})
    integration.complete(_request())

    assert fake.calls[0].headers["Authorization"] == "Bearer ghs_from_actions"


def test_no_token_anywhere_is_unavailable_for_credentials(http, no_token_env):
    fake = http()
    integration = CopilotIntegration(_document())
    integration.bind_credentials({})

    with pytest.raises(ReviewUnavailableError) as raised:
        integration.complete(_request())
    assert raised.value.reason == "credentials" and not fake.calls


def test_missing_usage_counts_as_zero(http):
    http(_completion(json.dumps(ANSWER), usage={}))

    answer = _integration(_document(authentication=_TOKEN_AUTH)).complete(_request())

    assert (answer.input_tokens, answer.output_tokens) == (0, 0)


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (_completion(None, finish_reason="content_filter"), "refused"),
        (_completion('{"risk": "lo', finish_reason="length"), "truncated"),
        (_completion("not json"), "invalid_answer"),
        (_completion("[1, 2]"), "invalid_answer"),
        (HttpResult(status=200, body="<html>"), "invalid_answer"),
        (HttpResult(status=200, body=json.dumps({"choices": []})), "invalid_answer"),
        (HttpResult(status=401, body="{}"), "credentials"),
        (HttpResult(status=403, body="{}"), "credentials"),
        (HttpResult(status=404, body="{}"), "api_error"),
        (HttpResult(status=400, body='{"error": "bad schema"}'), "api_error"),
    ],
)
def test_an_unusable_response_is_unavailable_with_its_reason(http, result, reason):
    http(result)
    with pytest.raises(ReviewUnavailableError) as raised:
        _integration(_document(authentication=_TOKEN_AUTH)).complete(_request())
    assert raised.value.reason == reason


def test_429_and_5xx_are_retried_waiting_as_asked_then_succeed(http):
    sleeps: list[float] = []
    fake = http(
        HttpResult(status=429, body="", headers={"x-ratelimit-timeremaining": "7"}),
        HttpResult(status=503, body="", headers={"Retry-After": "500"}),
        _completion(json.dumps(ANSWER)),
    )

    _integration(_document(authentication=_TOKEN_AUTH), sleeps).complete(_request())

    assert len(fake.calls) == 3 and sleeps == [7.0, 60.0]  # the second wait is capped


@pytest.mark.parametrize(
    ("final", "reason"),
    [
        (HttpResult(status=429, body=""), "rate_limited"),
        (HttpResult(status=502, body=""), "unreachable"),
        (HttpResult(status=NO_RESPONSE, body="connection reset"), "unreachable"),
    ],
)
def test_retries_run_out_with_the_last_reason(http, final, reason):
    sleeps: list[float] = []
    http(final, final, final)
    with pytest.raises(ReviewUnavailableError) as raised:
        _integration(_document(authentication=_TOKEN_AUTH), sleeps).complete(_request())
    assert raised.value.reason == reason and sleeps == [2.0, 4.0]


def test_an_error_body_is_quoted_short(http):
    http(HttpResult(status=422, body="x" * 500))
    with pytest.raises(ReviewUnavailableError) as raised:
        _integration(_document(authentication=_TOKEN_AUTH)).complete(_request())
    assert str(raised.value).endswith("x" * 200)


# ---------------------------------------------------------------------------
# check_connection()
# ---------------------------------------------------------------------------


def test_check_connection_finds_the_model_in_the_catalog(http):
    catalog = [{"id": "openai/gpt-4.1"}, {"id": "openai/gpt-4.1-mini"}]
    fake = http(HttpResult(status=200, body=json.dumps(catalog)))
    document = _document({"model": "openai/gpt-4.1-mini", "organization": "contoso"}, _TOKEN_AUTH)

    lines = _integration(document).check_connection()

    assert lines == [
        "review: GitHub Models accepted the token; model openai/gpt-4.1-mini is in the catalog, billed to contoso"
    ]
    assert (fake.calls[0].method, fake.calls[0].url) == ("GET", CATALOG_URL)


def test_check_connection_reports_a_model_not_in_the_catalog(http):
    http(HttpResult(status=200, body=json.dumps([{"id": "openai/gpt-4.1"}])))
    with pytest.raises(IntegrationError, match="not in the GitHub Models catalog"):
        _integration(_document(authentication=_TOKEN_AUTH)).check_connection()


def test_check_connection_reports_a_rejected_token_as_credentials(http):
    http(HttpResult(status=401, body="{}"))
    with pytest.raises(IntegrationCredentialError):
        _integration(_document(authentication=_TOKEN_AUTH)).check_connection()


def test_check_connection_without_a_token_is_a_credential_error(http, no_token_env):
    integration = CopilotIntegration(_document())
    integration.bind_credentials({})
    with pytest.raises(IntegrationCredentialError):
        integration.check_connection()
