#!/usr/bin/env python3
"""Tests for the `claude` review integration (docs/design/ai-output-review.md, "The review engine").

Offline: a fake `anthropic` module is injected (`sdk=`), with the same class names and error hierarchy, so these run
without the `ai` extra. The last test builds real SDK clients, without a request, where the extra is installed.
"""

import json
from types import ModuleType, SimpleNamespace

import pytest

from strata.integrations import registry
from strata.integrations.claude import ClaudeIntegration
from strata.integrations.errors import IntegrationCredentialError, IntegrationError, ReviewUnavailableError
from strata.integrations.review_types import ReviewRequest
from strata.models.integration_model import IntegrationModel

SCHEMA = {
    "type": "object",
    "properties": {"risk": {"type": "string"}, "summary": {"type": "string"}},
    "required": ["risk", "summary"],
    "additionalProperties": False,
}
ANSWER = {"risk": "high", "summary": "The database server is recreated."}


class _AnthropicError(Exception):
    pass


class _APIConnectionError(_AnthropicError):
    pass


class _APIStatusError(_AnthropicError):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class _Messages:
    def __init__(self, sdk: "_FakeSdk") -> None:
        self._sdk = sdk

    def create(self, **kwargs):
        self._sdk.created.append(kwargs)
        if self._sdk.error is not None:
            raise self._sdk.error
        return self._sdk.response

    def count_tokens(self, **kwargs):
        self._sdk.counted.append(kwargs)
        if self._sdk.error is not None:
            raise self._sdk.error
        return SimpleNamespace(input_tokens=8)


class _FakeSdk(ModuleType):
    """Stands in for the `anthropic` module: records the clients built and the calls made."""

    AnthropicError = _AnthropicError
    APIConnectionError = _APIConnectionError
    APIStatusError = _APIStatusError

    def __init__(self, response=None, error: Exception | None = None, client_error: Exception | None = None) -> None:
        super().__init__("anthropic")
        self.response = response if response is not None else _response(json.dumps(ANSWER))
        self.error = error
        self.client_error = client_error
        self.clients: list[tuple[str, dict]] = []
        self.created: list[dict] = []
        self.counted: list[dict] = []

    def _client(self, kind: str, options: dict):
        if self.client_error is not None:
            raise self.client_error
        self.clients.append((kind, options))
        return SimpleNamespace(messages=_Messages(self))

    def Anthropic(self, **options):  # noqa: N802 - the SDK's class name
        return self._client("api", options)

    def AnthropicFoundry(self, **options):  # noqa: N802 - the SDK's class name
        return self._client("foundry", options)


def _response(text: str | None, *, stop_reason: str = "end_turn", thinking: bool = False):
    content = [SimpleNamespace(type="thinking", thinking="")] if thinking else []
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        model="claude-haiku-5-5",
        usage=SimpleNamespace(input_tokens=1200, output_tokens=80),
    )


def _document(configuration=None, authentication=None) -> IntegrationModel:
    spec: dict = {
        "type": "claude",
        "capabilities": ["review"],
        "configuration": {"model": "claude-haiku-5-5"} if configuration is None else configuration,
    }
    if authentication is not None:
        spec["authentication"] = authentication
    return IntegrationModel.model_validate({"meta": {"name": "claude"}, "spec": spec})


def _integration(sdk: _FakeSdk, document: IntegrationModel | None = None, **credentials) -> ClaudeIntegration:
    integration = ClaudeIntegration(
        document or _document(), sdk=sdk, token_provider_factory=lambda method, client_id: lambda: "entra-token"
    )
    integration.bind_credentials(credentials)
    return integration


def _request() -> ReviewRequest:
    return ReviewRequest(system="You review plans.", content='{"changes": []}', schema=SCHEMA, max_output_tokens=900)


_API_KEY = {"method": "api_key", "api_key": {"api_key": "CLAUDE_API_KEY"}}

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_the_registry_builds_the_class_and_it_implements_review():
    integration = registry.get("claude", _document())

    assert isinstance(integration, ClaudeIntegration)
    assert integration.model == "claude-haiku-5-5" and integration.platform == "api"


