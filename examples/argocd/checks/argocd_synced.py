#!/usr/bin/env python3
"""A strata verify check: has Argo CD deployed what a GitOps step pushed? (docs/how-to/wait-for-argo-cd.md)

Run as a `script` check with `exit_codes: monitoring` on the GitOps step's stage. Each attempt looks once; strata
retries it (`period`, `failure_threshold`) until it passes or the attempts run out.

After a deploy (`STRATA_ACTION` `apply`, or `verify` under `deploy verify`) it passes when every entry of the file the
step pushed, read at the commit it pushed (`git show COMMIT:FILE` in a checkout of the GitOps repository), has an
Application that:

- carries the entry's chart (`repo`, `name`, `version`) and `values`: the ApplicationSet has regenerated it from the
  new commit. Argo CD's own `status.sync.revision` cannot say this: an Application whose source is a Helm repository
  reports the chart version, not the GitOps commit;
- is `Synced` by a comparison against that source, values included (`status.sync.comparedTo`), with no sync
  operation still running;
- is `Healthy`.

An Application labelled with the deployment that no entry names any more must be gone. After a destroy
(`STRATA_ACTION` `destroy`) it passes once no Application labelled with the deployment is left.

Exit codes (the monitoring plugin convention): 0 pass, 2 not there yet (retried), 3 cannot tell (git or kubectl
failed, the file is not a list of entries). The first output line is the check's message.

Needs `git` and `kubectl` with read access to the cluster's Argo CD namespace, and PyYAML to read a YAML file (a
JSON file needs nothing). Python 3.10 or later, standard library otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

PASS, FAIL, UNKNOWN = 0, 2, 3
#: The label the ApplicationSet template puts on every Application it generates for a deployment.
DEPLOYMENT_LABEL = "strata/deployment"
#: A sync operation in one of these phases has not finished.
_RUNNING = {"Running", "Terminating"}

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class CannotTellError(Exception):
    """git or kubectl failed, or the file is not what the check expects: exit 3."""


def _run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(command), capture_output=True, text=True, timeout=60, check=False)


def parse_entries(text: str) -> list[Mapping[str, Any]]:
    """The GitOps file's entries: a list of mappings, each with at least `name`."""
    try:
        import yaml  # PyYAML, strata's own dependency

        data = yaml.safe_load(text)
    except ImportError:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CannotTellError("the file is not JSON, and PyYAML is not installed to read YAML") from exc
    except Exception as exc:  # yaml.YAMLError, without importing yaml at module level
        raise CannotTellError(f"the file does not parse: {exc}") from exc
    if data is None:
        return []
    if not isinstance(data, list) or not all(isinstance(entry, dict) and entry.get("name") for entry in data):
        raise CannotTellError("the file is not a list of entries that each have a 'name'")
    return data


def read_file_at(repo: str, commit: str, path: str, *, git: str = "git", run: Runner = _run) -> str:
    """`path` as `commit` holds it, in the checkout `repo`; fetched first when the checkout lacks the commit."""
    show = [git, "-C", repo, "show", f"{commit}:{path}"]
    result = run(show)
    if result.returncode != 0:
        run([git, "-C", repo, "fetch", "--quiet", "origin"])
        result = run(show)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise CannotTellError(f"cannot read {path} at {commit[:12]} in {repo}: {detail[0] if detail else 'git failed'}")
    return result.stdout


def list_applications(
    deployment: str, *, namespace: str, context: str | None, kubectl: str = "kubectl", run: Runner = _run
) -> list[Mapping[str, Any]]:
    """The Applications labelled with `deployment`."""
    command = [kubectl, "get", "applications.argoproj.io", "--namespace", namespace]
    command += ["--selector", f"{DEPLOYMENT_LABEL}={deployment}", "--output", "json"]
    if context:
        command += ["--context", context]
    result = run(command)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise CannotTellError(f"kubectl failed: {detail[0] if detail else f'exit code {result.returncode}'}")
    try:
        return list(json.loads(result.stdout).get("items", []))
    except (json.JSONDecodeError, AttributeError) as exc:
        raise CannotTellError("kubectl did not answer with a list of Applications") from exc


#: The fields of an Application's source that say which chart it deploys.
_SOURCE_FIELDS = ("repoURL", "chart", "targetRevision")


def _values(source: Mapping[str, Any]) -> Any:
    """A source's `helm.valuesObject`; `{}` when it has none, as Argo CD leaves an empty one out."""
    return (source.get("helm") or {}).get("valuesObject") or {}


