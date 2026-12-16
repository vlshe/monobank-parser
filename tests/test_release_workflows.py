"""Verify release image workflows without network access."""

import importlib
import json
import os
import subprocess
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.name != "posix" or not (ROOT / ".github" / "workflows").is_dir(),
    reason="Workflow validation requires Bash and repository workflow files",
)


def _load_workflow(name: str) -> dict[str, Any]:
    yaml = importlib.import_module("yaml")
    path = ROOT / ".github" / "workflows" / name
    return cast(
        "dict[str, Any]", yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    )


def _checkout_sha() -> str:
    return subprocess.run(
        ["/usr/bin/git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


def _project_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as file:
        return cast("str", tomllib.load(file)["project"]["version"])


def _image_tags(output: str) -> list[str]:
    lines = output.splitlines()
    if "list<<EOF" in lines:
        start = lines.index("list<<EOF") + 1
        end = lines.index("EOF", start)
        return lines[start:end]
    return [line.removeprefix("list=") for line in lines if line.startswith("list=")]


def _run_tag_step(
    tmp_path: Path,
    trigger: tuple[str, str],
    source_sha: str,
    release_version: str,
    release_source_sha: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    workflow = _load_workflow("api-image.yml")
    steps = workflow["jobs"]["publish"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "tags")
    curl_stub = r"""
curl() {
  case "$*" in
    *"ghcr.io/token?"*) printf '%s' '{"token":"test-token"}' ;;
    *"manifests/"*)
      while [[ $# -gt 0 ]]; do
        if [[ "$1" == "-o" ]]; then
          printf '%s' '{"errors":[{"code":"MANIFEST_UNKNOWN"}]}' > "$2"
          shift
        fi
        shift
      done
      printf '404'
      ;;
    *) return 1 ;;
  esac
}
"""
    output = tmp_path / "output"
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": trigger[0],
        "GITHUB_REF": trigger[1],
        "GITHUB_REPOSITORY_OWNER": "ExampleOwner",
        "GITHUB_SHA": _checkout_sha(),
        "GITHUB_OUTPUT": str(output),
        "GHCR_TOKEN": "test-token",
        "RELEASE_VERSION": release_version,
        "RELEASE_SOURCE_SHA": (
            release_source_sha
            if release_source_sha is not None
            else (source_sha if release_version else "")
        ),
        "SOURCE_SHA": source_sha,
    }
    result = subprocess.run(
        ["/bin/bash", "-e", "-o", "pipefail"],
        input=curl_stub + script,
        cwd=ROOT,
        env=env,
        capture_output=True,
        check=False,
        text=True,
    )
    tags = _image_tags(output.read_text(encoding="utf-8")) if output.exists() else []
    return result, tags


@pytest.mark.parametrize("name", ["api-image.yml", "publish.yml"])
def test_embedded_shell_scripts_have_valid_syntax(name: str) -> None:
    """Check the syntax of each embedded shell script."""
    workflow = _load_workflow(name)
    for job_name, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            script = step.get("run")
            if script is None:
                continue
            result = subprocess.run(
                ["/bin/bash", "-n"], input=script, capture_output=True, check=False, text=True
            )
            assert result.returncode == 0, f"{name}: {job_name}: {result.stderr}"


@pytest.mark.parametrize(
    ("event", "ref"),
    [
        ("push", "refs/heads/main"),
        ("push", "refs/heads/feature"),
        ("workflow_dispatch", "refs/heads/feature"),
    ],
)
def test_ordinary_image_runs_publish_only_checkout_sha(
    tmp_path: Path, event: str, ref: str
) -> None:
    """Publish only the checkout SHA for ordinary image runs."""
    sha = _checkout_sha()
    result, tags = _run_tag_step(tmp_path, (event, ref), sha, "")

    assert result.returncode == 0, result.stderr
    assert tags == [f"ghcr.io/exampleowner/monobank-parser-api:sha-{sha}"]


def test_release_image_tag_uses_the_checked_out_version(tmp_path: Path) -> None:
    """Use the checkout version for a release image."""
    version = _project_version()
    result, tags = _run_tag_step(tmp_path, ("push", "refs/heads/main"), _checkout_sha(), version)

    assert result.returncode == 0, result.stderr
    assert tags == [f"ghcr.io/exampleowner/monobank-parser-api:{version}"]


@pytest.mark.parametrize("missing", ["source", "version"])
def test_release_image_rejects_incomplete_release_inputs(tmp_path: Path, missing: str) -> None:
    """Reject a release call without both the source SHA and version."""
    sha = _checkout_sha()
    version = "" if missing == "version" else _project_version()
    release_source_sha = "" if missing == "source" else sha
    result, tags = _run_tag_step(
        tmp_path, ("push", "refs/heads/main"), sha, version, release_source_sha
    )

    assert result.returncode != 0
    assert tags == []


@pytest.mark.parametrize("mismatch", ["sha", "version"])
def test_image_tag_rejects_a_mismatched_checkout(tmp_path: Path, mismatch: str) -> None:
    """Reject a checkout that has the wrong SHA or version."""
    sha = "0" * 40 if mismatch == "sha" else _checkout_sha()
    version = "999.0.0" if mismatch == "version" else _project_version()
    result, tags = _run_tag_step(tmp_path, ("push", "refs/heads/main"), sha, version)

    assert result.returncode != 0
    assert tags == []


def test_release_image_depends_on_pypi_and_tests_the_same_checkout() -> None:
    """Require PyPI success and API tests before the release image."""
    release = _load_workflow("publish.yml")
    image = _load_workflow("api-image.yml")
    job = release["jobs"].get("publish-image")

    assert job is not None, "The release image job is missing"
    assert set(job["needs"]) == {"check-version", "publish-pypi"}
    assert job.get("if", "") == ""
    assert job["uses"] == "./.github/workflows/api-image.yml"
    assert job["with"] == {
        "source_sha": "${{ github.sha }}",
        "release_version": "${{ needs.check-version.outputs.version }}",
    }
    assert job["permissions"] == {"contents": "read", "packages": "write"}
    assert "build" in release["jobs"]["publish-pypi"]["needs"]
    assert any(step.get("run") == "make check" for step in release["jobs"]["build"]["steps"])
    assert set(image["on"]) == {"push", "workflow_dispatch", "workflow_call"}
    assert image["on"]["workflow_dispatch"] == ""
    call_inputs = image["on"]["workflow_call"]["inputs"]
    assert call_inputs["source_sha"]["required"] == "true"
    assert call_inputs["release_version"]["required"] == "true"
    steps = image["jobs"]["publish"]["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ inputs.source_sha || github.sha }}"
    test_index = next(
        index for index, step in enumerate(steps) if step.get("run") == "make check-api"
    )
    push_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("uses", "").startswith("docker/build-push-action@")
    )
    assert test_index < push_index
    push = steps[push_index]
    assert push["with"]["push"] == "true"
    revision_label = "org.opencontainers.image.revision=${{ steps.tags.outputs.sha }}"
    assert revision_label in push["with"]["labels"]


def test_repair_is_independent_of_the_release_tag_and_pypi_upload() -> None:
    """Allow image repair without another PyPI upload or a missing tag."""
    release = _load_workflow("publish.yml")
    dispatch = release["on"]["workflow_dispatch"]
    assert isinstance(dispatch, dict), "The repair input is missing"
    inputs = dispatch.get("inputs", {})
    source = release["jobs"].get("prepare-image-repair")
    image = release["jobs"].get("repair-image")

    assert "repair_run_id" in inputs
    assert source is not None, "The repair validation job is missing"
    assert image is not None, "The repair image job is missing"
    assert release["jobs"]["check-version"]["if"] == (
        "${{ github.event_name != 'workflow_dispatch' || inputs.repair_run_id == '' }}"
    )
    assert source["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.repair_run_id != '' }}"
    )
    assert "check-version" not in source.get("needs", [])
    assert source["outputs"] == {
        "sha": "${{ steps.publication.outputs.sha }}",
        "version": "${{ steps.version.outputs.version }}",
    }
    checkout = next(
        step for step in source["steps"] if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["ref"] == "${{ steps.publication.outputs.sha }}"
    assert image["needs"] == "prepare-image-repair"
    assert image["uses"] == "./.github/workflows/api-image.yml"
    assert image["with"] == {
        "source_sha": "${{ needs.prepare-image-repair.outputs.sha }}",
        "release_version": "${{ needs.prepare-image-repair.outputs.version }}",
    }
    assert source["permissions"] == {"actions": "read", "contents": "read"}
    assert image["permissions"] == {"contents": "read", "packages": "write"}
    assert release["concurrency"]["group"] == "publish"
    assert release["concurrency"]["queue"] == "max"
    assert release["concurrency"].get("cancel-in-progress") != "true"


def _publication_fixture() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    sha = "a" * 40
    run = {
        "workflow_id": 17,
        "status": "completed",
        "event": "push",
        "head_sha": sha,
        "repository": {"id": 9},
        "head_repository": {"id": 9},
    }
    jobs = [
        {
            "jobs": [
                {
                    "name": "publish-pypi",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": sha,
                    "steps": [{"name": "Publish to PyPI", "conclusion": "success"}],
                }
            ]
        }
    ]
    return run, jobs


def _run_repair_step(
    tmp_path: Path,
    run: dict[str, Any],
    jobs: list[dict[str, Any]],
    run_id: str = "123",
    ref: str = "refs/heads/main",
) -> tuple[subprocess.CompletedProcess[str], str]:
    workflow = _load_workflow("publish.yml")
    job = workflow["jobs"].get("prepare-image-repair")
    assert job is not None, "The repair validation job is missing"
    script = next(step["run"] for step in job["steps"] if step.get("id") == "publication")
    gh_stub = r"""
gh() {
  case "$*" in
    *"/actions/workflows/publish.yml"*) printf '%s\n' "$FAKE_WORKFLOW" ;;
    *"/actions/runs/"*"/jobs?filter=all&per_page=100"*) printf '%s\n' "$FAKE_JOBS" ;;
    *"/actions/runs/"*) printf '%s\n' "$FAKE_RUN" ;;
    *) return 1 ;;
  esac
}
"""
    output = tmp_path / "output"
    env = {
        **os.environ,
        "GITHUB_REF": ref,
        "GITHUB_REPOSITORY": "example/monobank-parser",
        "GITHUB_OUTPUT": str(output),
        "GH_TOKEN": "test-secret",
        "REPAIR_RUN_ID": run_id,
        "FAKE_WORKFLOW": json.dumps({"id": 17}),
        "FAKE_RUN": json.dumps(run),
        "FAKE_JOBS": json.dumps(jobs),
    }
    result = subprocess.run(
        ["/bin/bash", "-e", "-o", "pipefail"],
        input=gh_stub + script,
        cwd=ROOT,
        env=env,
        capture_output=True,
        check=False,
        text=True,
    )
    outputs = output.read_text(encoding="utf-8") if output.exists() else ""
    assert "test-secret" not in result.stdout + result.stderr
    return result, outputs


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_repair_uses_the_sha_of_a_successful_publication(tmp_path: Path, event: str) -> None:
    """Select the SHA from a successful PyPI publication."""
    run, jobs = _publication_fixture()
    run["event"] = event
    result, outputs = _run_repair_step(tmp_path, run, jobs)

    assert result.returncode == 0, result.stderr
    assert f"sha={run['head_sha']}\n" in outputs


def test_repair_finds_successful_publications_on_later_pages(tmp_path: Path) -> None:
    """Check all pages of jobs from all attempts."""
    run, jobs = _publication_fixture()
    result, outputs = _run_repair_step(tmp_path, run, [{"jobs": []}, *jobs])

    assert result.returncode == 0, result.stderr
    assert f"sha={run['head_sha']}\n" in outputs


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("workflow_id", 18),
        ("status", "in_progress"),
        ("event", "pull_request"),
        ("head_sha", "invalid"),
        ("head_repository", {"id": 10}),
        ("head_repository", None),
        ("repository", {}),
    ],
)
def test_repair_rejects_untrusted_runs(tmp_path: Path, field: str, value: object) -> None:
    """Reject publication runs with invalid provenance."""
    run, jobs = _publication_fixture()
    run[field] = value
    result, outputs = _run_repair_step(tmp_path, run, jobs)

    assert result.returncode != 0
    assert outputs == ""


@pytest.mark.parametrize("failure", ["job", "status", "step", "sha", "missing"])
def test_repair_rejects_runs_without_the_matching_successful_pypi_job(
    tmp_path: Path, failure: str
) -> None:
    """Reject a run without a matching successful PyPI job."""
    run, jobs = _publication_fixture()
    job = jobs[0]["jobs"][0]
    if failure == "job":
        job["conclusion"] = "failure"
    elif failure == "status":
        job["status"] = "in_progress"
    elif failure == "step":
        job["steps"][0]["conclusion"] = "failure"
    elif failure == "sha":
        job["head_sha"] = "b" * 40
    else:
        jobs[0]["jobs"] = []
    result, outputs = _run_repair_step(tmp_path, run, jobs)

    assert result.returncode != 0
    assert outputs == ""


@pytest.mark.parametrize(
    ("run_id", "ref"),
    [("1; touch unexpected", "refs/heads/main"), ("123", "refs/heads/feature")],
)
def test_repair_rejects_invalid_inputs(tmp_path: Path, run_id: str, ref: str) -> None:
    """Reject malformed run IDs and repair requests outside main."""
    run, jobs = _publication_fixture()
    result, outputs = _run_repair_step(tmp_path, run, jobs, run_id=run_id, ref=ref)

    assert result.returncode != 0
    assert outputs == ""


def _release_notes_step() -> dict[str, Any]:
    workflow = _load_workflow("publish.yml")
    steps = workflow["jobs"]["check-version"]["steps"]
    step = next((item for item in steps if item.get("name") == "Validate release notes"), None)
    assert step is not None, "The release notes validation step is missing"
    return cast("dict[str, Any]", step)


def test_manual_release_validates_optional_notes_before_pypi() -> None:
    """Require manual release notes before the PyPI job can run."""
    workflow = _load_workflow("publish.yml")
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    release_notes = inputs.get("release_notes")
    assert release_notes is not None, "The release notes input is missing"
    assert release_notes["type"] == "string"
    assert release_notes["required"] == "false"

    validation = _release_notes_step()
    assert workflow["jobs"]["check-version"]["steps"][0] == validation
    assert validation["if"] == "${{ github.event_name == 'workflow_dispatch' }}"
    assert validation["env"]["RELEASE_NOTES"] == "${{ inputs.release_notes }}"
    assert "${{ inputs.release_notes }}" not in validation["run"]
    assert validation.get("continue-on-error", "false") != "true"
    build = workflow["jobs"]["build"]
    assert build["needs"] == "check-version"
    assert build["if"] == "needs.check-version.outputs.should_release == 'true'"
    publish = workflow["jobs"]["publish-pypi"]
    assert "check-version" in publish["needs"]
    assert publish.get("if", "") == ""


@pytest.mark.parametrize(("notes", "accepted"), [("", False), ("notes", True), ("\n", True)])
def test_manual_release_notes_validation(notes: str, *, accepted: bool) -> None:
    """Reject empty notes without changing nonempty notes."""
    step = _release_notes_step()
    result = subprocess.run(
        ["/bin/bash", "-e", "-o", "pipefail"],
        input=step["run"],
        cwd=ROOT,
        env={**os.environ, "RELEASE_NOTES": notes},
        capture_output=True,
        check=False,
        text=True,
    )

    assert (result.returncode == 0) is accepted


def _run_github_release_step(
    tmp_path: Path, event: str, notes: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    workflow = _load_workflow("publish.yml")
    steps = workflow["jobs"]["github-release"]["steps"]
    step = next(item for item in steps if item.get("name") == "Create git tag and GitHub Release")
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "package.tar.gz").write_bytes(b"")
    (dist / "package.whl").write_bytes(b"")
    gh_stub = r"""
  gh() {
    python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@"
  }
"""
    result = subprocess.run(
        ["/bin/bash", "-e", "-o", "pipefail"],
        input=gh_stub + step["run"],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REPOSITORY": "example/monobank-parser",
            "GITHUB_SHA": "a" * 40,
            "GH_TOKEN": "test-secret",
            "TAG": "v0.1.1",
            "RELEASE_NOTES": notes,
        },
        capture_output=True,
        check=False,
        text=True,
    )
    assert "test-secret" not in result.stdout + result.stderr
    args = cast("list[str]", json.loads(result.stdout)) if result.returncode == 0 else []
    return result, args


