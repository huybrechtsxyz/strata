#!/usr/bin/env python3
"""GitHub Copilot's models as a `review` integration (docs/design/ai-output-review.md).

Two platforms, chosen by `configuration.platform` (docs/work/copilot-cli-review.md C1), never by what is on PATH:

- `models` (the default): GitHub Models, a plain HTTP call with no extra package. The request and response shapes
  follow GitHub's own `gh-models` CLI (`internal/azuremodels`): `POST https://models.github.ai/inference/chat/completions`,
  or `/orgs/<organization>/inference/chat/completions` to bill an organization, with a bearer token and an
  OpenAI-style chat completion body; the catalog is `GET https://models.github.ai/catalog/models`. Credentials: a
  `token` key reference, or without an `authentication` block `GITHUB_TOKEN` (in GitHub Actions, the job's own
  token), then `GH_TOKEN`. The answer is asked for with `response_format: json_schema`; strata validates it again
  anyway, since not every model honours the format.
- `cli`: the GitHub Copilot CLI, signed in to `configuration.host` (`github.com`, or a GHE.com tenant with data
  residency, where GitHub Models is not offered). Credentials: a `token` key reference, or without an
  `authentication` block `COPILOT_GITHUB_TOKEN`, else the CLI's own `copilot login`; never `GITHUB_TOKEN` or
  `GH_TOKEN` (C4). One run of the native CLI binary per review, in a fresh working directory, with the request on
  stdin, no tool available and an allow-listed environment; `copilot_cli.py` holds the rules
  (docs/work/copilot-cli-review.md, C6-C10, C15).
"""

import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, ClassVar

from strata.integrations import copilot_cli
from strata.integrations.base import ReadinessProblem
from strata.integrations.errors import IntegrationCredentialError, IntegrationError, ReviewUnavailableError
from strata.integrations.model_review import COMMON_CONFIGURATION_KEYS, ModelReviewIntegration, parse_answer_object
from strata.integrations.review_types import ReviewAnswer, ReviewRequest
from strata.models.integration_model import Capability, IntegrationModel, IntegrationSpecModel
from strata.utils.transport import (
    EXECUTABLE_NOT_FOUND,
    NO_RESPONSE,
    CommandResult,
    HttpResult,
    http_request,
    run_command,
)

_ROOT = "https://models.github.ai"
_INFERENCE_PATH = "inference/chat/completions"
_CATALOG_URL = f"{_ROOT}/catalog/models"
_TOKEN_ENV_VARS = ("GITHUB_TOKEN", "GH_TOKEN")
#: The name the answer's schema is given in `response_format`; the API requires one.
_SCHEMA_NAME = "strata_review"
_MAX_RETRY_AFTER = 60
_BODY_PREVIEW = 200
_ORGANIZATION_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")

#: `configuration.platform`, and the transport each one is reached over (C1).
_PLATFORMS = ("models", "cli")
_PLATFORM_TRANSPORT = {"models": "http", "cli": "cli"}
#: The CLI's host when `configuration.host` is left out (C3).
_DEFAULT_HOST = "github.com"
#: A host name only: dot-separated labels of letters, digits and inner hyphens; no scheme, port, path or user (C3).
_HOST = re.compile(
    r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)
#: On `cli` the model is a command-line argument, so only these characters (C5).
_CLI_MODEL = re.compile(r"[A-Za-z0-9._:-]+")
#: Without an `authentication` block, `cli` reads only this variable; `GITHUB_TOKEN` and `GH_TOKEN` are never
#: forwarded, since in GitHub Actions they hold the job's token, which has no Copilot entitlement (C4).
_CLI_TOKEN_ENV_VAR = "COPILOT_GITHUB_TOKEN"
#: A classic personal access token, which the Copilot CLI does not accept (C4).
_CLASSIC_PAT_PREFIX = "ghp_"
_CLASSIC_PAT_MESSAGE = (
    "a classic personal access token (ghp_) is not accepted by the Copilot CLI: use a fine-grained token with the "
    "Copilot Requests permission, or sign in with `copilot login`"
)
#: The CLI's working directory; `COPILOT_HOME` is a subdirectory of it when strata passes the token (C8).
_WORKDIR_PREFIX = "strata-review-"
#: A readiness problem: the CLI on this machine is older than `copilot_cli.MINIMUM_VERSION` (C12).
COPILOT_CLI_TOO_OLD = "copilot_cli_too_old"
#: `strata integration check`'s one request (C13): constant, so it holds nothing of the user's.
_CHECK_REQUEST = ReviewRequest(
    system='You check a connection. Answer with the JSON object {"ok": true} and nothing else.',
    content="ok",
    schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
    max_output_tokens=16,
)
_COPILOT_HOME = ".copilot-home"