def _application_problem(entry: Mapping[str, Any], app: Mapping[str, Any]) -> str | None:
    """Why `app` does not yet run `entry`, or `None`."""
    spec = app.get("spec", {})
    status = app.get("status", {})
    source = spec.get("source") or {}
    chart = entry.get("chart") or {}
    expected = {"repoURL": chart.get("repo"), "chart": chart.get("name"), "targetRevision": chart.get("version")}
    for field, want in expected.items():
        if want is not None and str(source.get(field)) != str(want):
            return f"{field} is {source.get(field)!r}, not {want!r} yet"
    if "values" in entry and _values(source) != (entry["values"] or {}):
        return "its values are not the pushed ones yet"
    sync = status.get("sync") or {}
    compared = (sync.get("comparedTo") or {}).get("source")
    # `sync.status` is the verdict of the last comparison: it says nothing about a source changed since, values
    # included. Only a comparison made against the source the Application holds now counts.
    if not compared or any(str(compared.get(field)) != str(source.get(field)) for field in _SOURCE_FIELDS):
        return "Argo CD has not compared it with the new source yet"
    if _values(compared) != _values(source):
        return "Argo CD has not compared it with the new values yet"
    phase = (status.get("operationState") or {}).get("phase")
    if phase in _RUNNING:
        return f"its sync is {phase.lower()}"
    if sync.get("status") != "Synced":
        return f"it is {sync.get('status') or 'not compared yet'}"
    health = (status.get("health") or {}).get("status")
    if health != "Healthy":
        return f"it is {health or 'of unknown health'}"
    return None


def check_applied(
    entries: Sequence[Mapping[str, Any]],
    apps: Sequence[Mapping[str, Any]],
    deployment: str,
    *,
    name_template: str = "{deployment}-{name}",
) -> tuple[int, str]:
    """`(exit code, message)` after a deploy: every entry deployed, synced and healthy, nothing left over."""
    by_name = {app.get("metadata", {}).get("name"): app for app in apps}
    expected: dict[str, Mapping[str, Any]] = {}
    for entry in entries:
        # The deployment being checked, not the entry's own `deployment`: the Applications are selected by its label.
        name = name_template.format(deployment=deployment, name=entry["name"])
        expected[name] = entry
    problems = []
    for name, entry in expected.items():
        app = by_name.get(name)
        problem = "no Application yet" if app is None else _application_problem(entry, app)
        if problem:
            problems.append(f"{name}: {problem}")
    problems += [f"{name}: still there, but no entry names it" for name in sorted(set(by_name) - set(expected))]
    if problems:
        ready = len(expected) - sum(1 for p in problems if p.split(":", 1)[0] in expected)
        return FAIL, f"{ready}/{len(expected)} Applications deployed; " + "; ".join(problems)
    return PASS, f"{len(expected)} Application(s) synced and healthy for deployment '{deployment}'"


def check_destroyed(apps: Sequence[Mapping[str, Any]], deployment: str) -> tuple[int, str]:
    """`(exit code, message)` after a destroy: no Application labelled with the deployment is left."""
    names = sorted(str(app.get("metadata", {}).get("name")) for app in apps)
    if names:
        return FAIL, f"{len(names)} Application(s) of deployment '{deployment}' still there: {', '.join(names)}"
    return PASS, f"no Application of deployment '{deployment}' is left"


def main(argv: Sequence[str] | None = None, *, run: Runner = _run, environ: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--deployment", required=True, help="the deployment's name: ${deployment:name}")
    parser.add_argument("--commit", help="the pushed commit: ${output:STEP.commit_sha}")
    parser.add_argument("--file", help="the pushed file, in the repository: ${output:STEP.remote_path}")
    parser.add_argument("--repo", default=".", help="a checkout of the GitOps repository (default: .)")
    parser.add_argument("--context", help="the kube context: ${deployment:kube_context}")
    parser.add_argument("--namespace", default="argocd", help="Argo CD's namespace (default: argocd)")
    parser.add_argument("--name-template", default="{deployment}-{name}", help="the ApplicationSet's name template")
    parser.add_argument("--kubectl", default="kubectl")
    parser.add_argument("--git", default="git")
    args = parser.parse_args(argv)

    action = environ.get("STRATA_ACTION", "apply")
    try:
        apps = list_applications(
            args.deployment, namespace=args.namespace, context=args.context, kubectl=args.kubectl, run=run
        )
        if action == "destroy":
            code, message = check_destroyed(apps, args.deployment)
        else:
            if not args.commit or not args.file:
                raise CannotTellError("--commit and --file are needed after a deploy")
            text = read_file_at(args.repo, args.commit, args.file, git=args.git, run=run)
            code, message = check_applied(parse_entries(text), apps, args.deployment, name_template=args.name_template)
    except CannotTellError as exc:
        code, message = UNKNOWN, str(exc)
    except (OSError, subprocess.TimeoutExpired) as exc:
        code, message = UNKNOWN, f"cannot run: {exc}"
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main())
