#!/usr/bin/env python3
"""Version resolution — the one place the running version is determined.

`VERSION.txt` at the repository root is the single source. It feeds
`pyproject.toml` (`[tool.setuptools.dynamic]`), which feeds installed package
metadata, which is what this module reads. Nothing declares a version literal
in code, so there is no second copy to drift — the same rule
`strata.utils.layout` applies to paths.

**Known sharp edge, inherited from the same design in v1:** the runtime
version comes from *installed metadata*, not from `VERSION.txt` directly. In
an editable install, editing `VERSION.txt` does not change what
`get_version()` reports until the package is reinstalled. v1 hid this behind a
docstring claiming it read the file, and its own tests carried a
"Package metadata out of sync with VERSION.txt" warning for the dev-mode case.
Stating it plainly here instead.

The *distribution* name is resolved from the import package, never trusted
from a literal. The distribution's published name (`xyz-strata`) is only
tried first: it is used when its metadata says it provides the `strata`
package, and otherwise the whole environment is searched. A rename then costs
speed, never a wrong answer. The search reads every installed distribution's
file list, about 0.8 s, and every command needs the version (the console
header, `--version`), so the direct look-up keeps it off each start.
"""

from functools import lru_cache
from importlib.metadata import PackageNotFoundError, distribution, packages_distributions
from importlib.metadata import version as metadata_version

#: Import package name — the permanent identity of the system, unaffected by
#: whatever the distribution is currently published as.
PACKAGE_NAME = "strata"

#: Reported when the package is not installed (running straight from a source
#: checkout). Deliberately not a hardcoded version number: a fallback literal
#: would be a second source of truth that silently disagrees with the real one.
UNKNOWN_VERSION = "unknown (not installed)"

#: The name strata is published under: looked up first, and used only when it
#: provides `PACKAGE_NAME`.
PUBLISHED_DISTRIBUTION = "xyz-strata"


def get_distribution_name() -> str | None:
    """Return the distribution providing the `strata` package, if installed.

    Returns:
        The distribution name, or None when the package is not installed.
        Editable installs can list the same distribution more than once, so
        the first entry is taken — they are all the same distribution.
    """
    if _provides_package(PUBLISHED_DISTRIBUTION):
        return PUBLISHED_DISTRIBUTION
    distributions = packages_distributions().get(PACKAGE_NAME)
    return distributions[0] if distributions else None


def _provides_package(name: str) -> bool:
    """Whether the installed distribution `name` provides the `strata` package.

    Reads that one distribution's `top_level.txt`, or its file list when the
    build wrote none.
    """
    try:
        found = distribution(name)
    except PackageNotFoundError:
        return False
    top_level = found.read_text("top_level.txt")
    if top_level is not None:
        return PACKAGE_NAME in top_level.split()
    return any(file.parts[0] == PACKAGE_NAME for file in found.files or ())


@lru_cache(maxsize=1)
def get_version() -> str:
    """Return the installed strata version.

    Cached: `packages_distributions()` scans every distribution in the
    environment, which is far too expensive to repeat per call.

    Returns:
        The version from package metadata, or `UNKNOWN_VERSION` when strata is
        not installed in the active environment.
    """
    distribution = get_distribution_name()
    if distribution is None:
        return UNKNOWN_VERSION
    return metadata_version(distribution)
