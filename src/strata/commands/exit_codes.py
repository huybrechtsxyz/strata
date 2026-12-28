#!/usr/bin/env python3
"""Exit codes — the CLI's rendering of a failure classification.

The single declaration of what each code means, and the only place that turns
a `StrataError` into a process exit status. v1 spread this across three places
(a `cli.py` docstring, `handle_command_exit()`, and a re-stated `epilog` on
each command) and classified by probing the command object with
`hasattr(command, "has_validation_errors")` — untypeable, and extending it
meant editing a central if/elif chain.

Here the error type carries the classification (`strata.utils.errors`) and
this module maps it. The mapping is explicit rather than an attribute on the
exception because exit codes are one front-end's concern: v1 also shipped
`strata serve` and `strata mcp`, which want HTTP statuses from the same
errors. A test asserts every error type is mapped, so the table cannot
silently go stale.

The table names each error by its module and class name rather than importing
it: the errors live in controllers, and importing them here put those
controllers, and everything they use, on the start of every command (about
2 s). An error that was raised has its module loaded, so a name is enough to
recognise it. A test checks that every name is a real error type.
"""

from strata.utils.errors import StrataError

#: Everything succeeded.
EXIT_SUCCESS = 0

#: System or execution failure — unreadable path, I/O, unexpected crash.
#: Alert-worthy: the environment is wrong, not the input.
EXIT_FAILURE = 1

#: Usage error — bad arguments, or run somewhere that is not a solution.
#: Click's own convention for argument errors, kept so scripts behave.
EXIT_USAGE = 2

#: Validation failure — input was read and understood, but is invalid.
#: The configuration needs fixing.
EXIT_VALIDATION = 3

#: Failure type -> process exit status. Declarative dispatch, like
#: `SERVICE_BY_KIND`: adding a failure means adding one entry, not editing
#: a branch chain.
#: Keyed by `module.ClassName` (see the module docstring).
EXIT_CODE_BY_ERROR: dict[str, int] = {
    "strata.utils.errors.UsageError": EXIT_USAGE,
    "strata.utils.errors.ValidationError": EXIT_VALIDATION,
    "strata.utils.errors.SystemError": EXIT_FAILURE,
    "strata.controllers.remote_resolution.RemoteResolutionError": EXIT_FAILURE,
    "strata.controllers.remote_credentials.RemoteCredentialError": EXIT_FAILURE,
    "strata.controllers.remote_credentials.CredentialsNeedResolveError": EXIT_FAILURE,
    "strata.controllers.source_sync.SourceSyncError": EXIT_FAILURE,
    "strata.controllers.build_controller.BuildCleanError": EXIT_FAILURE,
    "strata.controllers.audit_read.AuditReadError": EXIT_FAILURE,
    "strata.controllers.deployment_output_store.OutputRecordDestroyedError": EXIT_USAGE,
    "strata.controllers.deployment_output_store.OutputRecordNotFoundError": EXIT_USAGE,
    "strata.controllers.deployment_output_store.OutputRecordOmittedError": EXIT_USAGE,
    "strata.controllers.deployment_output_store.OutputRecordStaleError": EXIT_USAGE,
    "strata.controllers.deployment_output_store.OutputRecordTooLargeError": EXIT_FAILURE,
    "strata.utils.errors.StrataError": EXIT_FAILURE,
}


def error_key(error_type: type) -> str:
    """The `EXIT_CODE_BY_ERROR` key of `error_type`: its module and class name."""
    return f"{error_type.__module__}.{error_type.__qualname__}"


def exit_code_for(error: StrataError) -> int:
    """Return the process exit status for `error`.

    Walks the type's MRO so a future subclass inherits its parent's code
    rather than silently falling through to a generic failure.

    Args:
        error: The raised failure.

    Returns:
        The mapped exit code, defaulting to `EXIT_FAILURE`.
    """
    for candidate in type(error).__mro__:
        code = EXIT_CODE_BY_ERROR.get(error_key(candidate))
        if code is not None:
            return code
    return EXIT_FAILURE