@pytest.mark.parametrize(
    ("configuration", "fragment"),
    [
        ({}, "configuration.model is required"),
        ({"model": "claude-haiku-5-5", "temperature": 1}, "unknown configuration key(s) temperature"),
        ({"model": "claude-haiku-5-5", "platform": "bedrock"}, "configuration.platform must be one of api, foundry"),
        ({"model": "claude-haiku-5-5", "resource": "r1"}, "only used with platform: foundry"),
        ({"model": "claude-haiku-5-5", "effort": "huge"}, "configuration.effort must be one of"),
        ({"model": "claude-haiku-5-5", "max_retries": 11}, "configuration.max_retries must be an integer 0-10"),
        ({"model": "claude-haiku-5-5", "http_timeout": True}, "configuration.http_timeout must be an integer"),
    ],
)
def test_invalid_configuration_names_the_key(configuration, fragment):
    with pytest.raises(IntegrationError, match="integration_configuration_invalid") as raised:
        ClaudeIntegration(_document(configuration), sdk=_FakeSdk())
    assert fragment in str(raised.value)


def test_without_a_document_the_class_builds_and_a_review_says_what_is_missing():
    """The registry builds every type from the environment alone; the model then has no source."""
    integration = registry.get("claude")

    assert integration.model is None
    with pytest.raises(ReviewUnavailableError) as raised:
        integration.complete(_request())
    assert raised.value.reason == "not_configured"
    with pytest.raises(IntegrationError, match="configuration.model"):
        integration.check_connection()


def test_entra_id_is_only_for_foundry():
    with pytest.raises(IntegrationError, match="not supported with platform: api"):
        ClaudeIntegration(_document(authentication={"method": "managed_identity", "managed_identity": {}}))


def test_unused_api_key_fields_are_rejected():
    auth = {"method": "api_key", "api_key": {"api_key": "K", "header_name": "H"}}
    with pytest.raises(IntegrationError, match="header_name are not used by Claude"):
        ClaudeIntegration(_document(authentication=auth))


# ---------------------------------------------------------------------------
# complete()
# ---------------------------------------------------------------------------


def test_complete_sends_one_call_with_the_schema_and_parses_the_answer():
    sdk = _FakeSdk()
    answer = _integration(sdk).complete(_request())

    assert answer.data == ANSWER
    assert (answer.model, answer.input_tokens, answer.output_tokens) == ("claude-haiku-5-5", 1200, 80)
    (call,) = sdk.created
    assert call == {
        "model": "claude-haiku-5-5",
        "max_tokens": 900,
        "system": "You review plans.",
        "messages": [{"role": "user", "content": '{"changes": []}'}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }


def test_effort_is_passed_in_output_config():
    sdk = _FakeSdk()
    _integration(sdk, _document({"model": "claude-haiku-5-5", "effort": "low"})).complete(_request())

    assert sdk.created[0]["output_config"]["effort"] == "low"


def test_the_answer_is_the_text_block_after_any_thinking_block():
    sdk = _FakeSdk(response=_response(json.dumps(ANSWER), thinking=True))

    assert _integration(sdk).complete(_request()).data == ANSWER


def test_the_api_key_reference_reaches_the_client_and_the_timeouts_too():
    sdk = _FakeSdk()
    _integration(sdk, _document(authentication=_API_KEY), CLAUDE_API_KEY="sk-test").complete(_request())

    assert sdk.clients == [("api", {"api_key": "sk-test", "timeout": 120.0, "max_retries": 2})]


def test_without_authentication_the_sdk_reads_the_environment():
    sdk = _FakeSdk()
    _integration(sdk).complete(_request())

    assert "api_key" not in sdk.clients[0][1]


def test_an_unresolved_api_key_is_unavailable_for_credentials():
    with pytest.raises(ReviewUnavailableError) as raised:
        _integration(_FakeSdk(), _document(authentication=_API_KEY)).complete(_request())
    assert raised.value.reason == "credentials" and "CLAUDE_API_KEY" in str(raised.value)


def test_foundry_with_managed_identity_uses_an_entra_token_provider():
    sdk = _FakeSdk()
    document = _document(
        {"model": "claude-haiku-5-5", "platform": "foundry", "resource": "contoso-ai"},
        {"method": "managed_identity", "managed_identity": {}},
    )
    _integration(sdk, document).complete(_request())

    ((kind, options),) = sdk.clients
    assert kind == "foundry" and options["resource"] == "contoso-ai"
    assert options["azure_ad_token_provider"]() == "entra-token" and "api_key" not in options


def test_foundry_with_the_azure_cli_asks_the_factory_for_cli():
    asked: list[tuple[str, str | None]] = []
    document = _document({"model": "m", "platform": "foundry"}, {"method": "cli", "cli": {}})
    integration = ClaudeIntegration(
        document,
        sdk=_FakeSdk(),
        token_provider_factory=lambda method, client_id: asked.append((method, client_id)) or (lambda: "t"),
    )
    integration.bind_credentials({})
    integration.complete(_request())

    assert asked == [("cli", None)]


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (_response(None, stop_reason="refusal"), "refused"),
        (_response('{"risk": "hi', stop_reason="max_tokens"), "truncated"),
        (_response("{}", stop_reason="model_context_window_exceeded"), "truncated"),
        (_response("not json"), "invalid_answer"),
        (_response('["a list"]'), "invalid_answer"),
        (_response(None), "invalid_answer"),
    ],
)
def test_an_unusable_answer_is_unavailable_with_its_reason(response, reason):
    with pytest.raises(ReviewUnavailableError) as raised:
        _integration(_FakeSdk(response=response)).complete(_request())
    assert raised.value.reason == reason


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (_APIStatusError("invalid x-api-key", 401), "credentials"),
        (_APIStatusError("forbidden", 403), "credentials"),
        (_APIStatusError("rate limited", 429), "rate_limited"),
        (_APIStatusError("overloaded", 529), "unreachable"),
        (_APIStatusError("bad request", 400), "api_error"),
        (_APIConnectionError("connection reset"), "unreachable"),
    ],
)
def test_sdk_errors_are_classified(error, reason):
    with pytest.raises(ReviewUnavailableError) as raised:
        _integration(_FakeSdk(error=error)).complete(_request())
    assert raised.value.reason == reason


