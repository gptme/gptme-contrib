"""``--cache-dir``: same pages, less work."""

import hashlib
import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_dashboard import generate as gen
from gptme_dashboard.cli import main
from gptme_dashboard.render_cache import RenderCache


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "lessons" / "a").mkdir(parents=True)
    (ws / "tasks").mkdir()
    (ws / "README.md").write_text("# Räksmörgås\n\n```python\nprint(1)\n```\n", encoding="utf-8")
    for n in range(3):
        (ws / "lessons" / "a" / f"l{n}.md").write_text(f"# Lesson {n}\n\n- see [x](l0.md)\n")
        (ws / "tasks" / f"t{n}.md").write_text(f"---\nstate: todo\n---\n# Task {n}\n\ntext\n")
    return ws


def build(ws: Path, out: Path, *args: str) -> dict[str, bytes]:
    cmd = ["generate", "--workspace", str(ws), "--output", str(out), "--base-url", "-", *args]
    result = CliRunner().invoke(main, cmd, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return {str(p.relative_to(out)): p.read_bytes() for p in out.rglob("*") if p.is_file()}


@pytest.fixture
def rendered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The texts that were really rendered, in order."""
    texts: list[str] = []
    real = gen._render_markdown
    monkeypatch.setattr(gen, "_render_markdown", lambda t: (texts.append(t), real(t))[1])
    return texts


def test_same_pages_without_with_empty_and_with_full_cache(
    workspace: Path, tmp_path: Path, rendered: list[str]
) -> None:
    cache = tmp_path / "deep" / "cache"
    plain = build(workspace, tmp_path / "o1")
    assert build(workspace, tmp_path / "o2", "--cache-dir", str(cache)) == plain
    rendered.clear()
    assert build(workspace, tmp_path / "o3", "--cache-dir", str(cache)) == plain
    assert rendered == []


def test_only_the_changed_page_is_rendered(
    workspace: Path, tmp_path: Path, rendered: list[str]
) -> None:
    cache = tmp_path / "cache"
    build(workspace, tmp_path / "o1", "--cache-dir", str(cache))
    before = {p.name for p in cache.iterdir()}
    keep = cache / "notes.txt"
    keep.write_text("not ours")
    (workspace / "lessons" / "a" / "l1.md").write_text("# Lesson 1\n\nnew words\n")
    rendered.clear()
    got = build(workspace, tmp_path / "o2", "--cache-dir", str(cache))
    assert len(set(rendered)) == 1 and "new words" in rendered[0]
    assert got == build(workspace, tmp_path / "o3")
    after = {p.name for p in cache.iterdir()} - {keep.name}
    assert keep.exists()  # only entries are deleted
    assert len(after) == len(before) and len(before - after) == 1  # and the old one is


@pytest.mark.parametrize(
    "damage",
    [
        b"",
        b"garbage",
        b"0" * 64 + b"\n<script>x</script>",
        hashlib.sha256(b"\xff").hexdigest().encode() + b"\n\xff",
    ],
)
def test_a_damaged_entry_is_rendered_again(
    workspace: Path, tmp_path: Path, rendered: list[str], damage: bytes
) -> None:
    cache = tmp_path / "cache"
    plain = build(workspace, tmp_path / "o1", "--cache-dir", str(cache))
    for entry in cache.iterdir():
        entry.write_bytes(damage)
    assert build(workspace, tmp_path / "o2", "--cache-dir", str(cache)) == plain
    rendered.clear()
    assert build(workspace, tmp_path / "o3", "--cache-dir", str(cache)) == plain
    assert rendered == []  # the damaged ones were written again


def test_foreign_html_is_cleaned_before_it_is_kept(workspace: Path, tmp_path: Path) -> None:
    (workspace / "README.md").write_text("# Hi\n\n<script>alert(1)</script><b>ok</b>\n")
    cache = tmp_path / "cache"
    build(workspace, tmp_path / "o1", "--cache-dir", str(cache))
    kept = b"".join(p.read_bytes() for p in cache.iterdir())
    assert b"<script" not in kept and b"<b>ok</b>" in kept


def test_a_change_in_the_code_or_a_library_empties_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def render(text: str) -> str:
        calls.append(text)
        return f"<p>{text}</p>"

    RenderCache(tmp_path, b"code 1").render("x", render)
    RenderCache(tmp_path, b"code 1").render("x", render)
    assert len(calls) == 1
    RenderCache(tmp_path, b"code 2").render("x", render)  # e.g. sanitize_html allows less
    assert len(calls) == 2
    monkeypatch.setattr("gptme_dashboard.render_cache.version", lambda name: "0")
    RenderCache(tmp_path, b"code 1").render("x", render)
    assert len(calls) == 3
    monkeypatch.setattr("gptme_dashboard.render_cache.sys.version", "3.99")
    RenderCache(tmp_path, b"code 1").render("x", render)
    assert len(calls) == 4


def test_a_lexer_plugin_installed_or_removed_empties_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def render(text: str) -> str:
        calls.append(text)
        return f"<p>{text}</p>"

    class Plugin:
        name, value, dist = "mylang", "myplugin.lexer:MyLexer", None

    RenderCache(tmp_path, b"code").render("x", render)
    monkeypatch.setattr("gptme_dashboard.render_cache.entry_points", lambda group: [Plugin()])
    RenderCache(tmp_path, b"code").render("x", render)  # a plugin appeared
    assert len(calls) == 2
    RenderCache(tmp_path, b"code").render("x", render)
    assert len(calls) == 2


def test_a_full_disk_costs_time_not_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("gptme_dashboard.render_cache.os.replace", full)
    cache = RenderCache(tmp_path, b"")
    assert [cache.render(t, str.upper) for t in ("a", "b")] == ["A", "B"]
    assert list(tmp_path.iterdir()) == []
    assert caplog.text.count("No space left") == 1


def test_the_next_build_without_a_cache_does_not_use_it(workspace: Path, tmp_path: Path) -> None:
    gen.generate(workspace, tmp_path / "o", base_url="-", cache_dir=tmp_path / "cache")
    assert gen._render_cache.get() is None


def test_a_folder_that_cannot_be_made_costs_time_not_the_build(
    workspace: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "file").write_text("")
    plain = build(workspace, tmp_path / "o1")
    got = build(workspace, tmp_path / "o2", "--cache-dir", str(tmp_path / "file" / "cache"))
    assert got == plain
    assert caplog.text.count("Rendered pages are not kept") == 1


def test_leftovers_of_killed_builds_go_after_a_day(tmp_path: Path) -> None:
    old, new, other = (tmp_path / n for n in ("render-a.tmp", "render-b.tmp", "mine.tmp"))
    for path in (old, new, other):
        path.write_text("half")
    for path in (old, other):
        os.utime(path, (0, 0))
    RenderCache(tmp_path, b"").prune()
    assert not old.exists() and new.exists() and other.exists()


def test_a_file_another_build_just_renamed_does_not_stop_the_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unused = tmp_path / f"{'0' * 64}.html"
    unused.write_text("old")
    listing = [tmp_path / "render-gone.tmp", unused]
    monkeypatch.setattr(Path, "iterdir", lambda self: iter(listing))
    RenderCache(tmp_path, b"").prune()
    assert not unused.exists()
