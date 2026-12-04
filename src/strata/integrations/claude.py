#!/usr/bin/env python3
"""Claude as a `review` integration (docs/design/ai-output-review.md, "The integrations").

One Messages API call per review, through the Anthropic SDK (`pip install xyz-strata[ai]`), imported only when a
review or a connection check actually runs. Two platforms:

- `api`: the Claude API. Credentials: an `api_key` key reference, or without an `authentication` block whatever the
  SDK finds in the environment (`ANTHROPIC_API_KEY`, or Workload Identity Federation's `ANTHROPIC_FEDERATION_RULE_ID`,
  `ANTHROPIC_ORGANIZATION_ID` and `ANTHROPIC_IDENTITY_TOKEN_FILE`).
- `foundry`: Claude on Microsoft Foundry (`AnthropicFoundry`). Credentials: an `api_key` key reference, Entra ID
  through `managed_identity` or `cli` (`azure-identity`, scope `https://ai.azure.com/.default`), or without an
  `authentication` block the SDK's `ANTHROPIC_FOUNDRY_API_KEY`.

Where the calls go: `configuration.base_url` on either platform (a gateway, a private endpoint), or on Foundry
`configuration.resource`, never both. Both win over the SDK's environment variables (`ANTHROPIC_BASE_URL`;
`ANTHROPIC_FOUNDRY_RESOURCE`, `ANTHROPIC_FOUNDRY_BASE_URL`), which apply only when the document sets neither. The URL
used is the `endpoint`, in `strata integration check` and the review's log event.

The answer is held to the request's schema with structured outputs (`output_config.format`); strata validates it
again anyway. A refusal or a cut-off answer is a `ReviewUnavailableError`, never a review.
"""

import re
from collections.abc import Callable
from types import ModuleType
from typing import Any, ClassVar
from urllib.parse import urlsplit, urlunsplit

from strata.integrations.errors import IntegrationCredentialError, IntegrationError, ReviewUnavailableError
from strata.integrations.model_review import COMMON_CONFIGURATION_KEYS, ModelReviewIntegration, parse_answer_object
from strata.integrations.review_settings import ReviewSettings
from strata.integrations.review_types import ReviewAnswer, ReviewRequest
from strata.models.integration_model import Capability, IntegrationModel

_PLATFORMS = ("api", "foundry")
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: Authentication methods per platform. Entra ID (`managed_identity`, `cli`) only reaches Foundry.
_METHODS: dict[str, tuple[str, ...]] = {"api": ("api_key",), "foundry": ("api_key", "managed_identity", "cli")}
#: `api_key` fields Claude has no use for; set, they would be silently ignored, so they are rejected.
_UNUSED_API_KEY_FIELDS = ("api_secret", "endpoint", "header_name")
#: The Entra ID scope for Claude on Foundry, as the SDK's own Foundry guide gives it.
_FOUNDRY_SCOPE = "https://ai.azure.com/.default"
_INSTALL_HINT = "the Anthropic SDK is not installed: pip install 'xyz-strata[ai]'"
#: `stop_reason` values that mean the answer is incomplete.
_CUT_OFF = ("max_tokens", "model_context_window_exceeded")
#: A Foundry resource's name, and its URL as the SDK builds it from the name (`anthropic/lib/foundry.py`).
_RESOURCE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
_FOUNDRY_URL = "https://{resource}.services.ai.azure.com/anthropic/"
#: What `configuration.base_url` may not hold: whitespace and control characters.
_UNSAFE_URL_CHARACTERS = re.compile(r"[\s\x00-\x1f\x7f]")
#: A host name (letters, digits, hyphens, dots, underscores) or an IP address (IPv6 without its brackets).
_HOST = re.compile(r"^(?:[A-Za-z0-9_.-]+|[0-9A-Fa-f:.]+)$")


