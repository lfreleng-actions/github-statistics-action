# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for the composite action's interface (design §9.1); no shell runs."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ACTION = Path(__file__).resolve().parent.parent / "action.yaml"

INPUTS = {
    "command",
    "config",
    "org",
    "repositories",
    "exclude",
    "repo",
    "token",
    "days",
    "until",
    "output_dir",
    "cache_dir",
    "budget",
    "max_minutes",
    "refresh",
    "strict",
    "org_bots",
    "external_bots",
    "members",
    "member_orgs",
    "ignore_logins",
    "dated_membership",
    "repository_pages",
    "tool_version",
}
OUTPUTS = {
    "site_dir",
    "coverage_complete",
    "gap_days",
    "requests_used",
    "unclassified_bots",
    "degraded",
    "degraded_reason",
    "repositories",
    "repository_count",
}
TOKEN = "ghs_secret_value"
_INPUT_REFERENCE = re.compile(r"\binputs\.([A-Za-z0-9_-]+)")


def _action() -> dict[str, Any]:
    """The parsed ``action.yaml``."""
    with ACTION.open(encoding="utf-8") as handle:
        document: dict[str, Any] = yaml.safe_load(handle)
    return document


def _steps() -> list[dict[str, Any]]:
    """The composite action's steps."""
    return list(_action()["runs"]["steps"])


def test_inputs_are_optional_and_default_to_the_empty_string() -> None:
    """A non-empty default would reach a ``tool_version`` release too."""
    inputs = _action()["inputs"]

    assert set(inputs) == INPUTS
    for name, spec in inputs.items():
        assert spec.get("default") == "", name
        assert not spec.get("required", False), name


def test_outputs_are_declared() -> None:
    """The run and scope outputs are all published."""
    assert set(_action()["outputs"]) == OUTPUTS


def test_every_input_reaches_the_script_through_env_alone() -> None:
    """Inputs reach the shell as environment variables, never as script text."""
    steps = _steps()
    scripts = [step for step in steps if "run" in step]
    assert len(scripts) == 1
    [script] = scripts

    for step in steps:
        assert "${{" not in step.get("run", ""), step.get("name")
    referenced = {
        name
        for value in script.get("env", {}).values()
        for name in _INPUT_REFERENCE.findall(str(value))
    }
    assert referenced == INPUTS


def test_remote_actions_are_pinned_to_a_commit() -> None:
    """Each remote ``uses:`` names a full commit SHA."""
    uses = [step["uses"] for step in _steps() if "uses" in step]

    assert uses
    for reference in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", reference), reference


def _script_step() -> dict[str, Any]:
    """The action's one ``run`` step."""
    [script] = [step for step in _steps() if "run" in step]
    return script


_TOOL_STUB = (
    "#!/usr/bin/env bash\n"
    'printf "%s\\n" "$@" > "$STUB_DIR/args"\n'
    'printenv GITHUB_TOKEN > "$STUB_DIR/token" || true\n'
)
# Each call appends its arguments, tab-separated, to uv_calls, and the
# version and environment it saw to uv_env; it then provides the tool in
# the project environment where 'uv sync' would on the runner's platform.
_UV_STUB = (
    "#!/usr/bin/env bash\n"
    '(IFS=$\'\\t\'; printf "%s\\n" "$*") >> "$STUB_DIR/uv_calls"\n'
    'printf "%s\\t%s\\n" "${SETUPTOOLS_SCM_PRETEND_VERSION-}" '
    '"${UV_PROJECT_ENVIRONMENT-}" >> "$STUB_DIR/uv_env"\n'
    'case "${RUNNER_OS-}" in\n'
    "  Windows) tool=Scripts/github-statistics.exe ;;\n"
    "  *) tool=bin/github-statistics ;;\n"
    "esac\n"
    'mkdir -p "$(dirname "$UV_PROJECT_ENVIRONMENT/$tool")"\n'
    'cp "$STUB_DIR/bin/tool" "$UV_PROJECT_ENVIRONMENT/$tool"\n'
)


