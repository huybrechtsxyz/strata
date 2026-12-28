#!/usr/bin/env python3
"""Tests for the CLI entry point and the version command."""

import subprocess
import sys

import pytest
from click.testing import CliRunner

from strata.commands.cli import COMMAND_MODULES, cli
from strata.commands.exit_codes import EXIT_SUCCESS, EXIT_USAGE
from strata.utils.version import get_version


@pytest.fixture
def runner():
    return CliRunner()


# ---------------------------------------------------------------------------
# strata version
# ---------------------------------------------------------------------------


def test_version_subcommand_prints_the_version(runner):
    """`strata version` writes just the version."""
    result = runner.invoke(cli, ["version"])
    assert result.exit_code == EXIT_SUCCESS
    assert result.output.strip() == get_version()


def test_version_flag_matches_the_subcommand(runner):
    """`--version` and `version` cannot report different things."""
    flag = runner.invoke(cli, ["--version"])
    sub = runner.invoke(cli, ["version"])
    assert flag.exit_code == EXIT_SUCCESS
    assert get_version() in flag.output
    assert sub.output.strip() in flag.output


def test_version_flag_names_the_program_not_the_distribution(runner):
    """Users type 'strata', so that is what the banner should say."""
    result = runner.invoke(cli, ["--version"])
    assert result.output.startswith("strata,")


# ---------------------------------------------------------------------------
# Group behaviour
# ---------------------------------------------------------------------------


def test_bare_invocation_shows_help(runner):
    """No arguments is not an error — it explains what is available."""
    result = runner.invoke(cli, [])
    assert "version" in result.output
    assert "Commands:" in result.output


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_both_help_flags_work(runner, flag):
    """-h is expected by muscle memory; click only wires --help by default."""
    result = runner.invoke(cli, [flag])
    assert result.exit_code == EXIT_SUCCESS
    assert "Show the strata version." in result.output


def test_unknown_command_is_a_usage_error(runner):
    """Exit code 2 for bad arguments, matching v1 and click convention."""
    result = runner.invoke(cli, ["nonexistent"])
    assert result.exit_code == EXIT_USAGE


# ---------------------------------------------------------------------------
# Module execution
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_module_execution_runs_this_strata():
    """`python -m strata` must resolve through imports, not PATH.

    The console script is named `strata`, which a globally installed v1
    shadows during parallel development.
    """
    result = subprocess.run(
        [sys.executable, "-m", "strata", "version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == EXIT_SUCCESS, result.stderr
    assert result.stdout.strip() == get_version()


#: Imported only by the code that needs them: `jsonschema` takes about 1.5 s to
#: import and the CycloneDX validator about 2 s, which every command, `--version`
#: included, paid at start before.
SLOW_TO_IMPORT = ("jsonschema", "cyclonedx.validation")


@pytest.mark.slow
def test_loading_every_command_does_not_import_slow_libraries():
    """The commands' modules leave the slow libraries to the code that uses them."""
    probe = (
        "import importlib, sys; from strata.commands.cli import COMMAND_MODULES; "
        "[importlib.import_module(module) for module in COMMAND_MODULES.values()]; "
        f"print(' '.join(name for name in {SLOW_TO_IMPORT!r} if name in sys.modules))"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    assert result.returncode == EXIT_SUCCESS, result.stderr
    assert result.stdout.strip() == "", f"imported at start: {result.stdout.strip()}"


@pytest.mark.slow
def test_starting_the_cli_imports_no_command_and_no_controller():
    """`strata --version` and the like load only the entry point (about 0.4 s instead of 2 s)."""
    probe = (
        "import sys, strata.commands.cli; "
        "print(' '.join(sorted(name for name in sys.modules "
        "if name.endswith('_command') or name.startswith('strata.controllers.'))))"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    assert result.returncode == EXIT_SUCCESS, result.stderr
    assert result.stdout.strip() == "", f"imported at start: {result.stdout.strip()}"


@pytest.mark.parametrize(("name", "module"), sorted(COMMAND_MODULES.items()))
def test_each_lazy_command_is_declared_under_its_name(name, module):
    """The table's name is the name the command's module declares."""
    import importlib

    command = getattr(importlib.import_module(module), module.rsplit(".", 1)[1])
    assert command.name == name


def test_help_lists_every_command(runner):
    """Listing commands for help loads each one, so none is missing from it."""
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    for name in COMMAND_MODULES:
        assert f"  {name} " in result.output
