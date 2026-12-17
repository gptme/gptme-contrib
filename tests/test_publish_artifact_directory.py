"""Publishing must consume the directory uv build actually writes to."""

import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_publish_build_uses_package_local_dist() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())
    steps = workflow["jobs"]["build"]["steps"]
    build = next(step for step in steps if step.get("name") == "Build package")
    upload = next(step for step in steps if step.get("name") == "Upload dist")
    publish_steps = workflow["jobs"]["publish"]["steps"]
    publish = next(s for s in publish_steps if s.get("name") == "Publish to PyPI")
    download = next(s for s in publish_steps if s.get("name") == "Download dist")
    # The artifact leaves the package-local dist and lands in ./dist, which is
    # where `uv publish` looks from the publish job's working directory.
    assert upload["with"]["path"] == build["working-directory"] + "/dist/*"
    assert download["with"]["path"] == "dist"
    assert "working-directory" not in publish
    # dist is captured before the smoke step runs dependency code that could
    # rewrite it; a smoke failure fails the build job and skips publish.
    names = [step.get("name") for step in steps]
    assert names.index("Upload dist") < names.index("Smoke-test the built wheel")
    args = shlex.split(build["run"])
    # In a uv workspace, bare `uv build` defaults to the workspace-root dist,
    # whereas `uv publish` searches dist relative to its working directory.
    assert "--out-dir" in args, "build must override uv's workspace-root dist default"
    assert args[args.index("--out-dir") + 1] == "dist"
    assert shlex.split(publish["run"]) == [
        "uv",
        "publish",
        "--trusted-publishing",
        "always",
    ]


def test_only_publish_job_holds_the_oidc_token() -> None:
    """Build/smoke run third-party code; they must not be able to mint a token."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())["jobs"]
    assert "id-token" not in jobs["build"]["permissions"]
    assert "environment" not in jobs["build"]
    assert jobs["publish"]["permissions"]["id-token"] == "write"
    assert jobs["publish"]["needs"] == "build"
    # The publish job must not run any smoke-tested/third-party install step.
    names = [s.get("name") for s in jobs["publish"]["steps"]]
    assert "Smoke-test the built wheel" not in names
    assert "Build package" not in names
