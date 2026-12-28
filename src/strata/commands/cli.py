#!/usr/bin/env python3
"""Command-line interface for strata.

Commands:
    validate   : Check every document in the solution.
    graph      : Show every cross-document reference in the solution.
    values     : Resolve deployment values (variables, secrets, feature flags).
    build      : Render a deployment's workspace into on-disk artifacts.
    deploy     : List deployments, or execute a deployment's workspace provisioners (list/plan/apply).
    audit      : Read back audit trail records from a configured durable sink.
    sln        : Scaffold or refresh a solution's strata-owned files (init/update).
    path       : Resolve a document's (kind, name) to its real file path.
    version    : Show the strata version, or manage kind: version documents (new/update/set).
    promote    : Inspect or mutate a workspace's ring/order/wave rollout (status/apply/view).
    policy     : List, check and inspect a deployment's workspace policies (list/check/findings).
    integration: Check an Integration document's credentials and reachability (check).

Exit codes are declared once in `strata.commands.exit_codes` — see there for
what each means.

Each command's module is imported only when that command runs: importing all
of them, with the controllers, models and libraries they use, took about 2 s
on every start, `strata --version` included. `strata --help` still imports
them all, to list each command's description.
"""

import importlib

import click

from strata.utils.version import get_version

#: Command name -> the module that declares it. Its attribute is
#: `<module's last part>`, e.g. `strata.commands.audit_command.audit_command`.
COMMAND_MODULES: dict[str, str] = {
    "audit": "strata.commands.audit_command",
    "build": "strata.commands.build_command",
    "deploy": "strata.commands.deploy_command",
    "dns": "strata.commands.dns_command",
    "graph": "strata.commands.graph_command",
    "integration": "strata.commands.integration_command",
    "path": "strata.commands.path_command",
    "policy": "strata.commands.policy_command",
    "promote": "strata.commands.promote_command",
    "render": "strata.commands.render_command",
    "sln": "strata.commands.sln_command",
    "validate": "strata.commands.validate_command",
    "values": "strata.commands.values_command",
    "version": "strata.commands.version_command",
}


class LazyGroup(click.Group):
    """A group that imports a command's module the first time the command is asked for."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        """Every command name, without importing any of them."""
        return sorted({*super().list_commands(ctx), *COMMAND_MODULES})

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        """The command named `cmd_name`, importing its module on first use."""
        if cmd_name not in self.commands and cmd_name in COMMAND_MODULES:
            module_name = COMMAND_MODULES[cmd_name]
            command = getattr(importlib.import_module(module_name), module_name.rsplit(".", 1)[1])
            self.add_command(command, cmd_name)
        return super().get_command(ctx, cmd_name)


@click.group(cls=LazyGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=get_version(), prog_name="strata")
def cli() -> None:
    """strata — infrastructure as code platform."""


def main() -> None:
    """Console script entry point."""
    cli()
