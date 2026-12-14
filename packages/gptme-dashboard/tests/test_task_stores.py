"""Source provenance and dependency isolation for task overlays."""

import os
import unicodedata
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_dashboard.cli import main
from gptme_dashboard.generate import generate
from gptme_dashboard.task_stores import (
    build_dependency_maps,
    reject_casefolded_task_id_collisions,
    resolve_dependency_links,
)


def _write_case_differing_task_files(directory: Path) -> bool:
    """Write Deploy.md and deploy.md. Return False when the FS collapses them."""
    (directory / "Deploy.md").write_text("---\nstate: active\n---\n# Deploy\n")
    (directory / "deploy.md").write_text("---\nstate: active\n---\n# deploy\n")
    return {p.name for p in directory.glob("*.md")} == {"Deploy.md", "deploy.md"}


def test_ambient_stores_do_not_replace_workspace_tasks(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    (workspace / "tasks").mkdir(parents=True)
    (workspace / "tasks/local.md").write_text("---\nstate: active\n---\n# Local\n")
    other = tmp_path / "private"
    other.mkdir()
    (other / "secret.md").write_text("---\nstate: active\n---\n# Private\n")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"private={other}")
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    data = generate(workspace, tmp_path / "site")
    assert [t["id"] for t in data["tasks"]] == ["local"]
    assert "Private" not in (tmp_path / "site/index.html").read_text()


@pytest.mark.parametrize("html", [False, True])
def test_cli_store_opt_in(tmp_path, monkeypatch, html):
    import json

    workspace = tmp_path / "ws"
    workspace.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (other / "remote.md").write_text("---\nstate: active\n---\n# Remote\n")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"other={other}")
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    args = ["generate", "--workspace", str(workspace), "--task-stores-from-env", "--json"]
    if html:
        args += ["--output", str(tmp_path / "site")]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert [t["store"] for t in json.loads(result.stdout)["tasks"]] == ["other"]
    if html:
        assert (tmp_path / "site/tasks/other/remote.html").exists()


@pytest.mark.parametrize("external", [False, True])
def test_store_source_links_only_for_workspace_files(tmp_path, monkeypatch, external):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    directory = (tmp_path if external else workspace) / "store"
    directory.mkdir()
    (directory / "deploy.md").write_text("---\nstate: active\n---\n# Deploy\n[Notes](notes.md)\n")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={directory}")
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.setattr(
        "gptme_dashboard.generate.detect_github_url", lambda _: "https://github.com/example/work"
    )
    output = tmp_path / "site"
    data = generate(workspace, output, task_stores_from_env=True)
    task = data["tasks"][0]
    detail = (output / "tasks/work/deploy.html").read_text()
    if external:
        assert task["path"] == ""
        assert not task.get("gh_url")
        assert "View on GitHub" not in detail
        assert "/blob/HEAD/tasks/work/" not in detail
    else:
        assert task["path"] == "store/deploy.md"
        assert task["gh_url"].endswith("/blob/HEAD/store/deploy.md")
        assert "/blob/HEAD/store/notes.md" in detail


@pytest.mark.parametrize("reverse", [False, True])
def test_missing_local_dependency_never_selects_another_store(reverse):
    tasks = [
        {"id": "build", "store": store, "page_url": f"tasks/{store}/build.html"}
        for store in ("work", "oss")
    ]
    if reverse:
        tasks.reverse()
    urls, by_store = build_dependency_maps(tasks)
    task = {"store": "personal", "depends": ["build", "work:build"]}
    links = resolve_dependency_links(task, "../../", urls, by_store, {"build": "wrong-repo"})
    assert links == {"build": "", "work:build": "../../tasks/work/build.html"}
    task["store"] = "oss"
    assert (
        resolve_dependency_links(task, "../../", urls, by_store, {})["build"]
        == "../../tasks/oss/build.html"
    )


def test_single_store_dependency_resolution_still_works():
    urls, by_store = build_dependency_maps(
        [{"id": "build", "store": "", "page_url": "tasks/build.html"}]
    )
    assert resolve_dependency_links(
        {"depends": ["build", "archived"]}, "../", urls, by_store, {"archived": "source"}
    ) == {"build": "../tasks/build.html", "archived": "source"}