def test_no_credential_found_by_the_sdk_is_unavailable_for_credentials():
    sdk = _FakeSdk(client_error=_AnthropicError("Missing credentials"))
    with pytest.raises(ReviewUnavailableError) as raised:
        _integration(sdk).complete(_request())
    assert raised.value.reason == "credentials"


def test_an_entra_failure_is_unavailable_for_credentials():
    from azure.core.exceptions import ClientAuthenticationError

    sdk = _FakeSdk(error=ClientAuthenticationError("no managed identity endpoint"))
    with pytest.raises(ReviewUnavailableError) as raised:
        _integration(sdk).complete(_request())
    assert raised.value.reason == "credentials"


def test_a_programming_error_is_not_hidden_as_unavailable():
    with pytest.raises(TypeError):
        _integration(_FakeSdk(error=TypeError("bug"))).complete(_request())


def test_without_the_sdk_installed_the_review_is_unavailable(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def _import(name, *args, **kwargs):
        if name == "anthropic":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _import)
    with pytest.raises(ReviewUnavailableError) as raised:
        ClaudeIntegration(_document()).complete(_request())
    assert raised.value.reason == "not_installed" and "xyz-strata[ai]" in str(raised.value)


# ---------------------------------------------------------------------------
# check_connection()
# ---------------------------------------------------------------------------


def test_check_connection_counts_tokens_and_reports_the_platform():
    sdk = _FakeSdk()
    lines = _integration(sdk).check_connection()

    assert lines == [
        "review: the Claude API accepted the credentials; model claude-haiku-5-5 counted a test message (8 tokens)"
    ]
    assert sdk.counted[0]["model"] == "claude-haiku-5-5" and not sdk.created


def test_check_connection_reports_rejected_credentials_as_such():
    with pytest.raises(IntegrationCredentialError):
        _integration(_FakeSdk(error=_APIStatusError("invalid x-api-key", 401))).check_connection()


def test_check_connection_reports_an_unknown_model_as_an_integration_error():
    with pytest.raises(IntegrationError) as raised:
        _integration(_FakeSdk(error=_APIStatusError("model: not found", 404))).check_connection()
    assert not isinstance(raised.value, IntegrationCredentialError)


# ---------------------------------------------------------------------------
# The real SDK, where the `ai` extra is installed
# ---------------------------------------------------------------------------


def test_the_real_sdk_accepts_the_client_options_strata_passes():
    """Builds both clients with strata's options and no request: catches an SDK signature change."""
    pytest.importorskip("anthropic")
    api = ClaudeIntegration(_document(authentication=_API_KEY))
    api.bind_credentials({"CLAUDE_API_KEY": "sk-test-not-a-key"})
    foundry = ClaudeIntegration(
        _document({"model": "m", "platform": "foundry", "resource": "contoso-ai"}, {"method": "cli", "cli": {}}),
        token_provider_factory=lambda method, client_id: lambda: "entra-token",
    )
    foundry.bind_credentials({})

    assert api._client().__class__.__name__ == "Anthropic"
    assert foundry._client().__class__.__name__ == "AnthropicFoundry"
