"""The Argo CD verify check (examples/argocd/checks/argocd_synced.py, docs/how-to/wait-for-argo-cd.md)."""

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "examples" / "argocd" / "checks" / "argocd_synced.py"
_spec = importlib.util.spec_from_file_location("argocd_synced", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

ENTRY = {
    "deployment": "api-prd",
    "name": "api",
    "namespace": "api",
    "chart": {"repo": "https://charts.example.com", "name": "api", "version": "2.0.0"},
    "values": {"image": {"tag": "1.4.0"}, "replicas": 2},
}


def _app(
    name="api-prd-api",
    *,
    version="2.0.0",
    values=None,
    sync="Synced",
    health="Healthy",
    phase="Succeeded",
    compared=None,
):
    source = {
        "repoURL": "https://charts.example.com",
        "chart": "api",
        "targetRevision": version,
        "helm": {"valuesObject": ENTRY["values"] if values is None else values},
    }
    return {
        "metadata": {"name": name, "labels": {"strata/deployment": "api-prd"}},
        "spec": {"source": source},
        "status": {
            "sync": {"status": sync, "comparedTo": {"source": {**source, "targetRevision": compared or version}}},
            "health": {"status": health},
            "operationState": {"phase": phase},
        },
    }


def test_an_application_synced_and_healthy_at_the_pushed_chart_and_values_passes():
    code, message = check.check_applied([ENTRY], [_app()], "api-prd")
    assert code == check.PASS
    assert "1 Application(s) synced and healthy" in message


@pytest.mark.parametrize(
    ("app", "expected"),
    [
        (None, "no Application yet"),
        (_app(version="1.9.0", compared="1.9.0"), "targetRevision is '1.9.0', not '2.0.0' yet"),
        (_app(values={"image": {"tag": "1.3.0"}, "replicas": 2}), "values are not the pushed ones"),
        (_app(compared="1.9.0"), "not compared it with the new source"),
        (_app(phase="Running"), "its sync is running"),
        (_app(sync="OutOfSync"), "it is OutOfSync"),
        (_app(health="Progressing"), "it is Progressing"),
        (_app(health="Degraded"), "it is Degraded"),
    ],
)
def test_an_application_not_yet_running_the_pushed_entry_fails_and_says_why(app, expected):
    """Before the ApplicationSet regenerates it from the new commit, the Application still holds the old chart or
    values: Synced and Healthy alone would pass too early."""
    code, message = check.check_applied([ENTRY], [] if app is None else [app], "api-prd")
    assert code == check.FAIL
    assert expected in message
    assert message.startswith("0/1 Applications deployed; api-prd-api:")


def test_a_values_only_change_waits_for_argo_cd_to_compare_the_new_values():
    """The ApplicationSet has written the new values, but Synced is still the verdict on the old ones."""
    app = _app()
    app["status"]["sync"]["comparedTo"]["source"]["helm"] = {"valuesObject": {"image": {"tag": "1.3.0"}, "replicas": 2}}

    code, message = check.check_applied([ENTRY], [app], "api-prd")

    assert code == check.FAIL
    assert "not compared it with the new values" in message


def test_an_application_argo_cd_has_not_compared_at_all_fails():
    app = _app()
    del app["status"]["sync"]["comparedTo"]

    code, message = check.check_applied([ENTRY], [app], "api-prd")

    assert code == check.FAIL
    assert "not compared it with the new source" in message


@pytest.mark.parametrize("values", [{}, None])
def test_empty_values_match_an_application_without_a_values_object(values):
    """Argo CD may leave an empty `valuesObject` out."""
    app = _app()
    del app["spec"]["source"]["helm"]
    del app["status"]["sync"]["comparedTo"]["source"]["helm"]

    assert check.check_applied([{**ENTRY, "values": values}], [app], "api-prd")[0] == check.PASS


def test_the_application_name_uses_the_checked_deployment_not_the_entrys():
    """The Applications are selected by `--deployment`'s label; an entry's own `deployment` cannot widen that."""
    assert check.check_applied([{**ENTRY, "deployment": "shared"}], [_app()], "api-prd")[0] == check.PASS


def test_an_application_no_entry_names_any_more_must_be_gone():
    code, message = check.check_applied([ENTRY], [_app(), _app("api-prd-worker")], "api-prd")
    assert code == check.FAIL
    assert message == "1/1 Applications deployed; api-prd-worker: still there, but no entry names it"


def test_the_name_template_follows_the_application_sets():
    entry = {key: value for key, value in ENTRY.items() if key != "deployment"}
    code, _ = check.check_applied([entry], [_app("api-api-prd")], "api-prd", name_template="{name}-{deployment}")
    assert code == check.PASS


@pytest.mark.parametrize(("apps", "code"), [([], 0), ([_app()], 2)])
def test_after_a_destroy_no_application_of_the_deployment_is_left(apps, code):
    assert check.check_destroyed(apps, "api-prd")[0] == code


@pytest.mark.parametrize("text", ["[1, 2]", "{name: api}", "- chart: {}\n"])
def test_a_file_that_is_not_a_list_of_named_entries_cannot_be_told(text):
    with pytest.raises(check.CannotTellError):
        check.parse_entries(text)


class _Fake:
    """git and kubectl: answers by the command's first word, and records the commands."""

    def __init__(self, *, git: list[tuple[int, str]], kubectl: tuple[int, str]):
        self.git = list(git)
        self.kubectl = kubectl
        self.commands: list[list[str]] = []

    def __call__(self, command):
        self.commands.append(list(command))
        if command[0] == "git":
            code, out = self.git.pop(0) if command[3] == "show" else (0, "")
        else:
            code, out = self.kubectl
        return subprocess.CompletedProcess(command, code, out if code == 0 else "", "" if code == 0 else out)


_ARGS = ["--deployment", "api-prd", "--commit", "abc123", "--file", "apps/eu/prd/api.yaml", "--context", "aks-prd"]


def _kubectl(*apps):
    return 0, json.dumps({"items": list(apps)})


def test_main_reads_the_pushed_file_and_the_applications(capsys):
    fake = _Fake(git=[(0, json.dumps([ENTRY]))], kubectl=_kubectl(_app()))

    assert check.main(_ARGS, run=fake, environ={"STRATA_ACTION": "apply"}) == check.PASS

    kubectl = next(c for c in fake.commands if c[0] == "kubectl")
    assert "--selector" in kubectl and "strata/deployment=api-prd" in kubectl
    assert kubectl[-2:] == ["--context", "aks-prd"]
    assert ["git", "-C", ".", "show", "abc123:apps/eu/prd/api.yaml"] in fake.commands
    assert "synced and healthy" in capsys.readouterr().out


def test_main_fetches_once_when_the_checkout_lacks_the_commit():
    fake = _Fake(git=[(128, "fatal: bad object abc123"), (0, json.dumps([ENTRY]))], kubectl=_kubectl(_app()))

    assert check.main(_ARGS, run=fake, environ={}) == check.PASS
    assert ["git", "-C", ".", "fetch", "--quiet", "origin"] in fake.commands


@pytest.mark.parametrize(
    ("git", "kubectl", "expected"),
    [
        ([(0, "[]")], (1, "error: You must be logged in to the server (Unauthorized)"), "kubectl failed: error:"),
        ([(128, "fatal: bad object"), (128, "fatal: bad object")], _kubectl(), "cannot read apps/eu/prd/api.yaml"),
    ],
)
def test_main_cannot_tell_when_git_or_kubectl_fails(capsys, git, kubectl, expected):
    assert check.main(_ARGS, run=_Fake(git=git, kubectl=kubectl), environ={}) == check.UNKNOWN
    assert expected in capsys.readouterr().out


def test_main_after_a_destroy_needs_no_file():
    fake = _Fake(git=[], kubectl=_kubectl())

    assert check.main(["--deployment", "api-prd"], run=fake, environ={"STRATA_ACTION": "destroy"}) == check.PASS
    assert all(c[0] != "git" for c in fake.commands)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")
def test_main_reads_the_file_at_the_commit_from_a_real_checkout(tmp_path: Path):
    """The file at the pushed commit, not as the checkout holds it now: a later push may have changed it."""

    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, text=True, check=True).stdout

    git("init", "-q")
    git("config", "user.email", "ci@example.com")
    git("config", "user.name", "ci")
    path = tmp_path / "apps" / "api.yaml"
    path.parent.mkdir()
    path.write_text("- name: api\n  chart: {name: api, version: 2.0.0}\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "push")
    pushed = git("rev-parse", "HEAD").strip()
    path.write_text("- name: api\n  chart: {name: api, version: 3.0.0}\n", encoding="utf-8")
    git("commit", "-q", "-am", "a later push")

    entries = check.parse_entries(check.read_file_at(str(tmp_path), pushed, "apps/api.yaml"))

    assert entries == [{"name": "api", "chart": {"name": "api", "version": "2.0.0"}}]
