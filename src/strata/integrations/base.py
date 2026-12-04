#!/usr/bin/env python3
"""The `Integration` base class (ADR-0021 D1) — identity, configuration, and
every transport an integration may use.

**Capability is the class contract; transport is runtime configuration.**
`consul kv get my/key` and `GET /v1/kv/my/key` are the same capability
(resolve a value) over two different transports, and one workspace may have
the CLI configured while another only has the service API — so which
transport is used cannot be a property of the class (see the capability
ABCs in `capabilities.py` for the contract half of the split). This class
owns both transports; a concrete integration dispatches on `self.transport`.

A `config: IntegrationModel | None` is optional throughout — the three store
resolvers already built work from environment variables alone with no
`Integration` document, and a CLI tool works from `PATH` alone the same way.
`config` only matters once a solution actually declares one (to override the
executable, pin a version, point at a networked transport, ...).
"""

import shutil
from abc import ABC
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from strata.integrations.errors import IntegrationError
from strata.models.integration_model import IntegrationModel, IntegrationSpecModel
from strata.models.provisioning_model import ProvisionerModel
from strata.utils.transport import (
    EXECUTABLE_NOT_FOUND,
    NO_RESPONSE,
    CommandResult,
    HttpResult,
    http_request,
    run_command,
)


@dataclass(frozen=True)
class ReadinessProblem:
    """One readiness finding (docs/design/integration-readiness.md), here so an integration can return its own.

    `flags_only`: the problem is about the flags strata would pass, not whether the tool works at all, so a command
    that passes none of those flags may treat it as a warning (docs/design/helm-chart-deployment.md).
    """

    code: str
    message: str
    flags_only: bool = False