def _write_stub(path: Path, text: str) -> None:
    """Write an executable stub script."""
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _run_script(tmp_path: Path, **inputs: str) -> subprocess.CompletedProcess[str]:
    """Run the step's script under bash with stub ``uv`` and ``uvx`` on ``PATH``.

    The tool, whether ``uvx`` runs it or ``uv sync`` installs it, records
    its arguments and ``GITHUB_TOKEN``, so a test can see what reached it.
    ``uvx`` also leaves a ``uvx`` file behind, and ``uv`` records each call.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_stub(bin_dir / "tool", _TOOL_STUB)
    _write_stub(bin_dir / "uvx", _TOOL_STUB + 'touch "$STUB_DIR/uvx"\n')
    _write_stub(bin_dir / "uv", _UV_STUB)
    env = {
        **dict.fromkeys(_script_step()["env"], ""),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GITHUB_ACTION_PATH": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "RUNNER_TEMP": str(tmp_path / "runner-temp"),
        "RUNNER_OS": "Linux",
        # Keep git from finding a repository above the action's copy.
        "GIT_CEILING_DIRECTORIES": str(tmp_path.parent),
        "STUB_DIR": str(tmp_path),
        "GITHUB_TOKEN": TOKEN,
        "GHSA_OUTPUT_DIR": "site",
        **inputs,
    }
    return subprocess.run(  # noqa: S603
        ["bash", "-c", _script_step()["run"]],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_token_reaches_the_tool_as_github_token(tmp_path: Path) -> None:
    """The tool sees the token as GITHUB_TOKEN, never in its arguments."""
    assert _script_step()["env"]["GITHUB_TOKEN"] == (
        "${{ inputs.token || github.token }}"
    )

    result = _run_script(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "token").read_text(encoding="utf-8").strip() == TOKEN
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert TOKEN not in args
    assert "--token-env" not in args
    assert args[args.index("--output-dir") + 1] == "site"
    assert TOKEN not in result.stdout + result.stderr


def test_run_passes_its_switches(tmp_path: Path) -> None:
    """``refresh`` and ``strict`` reach ``run`` as flags."""
    result = _run_script(tmp_path, GHSA_REFRESH="true", GHSA_STRICT="true")

    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert {"run", "--refresh", "--strict"} <= set(args)


@pytest.mark.parametrize("switch", ["refresh", "strict"])
def test_scope_refuses_a_run_only_switch(tmp_path: Path, switch: str) -> None:
    """``scope`` takes neither switch, so setting one fails before the tool runs."""
    result = _run_script(
        tmp_path,
        GHSA_COMMAND="scope",
        **{f"GHSA_{switch.upper()}": "true"},
    )

    assert result.returncode == 1
    assert f"{switch} applies to command 'run' only" in result.stdout
    assert not (tmp_path / "args").exists()


def test_scope_leaves_out_run_only_switches(tmp_path: Path) -> None:
    """``scope`` with both switches off passes neither flag."""
    result = _run_script(
        tmp_path,
        GHSA_COMMAND="scope",
        GHSA_REFRESH="false",
        GHSA_STRICT="false",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert "scope" in args
    assert "--refresh" not in args
    assert "--strict" not in args


def test_max_minutes_reaches_the_tool_only_when_set(tmp_path: Path) -> None:
    """``max_minutes`` becomes ``--max-minutes``; unset, no flag is passed."""
    assert _action()["inputs"]["max_minutes"]["default"] == ""
    unset = tmp_path / "unset"
    unset.mkdir()

    result = _run_script(tmp_path, GHSA_MAX_MINUTES="45")
    bare = _run_script(unset)

    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert args[args.index("--max-minutes") + 1] == "45"
    assert bare.returncode == 0, bare.stdout + bare.stderr
    assert "--max-minutes" not in (unset / "args").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("value", "flag", "other"),
    [
        ("true", "--dated-membership", "--no-dated-membership"),
        ("false", "--no-dated-membership", "--dated-membership"),
    ],
)
def test_dated_membership_reaches_the_tool_as_its_flag(
    tmp_path: Path, value: str, flag: str, other: str
) -> None:
    """``dated_membership`` passes its own flag and never the opposite one."""
    result = _run_script(tmp_path, GHSA_DATED_MEMBERSHIP=value)

    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert flag in args
    assert other not in args


def test_dated_membership_unset_passes_no_flag(tmp_path: Path) -> None:
    """Empty ``dated_membership`` leaves the configuration to decide."""
    result = _run_script(tmp_path, GHSA_DATED_MEMBERSHIP="")

    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert "--dated-membership" not in args
    assert "--no-dated-membership" not in args


@pytest.mark.parametrize(
    ("value", "flags"),
    [
        ("true", ["--repository-pages"]),
        ("false", ["--no-repository-pages"]),
        ("", []),
    ],
)
def test_repository_pages_reaches_the_tool_as_its_flag(
    tmp_path: Path, value: str, flags: list[str]
) -> None:
    """``repository_pages`` passes its own flag, or none when empty."""
    result = _run_script(tmp_path, GHSA_REPOSITORY_PAGES=value)

    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert [arg for arg in args if arg.endswith("repository-pages")] == flags


@pytest.mark.xfail(strict=True, reason="per_page action input is not implemented yet")
def test_per_page_reaches_the_tool_as_its_flag(tmp_path: Path) -> None:
    """The per_page input reaches the tool only when set."""
    assert _action()["inputs"]["per_page"]["default"] == ""

    result = _run_script(tmp_path, GHSA_PER_PAGE="75")

    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert args[args.index("--per-page") + 1] == "75"


def test_repository_pages_refuses_another_value(tmp_path: Path) -> None:
    """Any value but ``true``, ``false`` or empty fails before the tool runs."""
    result = _run_script(tmp_path, GHSA_REPOSITORY_PAGES="yes")

    assert result.returncode == 1
    assert "repository_pages must be 'true' or 'false'" in result.stdout
    assert not (tmp_path / "args").exists()


@pytest.mark.parametrize("value", ["yes", "True", "1"])
def test_dated_membership_refuses_another_value(tmp_path: Path, value: str) -> None:
    """Any value but ``true``, ``false`` or empty fails before the tool runs."""
    result = _run_script(tmp_path, GHSA_DATED_MEMBERSHIP=value)

    assert result.returncode == 1
    assert "dated_membership must be 'true' or 'false'" in result.stdout
    assert not (tmp_path / "args").exists()


def _uv_calls(tmp_path: Path) -> list[list[str]]:
    """The arguments of each ``uv`` call, in order."""
    calls = tmp_path / "uv_calls"
    if not calls.exists():
        return []
    return [line.split("\t") for line in calls.read_text("utf-8").splitlines()]


def _uv_versions(tmp_path: Path) -> set[str]:
    """The ``SETUPTOOLS_SCM_PRETEND_VERSION`` each ``uv`` call saw."""
    lines = (tmp_path / "uv_env").read_text(encoding="utf-8").splitlines()
    return {line.split("\t")[0] for line in lines}


def test_default_installs_and_runs_the_actions_own_source(tmp_path: Path) -> None:
    """With no ``tool_version``, the locked source is installed and run."""
    result = _run_script(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    calls = _uv_calls(tmp_path)
    assert len(calls) == 2
    for call in calls:
        assert call[0] == "sync"
        assert call[call.index("--project") + 1] == str(tmp_path)
        assert call[call.index("--group") + 1] == "build"
        assert {"--locked", "--no-dev", "--no-editable"} <= set(call)
    assert "--no-install-project" in calls[0]
    assert "--no-build-isolation-package" not in calls[0]
    second = calls[1]
    assert second[second.index("--no-build-isolation-package") + 1] == (
        "github-statistics"
    )
    assert "--no-install-project" not in second
    environment = tmp_path / "runner-temp" / "github-statistics" / "venv"
    recorded = (tmp_path / "uv_env").read_text(encoding="utf-8").splitlines()
    assert {line.split("\t")[1] for line in recorded} == {str(environment)}
    assert (tmp_path / "args").read_text(encoding="utf-8").splitlines()[0] == "run"
    assert not (tmp_path / "uvx").exists()


def test_own_source_rebuilds_the_project_on_every_run(tmp_path: Path) -> None:
    """The second ``uv sync`` rebuilds the project, not a cached wheel."""
    result = _run_script(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    first, second = _uv_calls(tmp_path)
    assert "--reinstall-package" not in first
    assert second[second.index("--reinstall-package") + 1] == "github-statistics"


def test_scope_runs_the_actions_own_source(tmp_path: Path) -> None:
    """``scope`` captures the output of the same installed tool."""
    result = _run_script(tmp_path, GHSA_COMMAND="scope")

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_uv_calls(tmp_path)) == 2
    assert (tmp_path / "args").read_text(encoding="utf-8").splitlines()[0] == ("scope")
    assert not (tmp_path / "uvx").exists()


def test_own_source_runs_the_windows_console_script(tmp_path: Path) -> None:
    """On Windows the environment holds the tool as ``Scripts/*.exe``."""
    result = _run_script(tmp_path, RUNNER_OS="Windows")

    assert result.returncode == 0, result.stdout + result.stderr
    environment = tmp_path / "runner-temp" / "github-statistics" / "venv"
    assert (environment / "Scripts" / "github-statistics.exe").exists()
    assert not (environment / "bin").exists()
    assert (tmp_path / "args").read_text(encoding="utf-8").splitlines()[0] == "run"
    assert not (tmp_path / "uvx").exists()


@pytest.mark.parametrize(
    ("ref", "version"),
    [
        ("v1.2.3", "1.2.3"),
        ("1.2.3", "1.2.3"),
        ("0123456789abcdef0123456789abcdef01234567", "0.0.0+g0123456789ab"),
        ("main", "0.0.0+dev"),
    ],
)
def test_own_source_version_names_the_pinned_ref(
    tmp_path: Path, ref: str, version: str
) -> None:
    """A release tag gives its version, a commit its SHA, anything else dev."""
    result = _run_script(tmp_path, GHSA_ACTION_REF=ref)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _uv_versions(tmp_path) == {version}


def _git_checkout(
    path: Path, tag: str | None = None, commits_after_tag: int = 0
) -> str:
    """Make ``path`` a git work tree and return the commit at its ``HEAD``.

    The first commit carries ``tag``, an annotated tag as a release has,
    when one is given; ``commits_after_tag`` more commits follow it.
    """
    path.mkdir()
    git = [
        "git",
        "-C",
        str(path),
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "tag.gpgsign=false",
    ]
    commit = [*git, "commit", "-q", "--allow-empty", "-m", "Test"]
    subprocess.run([*git, "init", "-q"], check=True)  # noqa: S603
    subprocess.run(commit, check=True)  # noqa: S603
    if tag is not None:
        subprocess.run([*git, "tag", "-a", "-m", tag, tag], check=True)  # noqa: S603
    for _ in range(commits_after_tag):
        subprocess.run(commit, check=True)  # noqa: S603
    return subprocess.run(  # noqa: S603
        [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _hatch_vcs_version(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The version hatch-vcs gives ``root`` under the project's own settings.

    No ``SETUPTOOLS_SCM_PRETEND_VERSION`` is set, as when the action sets
    none. Skips when the ``build`` group is not installed.
    """
    version_source = pytest.importorskip("hatch_vcs.version_source")
    with (Path(__file__).resolve().parent.parent / "pyproject.toml").open(
        "rb"
    ) as handle:
        config = tomllib.load(handle)["tool"]["hatch"]["version"]
    monkeypatch.delenv("SETUPTOOLS_SCM_PRETEND_VERSION", raising=False)
    source = version_source.VCSVersionSource(str(root), config)
    return str(source.get_version_data()["version"])


def test_own_source_version_falls_back_to_the_checkouts_commit(
    tmp_path: Path,
) -> None:
    """A branch ref in a git checkout gives that checkout's commit."""
    action = tmp_path / "action"
    head = _git_checkout(action)

    result = _run_script(
        tmp_path, GITHUB_ACTION_PATH=str(action), GHSA_ACTION_REF="main"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _uv_versions(tmp_path) == {f"0.0.0+g{head[:12]}"}


def test_own_source_version_names_a_commit_in_a_checkout_without_tags(
    tmp_path: Path,
) -> None:
    """A work tree with no release tag in its history keeps the commit's SHA."""
    action = tmp_path / "action"
    head = _git_checkout(action, tag="nightly", commits_after_tag=1)

    result = _run_script(tmp_path, GITHUB_ACTION_PATH=str(action), GHSA_ACTION_REF=head)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _uv_versions(tmp_path) == {f"0.0.0+g{head[:12]}"}
    assert "fatal" not in result.stdout + result.stderr


@pytest.mark.parametrize("ref", ["", "commit"])
def test_own_source_version_comes_from_git_past_a_release_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str
) -> None:
    """A work tree whose history holds a release tag lets hatch-vcs decide."""
    action = tmp_path / "action"
    head = _git_checkout(action, tag="v0.4.0", commits_after_tag=3)

    result = _run_script(
        tmp_path,
        GITHUB_ACTION_PATH=str(action),
        GHSA_ACTION_REF=head if ref == "commit" else ref,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _uv_versions(tmp_path) == {""}
    second = _uv_calls(tmp_path)[1]
    assert second[second.index("--reinstall-package") + 1] == "github-statistics"
    assert _hatch_vcs_version(action, monkeypatch) == "0.4.1.dev3"


@pytest.mark.parametrize(
    ("commits_after_tag", "version"), [(4, "0.4.1.dev4"), (0, "0.4.0")]
)
def test_own_source_version_comes_from_a_workspace_at_the_pinned_commit(
    tmp_path: Path, commits_after_tag: int, version: str
) -> None:
    """A workspace at the action's commit gives the version hatch-vcs would.

    The action's directory is a download without git, as for a remote
    reference, and the caller's workspace is a full checkout.
    """
    workspace = tmp_path / "workspace"
    head = _git_checkout(workspace, tag="v0.4.0", commits_after_tag=commits_after_tag)

    result = _run_script(
        tmp_path, GITHUB_WORKSPACE=str(workspace), GHSA_ACTION_REF=head
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _uv_versions(tmp_path) == {version}
    assert "fatal" not in result.stdout + result.stderr


@pytest.mark.parametrize("layout", ["other-commit", "not-git", "not-a-release-tag"])
def test_own_source_version_ignores_a_workspace_it_cannot_trust(
    tmp_path: Path, layout: str
) -> None:
    """A workspace the action cannot use leaves the pinned commit's SHA.

    It may be at another commit, not a git work tree, or have no release
    tag of the form ``vX.Y.Z`` in its history.
    """
    workspace = tmp_path / "workspace"
    ref = "0123456789abcdef0123456789abcdef01234567"
    if layout == "other-commit":
        _git_checkout(workspace, tag="v0.4.0", commits_after_tag=1)
    elif layout == "not-git":
        workspace.mkdir()
    else:
        ref = _git_checkout(workspace, tag="v0.4", commits_after_tag=1)

    result = _run_script(tmp_path, GITHUB_WORKSPACE=str(workspace), GHSA_ACTION_REF=ref)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _uv_versions(tmp_path) == {f"0.0.0+g{ref[:12]}"}
    assert "fatal" not in result.stdout + result.stderr


def test_own_source_version_from_the_actions_git_ignores_the_workspace(
    tmp_path: Path,
) -> None:
    """With ``./``, hatch-vcs reads the action's own git, whatever the workspace."""
    action = tmp_path / "action"
    head = _git_checkout(action, tag="v0.4.0", commits_after_tag=2)
    workspace = tmp_path / "workspace"
    _git_checkout(workspace, tag="v9.9.9")

    result = _run_script(
        tmp_path,
        GITHUB_ACTION_PATH=str(action),
        GITHUB_WORKSPACE=str(workspace),
        GHSA_ACTION_REF=head,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _uv_versions(tmp_path) == {""}


def test_tool_version_runs_that_release(tmp_path: Path) -> None:
    """``tool_version`` runs the published release through ``uvx``, on any event."""
    result = _run_script(tmp_path, GHSA_TOOL_VERSION="1.2.3")

    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert args[:4] == [
        "--from",
        "github-statistics==1.2.3",
        "github-statistics",
        "run",
    ]
    assert (tmp_path / "uvx").exists()
    assert _uv_calls(tmp_path) == []


def test_tool_version_refuses_a_value_that_is_not_a_version(tmp_path: Path) -> None:
    """An invalid ``tool_version`` fails before anything runs."""
    result = _run_script(tmp_path, GHSA_TOOL_VERSION="1.0; echo")

    assert result.returncode == 1
    assert "tool_version is not a version" in result.stdout
    assert not (tmp_path / "args").exists()
    assert _uv_calls(tmp_path) == []


def test_script_reads_no_pin_file() -> None:
    """The action's source, not a separate pin file, decides what runs."""
    assert not re.search(r"runtime.pin", _script_step()["run"])