@pytest.mark.parametrize("git_entry", ["directory", "file"])
def test_nested_repository_does_not_get_parent_source_links(tmp_path, monkeypatch, git_entry):
    workspace = tmp_path / "ws"
    nested = workspace / "vendor/project"
    directory = nested / "tasks"
    directory.mkdir(parents=True)
    if git_entry == "directory":
        (nested / ".git").mkdir()
    else:
        (nested / ".git").write_text("gitdir: ../../.git/modules/project\n")
    (directory / "deploy.md").write_text("---\nstate: active\n---\n# Deploy\n[Notes](notes.md)\n")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={directory}")
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.setattr(
        "gptme_dashboard.generate.detect_github_url", lambda _: "https://github.com/example/work"
    )
    output = tmp_path / "site"
    data = generate(workspace, output, task_stores_from_env=True)
    assert data["tasks"][0]["path"] == ""
    assert not data["tasks"][0].get("gh_url")
    assert "/blob/HEAD/vendor/" not in (output / "tasks/work/deploy.html").read_text()


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("layout", ["symlink", "submodule"])
def test_single_store_preserves_logical_source_paths(tmp_path, monkeypatch, fallback, layout):
    import sys

    from gptme_dashboard.generate import build_page_map, scan_tasks

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tasks = workspace / "tasks"
    if layout == "symlink":
        external = tmp_path / "external"
        external.mkdir()
        tasks.symlink_to(external, target_is_directory=True)
    else:
        tasks.mkdir()
        (tasks / ".git").write_text("gitdir: ../.git/modules/tasks\n")
    (tasks / "deploy.md").write_text("---\nstate: active\n---\n# Deploy\n[Notes](notes.md)\n")
    monkeypatch.setattr(
        "gptme_dashboard.generate.detect_github_url", lambda _: "https://github.com/example/work"
    )
    scanned = scan_tasks(workspace)
    assert scanned[0]["path"] == "tasks/deploy.md"
    output = tmp_path / "site"
    data = generate(workspace, output)
    assert data["tasks"][0]["gh_url"].endswith("/blob/HEAD/tasks/deploy.md")
    assert build_page_map(data)["tasks/deploy.md"] == "tasks/deploy.html"
    assert "/blob/HEAD/tasks/notes.md" in (output / "tasks/deploy.html").read_text()


def test_casefold_task_ids_are_rejected_per_store():
    with pytest.raises(ValueError, match=r"task id 'deploy' collides with 'Deploy'"):
        reject_casefolded_task_id_collisions(
            [
                {"id": "Deploy", "store": ""},
                {"id": "deploy", "store": ""},
            ]
        )
    with pytest.raises(ValueError, match=r"in store 'work'"):
        reject_casefolded_task_id_collisions(
            [
                {"id": "Deploy", "store": "work"},
                {"id": "deploy", "store": "work"},
            ]
        )


def test_casefold_task_ids_in_different_stores_are_kept():
    reject_casefolded_task_id_collisions(
        [
            {"id": "Deploy", "store": "work"},
            {"id": "deploy", "store": "personal"},
            {"id": "Inbox", "store": ""},
        ]
    )


def test_nfc_nfd_task_ids_are_rejected_per_store():
    nfc = unicodedata.normalize("NFC", "café")
    nfd = unicodedata.normalize("NFD", "café")
    assert nfc != nfd
    assert nfc.casefold() != nfd.casefold()
    with pytest.raises(ValueError, match="collides with"):
        reject_casefolded_task_id_collisions(
            [
                {"id": nfc, "store": ""},
                {"id": nfd, "store": ""},
            ]
        )
    reject_casefolded_task_id_collisions(
        [
            {"id": nfc, "store": "work"},
            {"id": nfd, "store": "personal"},
        ]
    )


def test_casefold_then_nfc_greek_iota_ids_are_rejected():
    # ΐ (U+0390) vs Ϊ + combining acute (U+03AA U+0301). NFC then casefold
    # leaves these unequal; a second NFC merges them.
    composed = "\u0390"
    decomposed_capital = "\u03aa\u0301"
    nfc_cf = unicodedata.normalize("NFC", composed).casefold()
    nfc_cf_other = unicodedata.normalize("NFC", decomposed_capital).casefold()
    assert nfc_cf != nfc_cf_other
    with pytest.raises(ValueError, match="collides with"):
        reject_casefolded_task_id_collisions(
            [
                {"id": composed, "store": ""},
                {"id": decomposed_capital, "store": ""},
            ]
        )