def _expected_release_arguments() -> list[str]:
    return [
        "release",
        "create",
        "v0.1.1",
        "dist/package.tar.gz",
        "dist/package.whl",
        "--repo",
        "example/monobank-parser",
        "--target",
        "a" * 40,
        "--title",
        "v0.1.1",
    ]


@pytest.mark.parametrize(
    "notes", ["\"quoted\" and 'quoted'\nsecond line\n\n", "--generate-notes", "Україна\r\nline\n"]
)
def test_manual_release_passes_exact_notes(tmp_path: Path, notes: str) -> None:
    """Pass the supplied notes as one unchanged argument."""
    workflow = _load_workflow("publish.yml")
    steps = workflow["jobs"]["github-release"]["steps"]
    step = next(item for item in steps if item.get("name") == "Create git tag and GitHub Release")
    assert step["env"].get("RELEASE_NOTES") == "${{ inputs.release_notes }}"
    assert "${{ inputs.release_notes }}" not in step["run"]
    result, args = _run_github_release_step(tmp_path, "workflow_dispatch", notes)

    assert result.returncode == 0, result.stderr
    assert args == [*_expected_release_arguments(), "--notes", notes]


def test_manual_release_notes_cannot_execute_shell_code(tmp_path: Path) -> None:
    """Treat shell syntax in release notes as literal text."""
    marker = tmp_path / "unexpected"
    notes = f'quoted "text"\n$(touch "{marker}")\n`${{GITHUB_SHA}}`\n\n'
    result, args = _run_github_release_step(tmp_path, "workflow_dispatch", notes)

    assert result.returncode == 0, result.stderr
    assert args == [*_expected_release_arguments(), "--notes", notes]
    assert not marker.exists()


def test_push_release_still_generates_notes(tmp_path: Path) -> None:
    """Keep generated notes for push-triggered releases."""
    result, args = _run_github_release_step(tmp_path, "push", "unused notes")

    assert result.returncode == 0, result.stderr
    assert args == [*_expected_release_arguments(), "--generate-notes"]


def test_image_repair_cannot_create_a_github_release() -> None:
    """Keep image repair independent of the release job."""
    jobs = _load_workflow("publish.yml")["jobs"]
    assert jobs["check-version"]["if"] == (
        "${{ github.event_name != 'workflow_dispatch' || inputs.repair_run_id == '' }}"
    )
    assert set(jobs["github-release"]["needs"]) == {"check-version", "publish-pypi"}
    assert jobs["github-release"]["if"] == "needs.check-version.outputs.tag_exists == 'false'"
    assert jobs["publish-pypi"].get("if", "") == ""
    assert jobs["repair-image"]["needs"] == "prepare-image-repair"
