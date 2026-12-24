"""Publishing must consume the directory uv build actually writes to."""

import re
import shlex
from pathlib import Path
from typing import Any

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
    # Hashes are recorded before the upload, and no smoke step runs in build.
    names = [step.get("name") for step in steps]
    assert names.index("Record dist hashes") < names.index("Upload dist")
    assert "Smoke-test the built wheel" not in names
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


def _jobs() -> dict[str, Any]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())
    jobs: dict[str, Any] = workflow["jobs"]
    return jobs


def test_only_publish_job_holds_the_oidc_token() -> None:
    """Build/smoke run third-party code; they must not be able to mint a token."""
    jobs = _jobs()
    assert "id-token" not in jobs["build"]["permissions"]
    assert "environment" not in jobs["build"]
    assert "environment" not in jobs["smoke"]
    assert jobs["publish"]["permissions"]["id-token"] == "write"
    # The publish job must not run any smoke-tested/third-party install step.
    names = [s.get("name") for s in jobs["publish"]["steps"]]
    assert "Smoke-test the built wheel" not in names
    assert "Build package" not in names


def test_smoke_job_is_permissionless_and_gates_publish() -> None:
    """The smoke install runs the unpinned dependency tree and can read the runner's
    Actions runtime token, so it must hold no permissions and sit off the build job."""
    jobs = _jobs()
    smoke = jobs["smoke"]
    assert smoke["permissions"] == {}
    assert smoke["needs"] == "build"
    assert "Smoke-test the built wheel" in [s.get("name") for s in smoke["steps"]]
    assert set(jobs["publish"]["needs"]) == {"build", "smoke"}
    for job in ("build", "smoke"):
        checkout = next(
            s
            for s in jobs[job]["steps"]
            if s.get("uses", "").startswith("actions/checkout")
        )
        assert checkout["with"]["persist-credentials"] is False


def test_publish_verifies_dist_hashes_before_upload() -> None:
    jobs = _jobs()
    assert "dist_sha256" in jobs["build"]["outputs"]
    steps = jobs["publish"]["steps"]
    names = [s.get("name") for s in steps]
    verify = next(s for s in steps if s.get("name", "").startswith("Verify dist"))
    assert "needs.build.outputs.dist_sha256" in verify["env"]["EXPECTED"]
    assert "sha256sum --check" in verify["run"]
    assert (
        names.index("Download dist")
        < names.index(verify["name"])
        < names.index("Publish to PyPI")
    )


def test_publish_steps_pin_setup_uv_and_avoid_inline_tag_values() -> None:
    jobs = _jobs()
    uv_pin = re.compile(r"astral-sh/setup-uv@[0-9a-f]{40}( #.*)?")
    artifact_pin = re.compile(r"actions/download-artifact@[0-9a-f]{40}( #.*)?")
    uv = next(s for s in jobs["publish"]["steps"] if s.get("name") == "Install uv")
    assert uv_pin.fullmatch(uv["uses"])
    smoke_uv = next(s for s in jobs["smoke"]["steps"] if s.get("name") == "Install uv")
    assert uv_pin.fullmatch(smoke_uv["uses"])
    publish_dl = next(
        s for s in jobs["publish"]["steps"] if s.get("name") == "Download dist"
    )
    assert artifact_pin.fullmatch(publish_dl["uses"])
    for job in ("build", "smoke"):
        for step in jobs[job]["steps"]:
            assert "steps.parse.outputs" not in step.get("run", ""), step.get("name")