@pytest.mark.parametrize("fallback", [False, True])
def test_casefold_task_ids_are_rejected_at_scan(tmp_path, monkeypatch, fallback):
    import sys

    from gptme_dashboard.generate import scan_tasks

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    workspace = tmp_path / "ws"
    tasks_dir = workspace / "tasks"
    tasks_dir.mkdir(parents=True)
    if not _write_case_differing_task_files(tasks_dir):
        pytest.skip("filesystem is case-insensitive; cannot create case-differing task ids")
    with pytest.raises(ValueError, match="collides with"):
        scan_tasks(workspace)


@pytest.mark.parametrize("fallback", [False, True])
def test_casefold_task_ids_do_not_overwrite_pages(tmp_path, monkeypatch, fallback):
    import sys

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tasks_dir = workspace / "tasks"
    tasks_dir.mkdir()
    if not _write_case_differing_task_files(tasks_dir):
        pytest.skip("filesystem is case-insensitive; cannot create case-differing task ids")
    output = tmp_path / "site"
    with pytest.raises(ValueError, match="collides with"):
        generate(workspace, output)
    assert not list(output.rglob("*.html"))


@pytest.mark.parametrize("fallback", [False, True])
def test_mixed_case_distinct_task_ids_are_kept(tmp_path, monkeypatch, fallback):
    import sys

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tasks_dir = workspace / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "Deploy.md").write_text("---\nstate: active\n---\n# Deploy\n")
    (tasks_dir / "Inbox.md").write_text("---\nstate: active\n---\n# Inbox\n")
    output = tmp_path / "site"
    data = generate(workspace, output)
    assert sorted(t["id"] for t in data["tasks"]) == ["Deploy", "Inbox"]
    assert (output / "tasks/Deploy.html").exists()
    assert (output / "tasks/Inbox.html").exists()


@pytest.mark.parametrize("fallback", [False, True])
def test_same_casefold_task_id_in_different_stores_still_generates(tmp_path, monkeypatch, fallback):
    import sys

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    work = tmp_path / "a"
    personal = tmp_path / "b"
    work.mkdir()
    personal.mkdir()
    (work / "Deploy.md").write_text("---\nstate: active\n---\n# Work Deploy\n")
    (personal / "deploy.md").write_text("---\nstate: active\n---\n# Personal deploy\n")
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={work}{os.pathsep}personal={personal}")
    output = tmp_path / "site"
    data = generate(workspace, output, task_stores_from_env=True)
    assert {(t["store"], t["id"]) for t in data["tasks"]} == {
        ("work", "Deploy"),
        ("personal", "deploy"),
    }
    assert (output / "tasks/work/Deploy.html").exists()
    assert (output / "tasks/personal/deploy.html").exists()


@pytest.mark.parametrize("html", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_cli_casefold_task_id_collision_is_usage_error(tmp_path, monkeypatch, html, fallback):
    import sys

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    workspace = tmp_path / "ws"
    tasks_dir = workspace / "tasks"
    tasks_dir.mkdir(parents=True)
    if not _write_case_differing_task_files(tasks_dir):
        pytest.skip("filesystem is case-insensitive; cannot create case-differing task ids")
    args = ["generate", "--workspace", str(workspace), "--json"]
    if html:
        args += ["--output", str(tmp_path / "site")]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2, result.output
    assert "Error:" in result.output
    assert "Traceback" not in result.output
    assert "collides with" in result.output


@pytest.mark.parametrize("fallback", [False, True])
def test_casefold_store_names_are_rejected_at_discovery(tmp_path, monkeypatch, fallback):
    import sys

    from gptme_dashboard.generate import scan_tasks

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    work = tmp_path / "a"
    other = tmp_path / "b"
    work.mkdir()
    other.mkdir()
    (work / "deploy.md").write_text("---\nstate: active\n---\n# Work deploy\n")
    (other / "deploy.md").write_text("---\nstate: active\n---\n# work deploy\n")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"Work={work}{os.pathsep}work={other}")
    with pytest.raises(ValueError, match="collides with"):
        scan_tasks(tmp_path, task_stores_from_env=True)


