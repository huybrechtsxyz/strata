#!/usr/bin/env python3
"""Reading a `review` integration's `spec.configuration`, shared by `claude` and `copilot`.

Every key is validated at construction, so a typo is reported by `strata integration list` and `strata validate`
instead of being silently ignored (docs/config/integration.md, `spec.configuration`).
"""

from collections.abc import Collection, Mapping
from typing import Any, NoReturn

from strata.integrations.errors import IntegrationError


class ReviewSettings:
    """Validates one integration's `spec.configuration`; every failure names the integration and the key."""

    def __init__(self, integration_name: str, configuration: Mapping[str, Any], allowed: Collection[str]) -> None:
        self._name = integration_name
        self._configuration = configuration
        unknown = sorted(set(configuration) - set(allowed))
        if unknown:
            self.invalid(f"unknown configuration key(s) {', '.join(unknown)} (allowed: {', '.join(sorted(allowed))})")

    def invalid(self, detail: str) -> NoReturn:
        """Raise the configuration error every integration reports the same way."""
        raise IntegrationError(f"integration_configuration_invalid: {self._name}: {detail}")

    def required_text(self, key: str) -> str:
        """A non-empty string the integration cannot work without."""
        value = self._configuration.get(key)
        if not isinstance(value, str) or not value.strip():
            self.invalid(f"configuration.{key} is required: a non-empty string")
        return value.strip()

    def optional_text(self, key: str) -> str | None:
        """A non-empty string, or None when the key is left out."""
        value = self._configuration.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            self.invalid(f"configuration.{key} must be a non-empty string")
        return value.strip()

    def choice(self, key: str, choices: tuple[str, ...], *, default: str | None) -> str | None:
        """One of `choices`, or `default` when the key is left out."""
        value = self._configuration.get(key, default)
        if value is None:
            return None
        if value not in choices:
            self.invalid(f"configuration.{key} must be one of {', '.join(choices)}, not {value!r}")
        return str(value)

    def integer(self, key: str, *, default: int, minimum: int, maximum: int) -> int:
        """An integer within bounds (a bool is not an integer here)."""
        value = self._configuration.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            self.invalid(f"configuration.{key} must be an integer {minimum}-{maximum}, not {value!r}")
        return int(value)