class Integration(ABC):
    """Identity, configuration, and every transport an integration may use."""

    #: The `type` string this class registers under (e.g. "terraform",
    #: "consul", "infisical") — matches `ProvisionerModel.tool`/a store's
    #: `store` field (ADR-0021 D2).
    TYPE: ClassVar[str]

    #: Core capabilities (see `integration_model.VALID_INTEGRATION_CAPABILITIES`)
    #: plus, in principle, `x-`-prefixed ones — though a Python class
    #: declaring its own capabilities has no reason to declare an extension
    #: it doesn't act on, so this is realistically core-only in practice.
    CAPABILITIES: ClassVar[frozenset[str]]

    #: Transports this class can speak. An open vocabulary (ADR-0021 D1) —
    #: a review of v1's ~36 integrations found `cli`/`api` alone false
    #: (syslog uses a raw socket, OTel/etcd use gRPC, the Azure resolvers use
    #: an SDK client). Conventional values: "cli", "http", "sdk", "socket",
    #: "grpc".
    TRANSPORTS: ClassVar[frozenset[str]]

    #: Default executable name for the "cli" transport. `None` when this
    #: class has no CLI form at all. Overridable per-document via
    #: `spec.command` (see `command` below) — needed for a generic wrapper
    #: whose binary isn't known until the document supplies it.
    COMMAND: ClassVar[str | None] = None

    #: Env var prefix this integration's own CLI reads variables from
    #: *natively*, with no strata-invented meaning — Terraform's real
    #: `TF_VAR_<name>` contract is the only reason this exists, not a
    #: strata convention applied uniformly. `None` (default) when the tool
    #: has no such mechanism at all: Helm has none whatsoever (values only
    #: come from `-f`/`--set*` CLI flags, confirmed in `helm.py`'s own
    #: docstring); Compose uses unprefixed `${KEY}` interpolation, which is
    #: a genuinely different mechanism, not "an empty prefix". Only
    #: meaningful for `deploy_controller.py`'s Terraform-shaped delivery
    #: (`tf_var_env()`, dns/networks/firewalls, Phase 6 configuration) — a
    #: container-capable integration's `deploy_namespace()` has its own,
    #: entirely separate delivery mechanism instead.
    ENV_VAR_PREFIX: ClassVar[str | None] = None

    #: Arguments that print this tool's version, for `get_version()`.
    #: Overridden per-class — CLIs disagree on the flag (`--version`,
    #: `version`, `-version`, ...).
    VERSION_ARGS: ClassVar[tuple[str, ...]] = ("--version",)

    #: Read the installed version in the readiness check even when the document declares no `spec.version`,
    #: for a class whose `version_problems()`/`version_notices()` need it (docs/design/helm-chart-deployment.md).
    READ_VERSION: ClassVar[bool] = False

    def __init__(self, config: IntegrationModel | None = None) -> None:
        """
        Args:
            config: The `Integration` document configuring this instance,
                when the solution declares one. `None` for a built-in
                working from PATH/environment variables alone.

        Raises:
            IntegrationError: `config.spec.type` doesn't match `self.TYPE` —
                a registry/caller bug, not a document authoring error.
        """
        if config is not None and config.spec.type != self.TYPE:
            raise IntegrationError(
                f"{type(self).__name__} is registered for type '{self.TYPE}', "
                f"but was configured with an Integration document of type '{config.spec.type}'."
            )
        self.config = config
        self._transport: str | None = None

    @classmethod
    def document_transports(cls, spec: IntegrationSpecModel) -> frozenset[str]:
        """The transports a document of this class can be reached over, read from the document alone (no
        construction, no PATH), for `strata validate`'s class-only checks. `TRANSPORTS` unless a class chooses its
        transport from its own configuration (`copilot`'s `platform`)."""
        del spec
        return cls.TRANSPORTS

    def bind(self, provisioner: ProvisionerModel) -> None:
        """Optional: give this instance provisioner-specific context it
        it needs before `is_available()`/`command` can resolve (docs/design/
        script-provisioner.md — `ScriptIntegration`'s own use case, which
        interpreter a specific `script.file` needs). Base no-op; every
        existing integration is unaffected.
        """
        del provisioner

    @property
    def name(self) -> str:
        """The declaration name for messages — the document's, or the type when there is none."""
        return self.config.meta.name if self.config is not None else self.TYPE

    @property
    def command(self) -> str | None:
        """The executable for the "cli" transport.

        Resolution order (ADR-0021 D6): `spec.command` override, else this
        class's own `COMMAND`, else the document's `type` (a generic wrapper
        whose binary matches its declared type name). `None` only when none
        of the three apply — a class with no CLI form and no document.
        """
        if self.config is not None and self.config.spec.command:
            return self.config.spec.command
        if self.COMMAND is not None:
            return self.COMMAND
        if self.config is not None:
            return self.config.spec.type
        return None

    @property
    def transport(self) -> str:
        """The transport this call uses.

        Resolution order (ADR-0021 D1): the document's explicit
        `spec.transport` (validated against this class's own `TRANSPORTS`,
        never a global enum); the sole supported transport when there is
        only one; otherwise `"cli"` when it's supported and the command is
        on `PATH`; otherwise whatever's left, deterministically ordered.

        Cached after first resolution — `PATH` does not change mid-process,
        and `is_available()` shells out.

        Raises:
            IntegrationError: `spec.transport` names something this class
                does not support.
        """
        if self._transport is not None:
            return self._transport

        configured = self.config.spec.transport if self.config is not None else None
        if configured is not None:
            if configured not in self.TRANSPORTS:
                raise IntegrationError(
                    f"{self.name}: transport '{configured}' is not supported. Supported: {sorted(self.TRANSPORTS)}."
                )
            self._transport = configured
        elif len(self.TRANSPORTS) == 1:
            self._transport = next(iter(self.TRANSPORTS))
        elif "cli" in self.TRANSPORTS and self.is_available():
            self._transport = "cli"
        else:
            remaining = sorted(self.TRANSPORTS - {"cli"}) or sorted(self.TRANSPORTS)
            self._transport = remaining[0]
        return self._transport

    # ------------------------------------------------------------------
    # cli transport
    # ------------------------------------------------------------------

    def is_available(self) -> bool:
        """True when `command` resolves to something on `PATH`."""
        command = self.command
        return command is not None and shutil.which(command) is not None

    def run(
        self,
        *args: str,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int = 300,
        input: str | None = None,
        line_callback: Callable[[str, str], None] | None = None,
    ) -> CommandResult:
        """Run `command` with `args` (see `strata.utils.transport.run_command`).

        `input`: text written to the command's stdin, for secret material that must not appear in
        `args` (visible in `ps`/Task Manager), such as a registry password. Forwarded to
        `run_command()`, which never logs it.

        `line_callback`: when given, called as `(stream, line)` for every
        line of output as it arrives — forwarded straight through to
        `run_command()`, which already implements the actual streaming
        (`_run_streaming()`). `None` (default) keeps today's
        buffered-until-exit behaviour unchanged.
        """
        command = self.command
        if command is None:
            return CommandResult(
                returncode=EXECUTABLE_NOT_FOUND,
                stdout="",
                stderr=f"{self.name}: no command configured for the 'cli' transport",
            )
        return run_command(
            [command, *args], cwd=cwd, env=env, timeout=timeout, input=input, line_callback=line_callback
        )

    # ------------------------------------------------------------------
    # networked transports (http, sdk, ...)
    # ------------------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        timeout: int = 30,
    ) -> HttpResult:
        """`path` joined onto `spec.endpoints.address` (see `strata.utils.transport.http_request`)."""
        endpoints = self.config.spec.endpoints if self.config is not None else None
        if endpoints is None:
            return HttpResult(status=NO_RESPONSE, body=f"{self.name}: no endpoint configured for a networked transport")
        url = f"{endpoints.address.rstrip('/')}/{path.lstrip('/')}"
        return http_request(method, url, headers=headers, body=body, timeout=timeout)

    # ------------------------------------------------------------------
    # version
    # ------------------------------------------------------------------

    def get_version(self) -> str | None:
        """The installed version, or `None` when it can't be determined.

        Only meaningful for the "cli" transport — a networked integration's
        version is a property of the remote service, not something this
        process can query generically.
        """
        if self.transport != "cli" or not self.is_available():
            return None
        result = self.run(*self.VERSION_ARGS, timeout=10)
        if not result.is_successful:
            return None
        return self.parse_version(result.payload)

    def parse_version(self, raw: str) -> str:
        """Extract a clean version string from `VERSION_ARGS`' raw output.

        Default: the output, trimmed. Override for a real CLI whose output
        needs picking apart (e.g. Terraform's `Terraform v1.7.0` — see
        `TerraformIntegration`, ADR-0021 Phase 5). Not abstract: an API-only
        integration (no "cli" transport) never calls this at all, and
        forcing every subclass to implement a meaningless parser would be
        the wrong default.
        """
        return raw.strip()

    def version_problems(self, installed: str) -> list[ReadinessProblem]:
        """What makes `installed` unusable for this integration beyond `spec.version`; reported like any readiness
        problem. Default: nothing."""
        del installed
        return []

    def version_notices(self, installed: str) -> list[ReadinessProblem]:
        """Warnings about `installed` that do not make the integration unusable (a deprecated version, say).
        Default: nothing."""
        del installed
        return []

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r})"