def _base_url(settings: ReviewSettings) -> str | None:
    """`configuration.base_url`: an `https` URL with a valid host and port, and no user information, query or
    fragment. The key or token goes to it, so a plain `http` URL is refused."""
    value = settings.optional_text("base_url")
    if value is None:
        return None
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        settings.invalid("configuration.base_url must be an https:// URL with a host")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        settings.invalid("configuration.base_url must not hold user information, a query or a fragment")
    try:
        parts.port  # noqa: B018 - raises ValueError for a port that is not a number in range
    except ValueError:
        settings.invalid("configuration.base_url has an invalid port")
    if _UNSAFE_URL_CHARACTERS.search(value) or not _HOST.match(parts.hostname):
        settings.invalid("configuration.base_url is not a valid URL: check the host for invalid characters")
    return value


def _public_url(url: str) -> str:
    """`url` with only its scheme, host, port and path, for a log line or a message: one set through the SDK's
    environment variables may hold user information, or a key in its query."""
    parts = urlsplit(url)
    netloc = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _is_invalid_url(error: Exception) -> bool:
    """httpx's `InvalidURL`: the SDK could not parse the URL it was given or found in the environment."""
    try:
        from httpx import InvalidURL  # noqa: PLC0415 - httpx comes with the optional Anthropic SDK
    except ImportError:
        return False
    return isinstance(error, InvalidURL)