@pytest.mark.parametrize("fallback", [False, True])
def test_casefold_store_names_do_not_overwrite_pages(tmp_path, monkeypatch, fallback):
    import sys

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    work = tmp_path / "a"
    other = tmp_path / "b"
    work.mkdir()
    other.mkdir()
    (work / "deploy.md").write_text("---\nstate: active\n---\n# Work deploy\n")
    (other / "deploy.md").write_text("---\nstate: active\n---\n# work deploy\n")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"Work={work}{os.pathsep}work={other}")
    output = tmp_path / "site"
    with pytest.raises(ValueError, match="collides with"):
        generate(workspace, output, task_stores_from_env=True)
    assert not list(output.rglob("*.html"))


@pytest.mark.parametrize("fallback", [False, True])
def test_mixed_case_distinct_store_names_are_kept(tmp_path, monkeypatch, fallback):
    import sys

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    work = tmp_path / "WorkTasks"
    personal = tmp_path / "personalTasks"
    work.mkdir()
    personal.mkdir()
    (work / "deploy.md").write_text("---\nstate: active\n---\n# Deploy\n")
    (personal / "inbox.md").write_text("---\nstate: active\n---\n# Inbox\n")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"Work={work}{os.pathsep}personal={personal}")
    output = tmp_path / "site"
    data = generate(workspace, output, task_stores_from_env=True)
    assert sorted(t["store"] for t in data["tasks"]) == ["Work", "personal"]
    assert (output / "tasks/Work/deploy.html").exists()
    assert (output / "tasks/personal/inbox.html").exists()


@pytest.mark.parametrize("html", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_cli_casefold_store_collision_is_usage_error(tmp_path, monkeypatch, html, fallback):
    import sys

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    work = tmp_path / "a"
    other = tmp_path / "b"
    work.mkdir()
    other.mkdir()
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"Work={work}{os.pathsep}work={other}")
    args = ["generate", "--workspace", str(tmp_path), "--task-stores-from-env", "--json"]
    if html:
        args += ["--output", str(tmp_path / "site")]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2, result.output
    assert "Error:" in result.output
    assert "Traceback" not in result.output
    assert "collides with" in result.output


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize(
    "name",
    [
        "my store",
        "work#1",
        "index.html",
        "INDEX.HTML",
        "Index.html",
        "work.",
        "foo..",
        "CON",
        "nul",
        "aux",
        "COM0",
        "COM1",
        "lpt0",
        "lpt9",
        "nul.x",
        "lpt0.x",
    ],
)
def test_invalid_empty_store_is_rejected_at_discovery(tmp_path, monkeypatch, fallback, name):
    import sys

    from gptme_dashboard.generate import scan_tasks

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"{name}={tmp_path / 'missing'}")
    with pytest.raises(ValueError, match="invalid task store name"):
        scan_tasks(tmp_path, task_stores_from_env=True)


@pytest.mark.parametrize("name", ["console", "COM10", "printer", "nullish"])
def test_win32_device_prefix_is_not_overmatched(name):
    from gptme_dashboard.task_stores import validate_store_name

    validate_store_name(name)


@pytest.mark.parametrize("html", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("config", ["my store={dir}", "malformed", "work={dir}:work={dir}"])
def test_cli_invalid_store_configuration_is_usage_error(
    tmp_path, monkeypatch, html, fallback, config
):
    import sys

    if fallback:
        monkeypatch.setitem(sys.modules, "gptodo.utils", None)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.setenv("GPTODO_TASKS_PATH", config.format(dir=tmp_path))
    args = ["generate", "--workspace", str(tmp_path), "--task-stores-from-env", "--json"]
    if html:
        args += ["--output", str(tmp_path / "site")]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2, result.output
    assert "Error:" in result.output
    assert "Traceback" not in result.output
    assert "GPTODO_TASKS_PATH" in result.output or "invalid task store name" in result.output


def test_qualified_dependency_cannot_be_shadowed_by_local_colon_id():
    tasks = [
        {"id": "work:deploy", "store": "personal", "page_url": "tasks/personal/work:deploy.html"},
        {"id": "deploy", "store": "work", "page_url": "tasks/work/deploy.html"},
        {
            "id": "missing:deploy",
            "store": "personal",
            "page_url": "tasks/personal/missing:deploy.html",
        },
    ]
    urls, by_store = build_dependency_maps(tasks)
    links = resolve_dependency_links(
        {"store": "personal", "depends": ["work:deploy", "missing:deploy"]},
        "../../",
        urls,
        by_store,
        {},
    )
    assert links == {"work:deploy": "../../tasks/work/deploy.html", "missing:deploy": ""}
