"""scan_lessons path handling: resolve each dir once, compute relative parts once."""

import os
from pathlib import Path


def _scan_tree(tmp_path):
    fm = "---\nmatch:\n  keywords:\n    - kw{0}\n---\n# T{0}\nbody\n"
    real = tmp_path / "real"
    (real / "archive").mkdir(parents=True)
    (real / "a.md").write_text(fm.format("a"))
    (real / "archive" / "b.md").write_text(fm.format("b-archived"))
    (real / "b.md").write_text(fm.format("b"))
    (real / "foo[1].md").write_text(fm.format("f"))
    (real / "archive" / "only.md").write_text(fm.format("o"))
    real2 = tmp_path / "real2"
    real2.mkdir()
    (real2 / "only.md").write_text(fm.format("o2"))
    (real2 / "c.md").write_text(fm.format("c"))
    (real2 / "alias.md").symlink_to(real / "a.md")
    (real2 / "dangling.md").symlink_to(tmp_path / "missing.md")
    (tmp_path / "linkdir").symlink_to(real, target_is_directory=True)
    return [real, real2, tmp_path / "linkdir", tmp_path / "absent"]


def test_scan_lessons_symlinks_archive_and_dedup(tmp_path, monkeypatch):
    from gptme_rag.lesson_matcher import clear_scan_cache, scan_lessons

    monkeypatch.setenv("GPTME_LESSON_SCAN_CACHE", "off")
    clear_scan_cache()
    dirs = _scan_tree(tmp_path)
    got = scan_lessons(dirs)
    names = sorted(Path(item["path"]).name for item in got)
    # a/b/foo[1] from real; c from real2 (alias.md is the same file as real/a.md,
    # only.md is shadowed by real/archive/only.md); linkdir is the same dir again.
    assert names == ["a.md", "b.md", "c.md", "foo[1].md"]
    assert all(Path(item["path"]).is_absolute() for item in got)


def test_dir_realpath_matches_path_resolve(tmp_path):
    from gptme_rag.lesson_matcher import _DirRealpath

    resolve = _DirRealpath()
    for d in _scan_tree(tmp_path)[:3]:
        for f in sorted(d.rglob("*.md")):
            assert resolve(f) == str(f.resolve()), f


def test_scan_lessons_resolves_each_dir_once(tmp_path, monkeypatch):
    from gptme_rag.lesson_matcher import clear_scan_cache, scan_lessons

    monkeypatch.setenv("GPTME_LESSON_SCAN_CACHE", "off")
    clear_scan_cache()
    d = tmp_path / "lessons"
    d.mkdir()
    for i in range(40):
        (d / f"l{i}.md").write_text(f"---\nmatch:\n  keywords:\n    - k{i}\n---\n# T\n")
    calls: list[str] = []
    real = os.path.realpath

    def counting(p, **kw):
        calls.append(os.fspath(p))
        return real(p, **kw)

    monkeypatch.setattr(os.path, "realpath", counting)
    assert len(scan_lessons([d])) == 40
    assert len(calls) <= 3, calls