class ClaudeIntegration(ModelReviewIntegration):
    """Claude, through the Claude API or Microsoft Foundry, behind strata's provider-neutral `review` capability."""

    TYPE: ClassVar[str] = "claude"
    CAPABILITIES: ClassVar[frozenset[str]] = frozenset({Capability.REVIEW})
    TRANSPORTS: ClassVar[frozenset[str]] = frozenset({"sdk"})
    COMMAND: ClassVar[str | None] = None
    CONFIGURATION_KEYS: ClassVar[frozenset[str]] = COMMON_CONFIGURATION_KEYS | {
        "platform",
        "resource",
        "base_url",
        "effort",
    }

    def __init__(
        self,
        config: IntegrationModel | None = None,
        *,
        sdk: ModuleType | None = None,
        token_provider_factory: Callable[[str, str | None], Callable[[], str]] | None = None,
    ) -> None:
        """
        Args:
            config: The Integration document. Required in practice: `configuration.model` has no default.
            sdk: Injected for tests in place of the `anthropic` module; the registry passes only `config`.
            token_provider_factory: Injected for tests: `(method, client_id) -> token provider` for Entra ID.

        Raises:
            IntegrationError: `integration_configuration_invalid` - an unknown or invalid configuration key, a
                missing model, or an authentication method or field the platform cannot use.
        """
        super().__init__(config)
        self._sdk_module = sdk
        self._token_provider_factory = token_provider_factory or _entra_token_provider
        settings = self._settings
        self._platform = settings.choice("platform", _PLATFORMS, default="api") or "api"
        self._resource = settings.optional_text("resource")
        if self._resource is not None and self._platform != "foundry":
            settings.invalid("configuration.resource is only used with platform: foundry")
        if self._resource is not None and not _RESOURCE.match(self._resource):
            settings.invalid("configuration.resource must be a Foundry resource name: letters, digits and hyphens")
        self._base_url = _base_url(settings)
        if self._base_url is not None and self._resource is not None:
            settings.invalid("configuration.base_url and configuration.resource are mutually exclusive: use one")
        self._endpoint: str | None = None
        self._effort = settings.choice("effort", _EFFORTS, default=None)
        self._validate_authentication(settings)

    def _validate_authentication(self, settings: ReviewSettings) -> None:
        auth = self.config.spec.authentication if self.config is not None else None
        if auth is None:
            return
        allowed = _METHODS[self._platform]
        if auth.method not in allowed:
            settings.invalid(
                f"authentication method '{auth.method}' is not supported with platform: {self._platform} "
                f"(use {' or '.join(allowed)})"
            )
        if auth.method == "api_key" and auth.api_key is not None:
            unused = [name for name in _UNUSED_API_KEY_FIELDS if getattr(auth.api_key, name) is not None]
            if unused:
                settings.invalid(f"authentication.api_key field(s) {', '.join(unused)} are not used by Claude")

    @property
    def platform(self) -> str:
        """`api` or `foundry`."""
        return self._platform

    @property
    def endpoint(self) -> str | None:
        """The URL the SDK client calls, as the SDK resolved it (`configuration.base_url` or `resource`, else its own
        environment variables), without any user information; `None` until the client is built."""
        return self._endpoint

    # ------------------------------------------------------------------
    # The client
    # ------------------------------------------------------------------

    def _sdk(self) -> ModuleType:
        if self._sdk_module is None:
            try:
                import anthropic  # noqa: PLC0415 - the `ai` extra: imported only when a review runs
            except ImportError:
                raise ReviewUnavailableError("not_installed", f"{self.name}: {_INSTALL_HINT}") from None
            self._sdk_module = anthropic
        return self._sdk_module

    def _api_key(self) -> str | None:
        auth = self.config.spec.authentication if self.config is not None else None
        if auth is None or auth.method != "api_key" or auth.api_key is None:
            return None
        value = self._credentials.get(auth.api_key.api_key)
        if not value:
            raise ReviewUnavailableError(
                "credentials", f"{self.name}: the API key '{auth.api_key.api_key}' was not resolved"
            )
        return value

    def _client(self) -> Any:
        """Build the SDK client for the platform; any failure is `ReviewUnavailableError`."""
        sdk = self._sdk()
        options: dict[str, Any] = {"timeout": float(self._http_timeout), "max_retries": self._max_retries}
        api_key = self._api_key()
        if api_key is not None:
            options["api_key"] = api_key
        auth = self.config.spec.authentication if self.config is not None else None
        # The document's URL is passed as `base_url`, which wins over the SDK's environment variables. A resource is
        # passed as its URL too: given as `resource`, the SDK would also read `ANTHROPIC_FOUNDRY_BASE_URL` and refuse
        # the pair.
        if self._base_url is not None:
            options["base_url"] = self._base_url
        elif self._resource is not None:
            options["base_url"] = _FOUNDRY_URL.format(resource=self._resource)
        try:
            if self._platform == "api":
                client = sdk.Anthropic(**options)
            else:
                if auth is not None and auth.method in ("managed_identity", "cli"):
                    client_id = None
                    if auth.method == "managed_identity" and auth.managed_identity is not None:
                        reference = auth.managed_identity.client_id
                        client_id = self._credentials.get(reference) if reference else None
                    options["azure_ad_token_provider"] = self._token_provider_factory(auth.method, client_id)
                client = sdk.AnthropicFoundry(**options)
        except ReviewUnavailableError:
            raise
        except ValueError as error:
            # The SDK's own check of what it was given or found in the environment: no resource or URL, or both.
            raise ReviewUnavailableError("not_configured", f"{self.name}: {error}") from None
        except Exception as error:
            if _is_invalid_url(error):  # a malformed URL from the SDK's environment variables
                raise ReviewUnavailableError("not_configured", f"{self.name}: invalid URL: {error}") from None
            raise self._unavailable(error) from None
        self._endpoint = _public_url(str(getattr(client, "base_url", "") or "")) or None
        return client

    def _unavailable(self, error: Exception) -> ReviewUnavailableError:
        """Classify an SDK or Entra ID failure. The SDK's own message is kept; it never holds the request."""
        reason = _classify(self._sdk_module, error)
        if reason is None:
            raise error  # a programming error, not an outage: let it surface
        return ReviewUnavailableError(reason, f"{self.name}: {error}")

    # ------------------------------------------------------------------
    # review
    # ------------------------------------------------------------------

    def complete(self, request: ReviewRequest) -> ReviewAnswer:
        """One Messages API call; the answer is the first text block, parsed as JSON."""
        model = self._required_model()
        client = self._client()
        output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": dict(request.schema)}}
        if self._effort is not None:
            output_config["effort"] = self._effort
        try:
            response = client.messages.create(
                model=model,
                max_tokens=request.max_output_tokens,
                system=request.system,
                messages=[{"role": "user", "content": request.content}],
                output_config=output_config,
            )
        except Exception as error:
            raise self._unavailable(error) from None

        stop_reason = getattr(response, "stop_reason", None)
        if stop_reason == "refusal":
            raise ReviewUnavailableError("refused", f"{self.name}: the model declined to review this input")
        if stop_reason in _CUT_OFF:
            raise ReviewUnavailableError(
                "truncated", f"{self.name}: the answer was cut off ({stop_reason}); raise the output limit"
            )
        text = next(
            (block.text for block in getattr(response, "content", []) if getattr(block, "type", None) == "text"),
            None,
        )
        data = parse_answer_object(text)
        if data is None:
            raise ReviewUnavailableError("invalid_answer", f"{self.name}: the answer is not a JSON object")
        usage = getattr(response, "usage", None)
        return ReviewAnswer(
            data=data,
            model=str(getattr(response, "model", None) or model),
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        )

    # ------------------------------------------------------------------
    # strata integration check
    # ------------------------------------------------------------------

    def check_connection(self) -> list[str]:
        """Count the tokens of a one-word message: proves the credentials and the model, writes nothing.

        Token counting, not the Models API: the Models API is not served on Foundry.
        """
        try:
            model = self._required_model()
            client = self._client()
            counted = client.messages.count_tokens(model=model, messages=[{"role": "user", "content": "ping"}])
        except ReviewUnavailableError as error:
            raise _check_error(error) from None
        except Exception as error:
            raise _check_error(self._unavailable(error)) from None
        where = "the Claude API" if self._platform == "api" else "Microsoft Foundry"
        if self._endpoint:
            where += f" at {self._endpoint}"
        tokens = int(getattr(counted, "input_tokens", 0) or 0)
        return [f"review: {where} accepted the credentials; model {model} counted a test message ({tokens} tokens)"]


