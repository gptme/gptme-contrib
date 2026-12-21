"""The roots check binds to the opened file, not to an earlier path check.

A path that passes ``_get_valid_files`` can be swapped for an escaping link
before ``Document.from_file`` opens it. The read must refuse that link.
"""

import errno
import os
from pathlib import Path

import pytest

from gptme_rag.indexing.document import Document, PathEscapedRootsError


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    root = (tmp_path / "root").resolve()
    root.mkdir()
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    (outside / "secret.txt").write_text("classified")
    return root, outside


def test_from_file_reads_a_file_inside_the_roots(tmp_path):
    root, _ = _tree(tmp_path)
    note = root / "note.txt"
    note.write_text("hello")

    docs = list(Document.from_file(note, allowed_roots=[root]))

    assert docs[0].content == "hello"


def test_from_file_refuses_a_leaf_swapped_for_an_escaping_link(tmp_path):
    root, outside = _tree(tmp_path)
    note = root / "note.txt"
    note.symlink_to(outside / "secret.txt")

    with pytest.raises(PathEscapedRootsError):
        list(Document.from_file(note, allowed_roots=[root]))


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="needs /proc/self/fd")
def test_from_file_refuses_a_parent_swapped_for_an_escaping_link(tmp_path):
    root, outside = _tree(tmp_path)
    (root / "sub").symlink_to(outside)

    with pytest.raises(PathEscapedRootsError):
        list(Document.from_file(root / "sub" / "secret.txt", allowed_roots=[root]))


def test_collect_documents_skips_a_file_swapped_after_the_path_check(tmp_path, indexer):
    root, outside = _tree(tmp_path)
    note = root / "note.txt"
    note.symlink_to(outside / "secret.txt")
    # Simulate the swap landing between the resolve-and-check and the open.
    indexer._get_valid_files = lambda *args, **kwargs: {note}  # type: ignore[method-assign]

    docs = indexer.collect_documents(note, allowed_roots=[root])

    assert docs == []


def test_collect_documents_skips_a_link_rejected_with_emlink(tmp_path, indexer, monkeypatch):
    """BSD ``O_NOFOLLOW`` fails with ``EMLINK``; the file must still be skipped."""
    root, outside = _tree(tmp_path)
    note = root / "note.txt"
    note.symlink_to(outside / "secret.txt")
    indexer._get_valid_files = lambda *args, **kwargs: {note}  # type: ignore[method-assign]
    real_open = os.open

    def bsd_open(path, flags, *args, **kwargs):
        if flags & os.O_NOFOLLOW and Path(path).is_symlink():
            raise OSError(errno.EMLINK, "Too many links", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", bsd_open)

    assert indexer.collect_documents(note, allowed_roots=[root]) == []