class CopilotIntegration(ModelReviewIntegration):
    """GitHub Copilot's models, through GitHub Models or the Copilot CLI, behind strata's `review` capability."""

    TYPE: ClassVar[str] = "copilot"
    CAPABILITIES: ClassVar[frozenset[str]] = frozenset({Capability.REVIEW})
    TRANSPORTS: ClassVar[frozenset[str]] = frozenset({"http", "cli"})
    COMMAND: ClassVar[str | None] = "copilot"
    CONFIGURATION_KEYS: ClassVar[frozenset[str]] = COMMON_CONFIGURATION_KEYS | {"platform", "organization", "host"}
    #: On `cli`, readiness reads the version even without `spec.version`, for strata's own minimum (C12).
    READ_VERSION: ClassVar[bool] = True

    def __init__(
        self,
        config: IntegrationModel | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        runner: Callable[..., CommandResult] = run_command,
    ) -> None:
        """
        Args:
            config: The Integration document. Required in practice: `configuration.model` has no default.
            sleep: Injected for tests; the registry passes only `config`.
            runner: Injected for tests in place of `run_command()`, for `platform: cli`.

        Raises:
            IntegrationError: `integration_configuration_invalid` - an unknown or invalid configuration key, a key
                the platform does not use, a missing model, a `spec.transport` that contradicts the platform, or an
                authentication method or field the platform cannot use.
        """
        super().__init__(config)
        self._sleep = sleep
        self._runner = runner
        self._version: str | None = None
        settings = self._settings
        configuration = (config.spec.configuration or {}) if config is not None else {}
        self._platform = settings.choice("platform", _PLATFORMS, default="models") or "models"
        self._organization = settings.optional_text("organization")
        self._host = settings.optional_text("host")
        if self._platform == "models":
            if self._host is not None:
                settings.invalid("configuration.host is only used with platform: cli")
            if self._organization is not None and not set(self._organization) <= _ORGANIZATION_CHARACTERS:
                settings.invalid("configuration.organization must be a GitHub organization name")
        else:
            if self._organization is not None:
                settings.invalid("configuration.organization is only used with platform: models")
            if "max_retries" in configuration:
                settings.invalid(
                    "configuration.max_retries is not used with platform: cli: the CLI retries its own requests"
                )
            if self._host is not None and not _HOST.fullmatch(self._host):
                settings.invalid(
                    "configuration.host must be a host name only, such as contoso.ghe.com: no scheme, port or path"
                )
            if self._model is not None and not _CLI_MODEL.fullmatch(self._model):
                settings.invalid(
                    "configuration.model must be a Copilot model id (letters, digits, '.', '_', ':' and '-')"
                )
        configured_transport = config.spec.transport if config is not None else None
        expected_transport = _PLATFORM_TRANSPORT[self._platform]
        if configured_transport is not None and configured_transport != expected_transport:
            settings.invalid(
                f"spec.transport '{configured_transport}' contradicts platform: {self._platform}, which is reached "
                f"over {expected_transport}; leave spec.transport out"
            )
        auth = config.spec.authentication if config is not None else None
        if auth is not None:
            if auth.method != "token":
                settings.invalid(f"authentication method '{auth.method}' is not supported (use token)")
            if auth.token is not None and auth.token.username is not None:
                settings.invalid("authentication.token.username is not used by GitHub Copilot")

    @classmethod
    def document_transports(cls, spec: IntegrationSpecModel) -> frozenset[str]:
        """The platform's one transport (C1), so `strata validate` treats a `models` document as networked."""
        platform = (spec.configuration or {}).get("platform", "models")
        transport = _PLATFORM_TRANSPORT.get(platform) if isinstance(platform, str) else None
        return frozenset({transport}) if transport is not None else cls.TRANSPORTS

    @property
    def platform(self) -> str:
        """`models` or `cli`."""
        return self._platform

    @property
    def host(self) -> str | None:
        """The host the Copilot CLI signs in to (`github.com` unless `configuration.host` names one); `None` on
        `models`, which is a github.com service."""
        if self._platform != "cli":
            return None
        return (self._host or _DEFAULT_HOST).lower()

    @property
    def transport(self) -> str:
        """The platform's transport, never chosen by what is on PATH: installing the Copilot CLI must not move a
        `models` document's reviews to another service, billing and data path (C1, D7)."""
        return _PLATFORM_TRANSPORT[self._platform]

    @property
    def endpoint(self) -> str:
        """On `models`, GitHub Models' inference URL; the organization's when `configuration.organization` bills one.
        No setting moves it: GitHub Models is a github.com service. A proxy comes from `HTTPS_PROXY`, as for every
        request. On `cli`, `https://<host>`, where the CLI signs in; the inference URL behind it is the CLI's own."""
        if self._platform == "cli":
            return f"https://{self.host}"
        path = f"orgs/{self._organization}/{_INFERENCE_PATH}" if self._organization else _INFERENCE_PATH
        return f"{_ROOT}/{path}"

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _referenced_token(self) -> str | None:
        """The `token` key reference's value; None without an `authentication` block.

        Raises:
            ReviewUnavailableError: `credentials` - the reference was not resolved.
        """
        auth = self.config.spec.authentication if self.config is not None else None
        if auth is None or auth.token is None:
            return None
        value = self._credentials.get(auth.token.token)
        if not value:
            raise ReviewUnavailableError("credentials", f"{self.name}: the token '{auth.token.token}' was not resolved")
        return value

    def _token(self) -> str:
        """GitHub Models' bearer token; `ReviewUnavailableError("credentials")` when there is none."""
        value = self._referenced_token()
        if value is not None:
            return value
        for name in _TOKEN_ENV_VARS:
            value = os.environ.get(name)
            if value:
                return value
        raise ReviewUnavailableError(
            "credentials", f"{self.name}: no token: set an authentication block, or GITHUB_TOKEN or GH_TOKEN"
        )

    def _cli_token(self) -> str | None:
        """The token the Copilot CLI is given as `COPILOT_GITHUB_TOKEN`: the key reference's, else that variable's
        own; None leaves the CLI to its own `copilot login`. `GITHUB_TOKEN` and `GH_TOKEN` are never read (C4).

        Raises:
            ReviewUnavailableError: `credentials` - the reference was not resolved, or the token is a classic
                personal access token, which the CLI would reject with a bare 401.
        """
        value = self._referenced_token()
        if value is None:
            value = os.environ.get(_CLI_TOKEN_ENV_VAR) or None
        if value is not None and value.startswith(_CLASSIC_PAT_PREFIX):
            raise ReviewUnavailableError("credentials", f"{self.name}: {_CLASSIC_PAT_MESSAGE}")
        return value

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
    # platform: cli - the binary (C9)
    # ------------------------------------------------------------------

    def _cli_executable(self) -> str:
        """The native CLI binary, or `spec.command`'s.

        Raises:
            ReviewUnavailableError: `not_installed`, naming where strata looked.
        """
        command = self.config.spec.command if self.config is not None else None
        try:
            return copilot_cli.find_executable(command)
        except copilot_cli.ExecutableNotFoundError as error:
            raise ReviewUnavailableError("not_installed", f"{self.name}: {error}") from None

    @property
    def command(self) -> str | None:
        """On `cli`, the binary strata runs: the native one behind an npm launcher, so `integration list` names it and
        the version is read from it. `copilot` (or `spec.command`) when none is found; `is_available()` says so."""
        if self._platform == "cli":
            try:
                return self._cli_executable()
            except ReviewUnavailableError:
                pass
        return super().command

    def is_available(self) -> bool:
        """On `cli`, whether a usable binary was found: a launcher whose native binary is missing is not one."""
        if self._platform != "cli":
            return super().is_available()
        try:
            self._cli_executable()
        except ReviewUnavailableError:
            return False
        return True

    # ------------------------------------------------------------------
    # platform: cli - the version (C12)
    # ------------------------------------------------------------------

    def get_version(self) -> str | None:
        """On `cli`, `copilot --version` of the binary strata runs, in the same allow-listed environment as a review;
        read once per instance. `None` on `models`, or when it cannot be read."""
        if self._platform != "cli":
            return None
        if self._version is None:
            try:
                executable = self._cli_executable()
            except ReviewUnavailableError:
                return None
            result = self._runner(
                [executable, *self.VERSION_ARGS],
                cwd=None,
                env=copilot_cli.child_environment(os.environ, host=self.host or "", token=None, home=None),
                timeout=10,
                input=None,
                inherit_env=False,
            )
            if result.returncode != 0 or result.timed_out:
                return None
            self._version = self.parse_version(result.stdout) or None
        return self._version

    def parse_version(self, raw: str) -> str:
        """`1.0.77` from `GitHub Copilot CLI 1.0.77.` and the update notice on the next line."""
        return copilot_cli.parse_version(raw)

    def version_problems(self, installed: str) -> list[ReadinessProblem]:
        """A CLI older than the one strata's flags and event reading were verified on; `spec.version` is checked
        apart, like any tool's."""
        if self._platform != "cli" or not copilot_cli.below_minimum(installed):
            return []
        return [ReadinessProblem(COPILOT_CLI_TOO_OLD, self._too_old(installed))]

    def _too_old(self, installed: str) -> str:
        return (
            f"{self.name}: Copilot CLI {installed} is older than {copilot_cli.MINIMUM_VERSION}, the oldest strata "
            "runs; update it (npm install -g @github/copilot)"
        )

    @property
    def provider_version(self) -> str | None:
        """On `cli`, the CLI's version as read for the last review; `None` on `models`."""
        return self._version

    def _checked_version(self) -> str:
        """The CLI's version, at strata's minimum or newer.

        Raises:
            ReviewUnavailableError: `not_installed` - the version cannot be read, or is older than the minimum.
        """
        installed = self.get_version()
        if installed is None:
            raise ReviewUnavailableError(
                "not_installed", f"{self.name}: the Copilot CLI's version could not be read (copilot --version)"
            )
        if copilot_cli.below_minimum(installed):
            raise ReviewUnavailableError("not_installed", self._too_old(installed))
        return installed

    # ------------------------------------------------------------------
    # platform: cli - one run (C6-C10, C15)
    # ------------------------------------------------------------------

    def _complete_cli(self, request: ReviewRequest, model: str) -> ReviewAnswer:
        """Run the CLI once with the request on stdin, in a working directory removed afterwards."""
        token = self._cli_token()
        executable = self._cli_executable()
        self._checked_version()
        with tempfile.TemporaryDirectory(prefix=_WORKDIR_PREFIX, ignore_cleanup_errors=True) as directory:
            work = Path(directory)
            # With the token strata passes, the CLI's settings and session state stay in the working directory. On
            # the CLI's own sign-in, `~/.copilot` is left alone until Phase 0's Q6 says an isolated home finds it.
            home = work / _COPILOT_HOME if token is not None else None
            env = copilot_cli.child_environment(os.environ, host=self.host or "", token=token, home=home)
            result = self._runner(
                [executable, *copilot_cli.command_line(model, with_token=token is not None)],
                cwd=work,
                env=env,
                timeout=self._http_timeout,
                input=copilot_cli.request_text(request),
                inherit_env=False,
            )
        return self._cli_answer(result, model, token)

    def _cli_answer(self, result: CommandResult, model: str, token: str | None) -> ReviewAnswer:
        """The answer of one run, or the reason there is none. No message quotes the request or a tool's arguments."""

        def unavailable(reason: str, detail: str) -> ReviewUnavailableError:
            text = f"{self.name}: {detail}"
            return ReviewUnavailableError(reason, text.replace(token, "***") if token else text)

        if result.timed_out:
            raise unavailable("unreachable", f"the Copilot CLI did not finish within {self._http_timeout}s")
        if result.returncode == EXECUTABLE_NOT_FOUND and not result.stdout:
            raise unavailable("not_installed", f"the Copilot CLI could not be started: {result.stderr[:200]}")
        events = copilot_cli.read_events(result.stdout)
        if events.tool_calls:
            names = ", ".join(sorted(set(events.tool_calls)))
            raise unavailable("invalid_answer", f"the Copilot CLI run used a tool ({names}); the answer is discarded")
        if events.session_error is not None:
            error_type, message = events.session_error
            detail = f"the Copilot CLI reported {error_type}"
            raise unavailable(
                copilot_cli.session_error_reason(error_type),
                f"{detail}: {copilot_cli.preview(message)}" if message else detail,
            )
        if result.returncode != 0:
            reason, line = copilot_cli.classify_failure(result.stderr)
            raise unavailable(reason, f"the Copilot CLI failed (exit {result.returncode}): {line}")
        if events.answer is None:
            reason, line = copilot_cli.classify_failure(result.stderr)
            if not line:
                raise unavailable("api_error", "the Copilot CLI gave no answer")
            raise unavailable(reason, f"the Copilot CLI gave no answer: {line}")
        data = parse_answer_object(events.answer)
        if data is None:
            raise unavailable("invalid_answer", "the answer is not one JSON object and nothing else")
        return ReviewAnswer(
            data=data,
            model=events.model or model,
            input_tokens=events.input_tokens,
            output_tokens=events.output_tokens,
            usage=events.usage,
        )

    def _check_cli(self) -> list[str]:
        """The binary, its version, the host and the sign-in. The CLI has no sign-in check that costs nothing (Q4), so
        one constant request proves the token, the Copilot entitlement and the model, and the result says it used a
        premium request.

        Raises:
            IntegrationCredentialError: No usable token, or the CLI's sign-in was refused.
            IntegrationError: The binary is missing or too old, or the request failed otherwise.
        """
        try:
            token = self._cli_token()
        except ReviewUnavailableError as error:
            raise IntegrationCredentialError(str(error)) from None
        try:
            executable = self._cli_executable()
            installed = self._checked_version()
            answer = self._complete_cli(_CHECK_REQUEST, self._required_model())
        except ReviewUnavailableError as error:
            if error.reason == "credentials":
                raise IntegrationCredentialError(str(error)) from None
            raise IntegrationError(str(error)) from None
        source = "the token given" if token is not None else "the CLI's own sign-in (copilot login)"
        requests = answer.usage.get("premium_requests")
        spent = f"{requests:g} premium request(s)" if requests is not None else "a premium request"
        return [
            f"review: Copilot CLI {installed} at {executable}",
            f"review: host {self.host}, signed in with {source}; model {answer.model} answered (this check used "
            f"{spent})",
        ]

    # ------------------------------------------------------------------
    # review
    # ------------------------------------------------------------------

    def complete(self, request: ReviewRequest) -> ReviewAnswer:
        """One chat completion; the answer is the first choice's message, parsed as JSON."""
        model = self._required_model()
        if self._platform == "cli":
            return self._complete_cli(request, model)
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
        result = self._send("POST", self.endpoint, headers, json.dumps(body).encode("utf-8"))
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
        data = parse_answer_object(content if isinstance(content, str) else None)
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
        if self._platform == "cli":
            return self._check_cli()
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