def _classify(sdk: ModuleType | None, error: Exception) -> str | None:
    """The `ReviewUnavailableError.reason` for an SDK or Entra ID failure, or None when it is neither."""
    if _is_entra_failure(error):
        return "credentials"
    if sdk is None:
        return None
    status_error = getattr(sdk, "APIStatusError", None)
    connection_error = getattr(sdk, "APIConnectionError", None)
    base_error = getattr(sdk, "AnthropicError", None)
    if status_error is not None and isinstance(error, status_error):
        status = int(getattr(error, "status_code", 0) or 0)
        if status in (401, 403):
            return "credentials"
        if status == 429:
            return "rate_limited"
        if status >= 500:
            return "unreachable"
        return "api_error"
    if connection_error is not None and isinstance(error, connection_error):
        return "unreachable"
    if base_error is not None and isinstance(error, base_error):
        return "credentials"  # raised before any request: no credential found where the SDK looks
    return None


def _is_entra_failure(error: Exception) -> bool:
    try:
        from azure.core.exceptions import ClientAuthenticationError  # noqa: PLC0415
    except ImportError:  # pragma: no cover - azure-identity is a core dependency
        return False
    return isinstance(error, ClientAuthenticationError)


def _check_error(error: ReviewUnavailableError) -> IntegrationError:
    """`check_connection()`'s contract: rejected credentials are `IntegrationCredentialError`."""
    if error.reason == "credentials":
        return IntegrationCredentialError(str(error))
    return IntegrationError(str(error))


def _entra_token_provider(method: str, client_id: str | None) -> Callable[[], str]:
    """A bearer-token provider for Foundry: the Azure CLI's login for `cli`, else `DefaultAzureCredential`."""
    from azure.identity import AzureCliCredential, DefaultAzureCredential, get_bearer_token_provider  # noqa: PLC0415

    credential: Any
    if method == "cli":
        credential = AzureCliCredential()
    else:
        credential = DefaultAzureCredential(managed_identity_client_id=client_id)
    return get_bearer_token_provider(credential, _FOUNDRY_SCOPE)
