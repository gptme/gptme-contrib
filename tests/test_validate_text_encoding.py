"""Tests for the pre-commit check on read_text/write_text encodings."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).parent.parent
    / "scripts/precommit/validators/validate_text_encoding.py"
)
spec = importlib.util.spec_from_file_location("validate_text_encoding", SCRIPT)
assert spec and spec.loader
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)


@pytest.mark.parametrize(
    "call",
    [
        "self.state.read_text()",
        "f(x).read_text(errors='replace')",
        "tmp.write_text(data)",
        "tmp.write_text(\n    json.dumps(data),\n)",
        "tmp.write_text(data=json.dumps(data))",
    ],
)
def test_missing_encoding_is_reported(call: str) -> None:
    assert len(validator.missing_encoding(call)) == 1


@pytest.mark.parametrize(
    "call",
    [
        "p.read_text(encoding='utf-8')",
        "p.read_text('utf-8')",
        "p.write_text(data, encoding='utf-8')",
        "p.write_text(data, 'utf-8')",
        "p.write_text(data=data, encoding='utf-8')",
        "p.write_text(data, **options)",
        "p.write_text(*args)",
        "p.read_text(*args)",
        "write_text(target, html)",
        "p.read_bytes()",
    ],
)
def test_other_calls_pass(call: str) -> None:
    assert validator.missing_encoding(call) == []


def test_main_names_the_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("# é\np.read_text()\n", encoding="utf-8")
    assert validator.main([str(bad)]) == 1
    assert f"{bad}:2:" in capsys.readouterr().out
    bad.write_text("p.read_text(encoding='utf-8')\n", encoding="utf-8")
    assert validator.main([str(bad)]) == 0


def test_main_skips_files_it_cannot_parse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "broken.py"
    broken.write_text("def (:\n", encoding="utf-8")
    latin1 = tmp_path / "latin1.py"
    # Undeclared latin-1 in code (a comment alone still parses from bytes).
    latin1.write_bytes(b'x = "caf\xe9"\n')
    bad = tmp_path / "bad.py"
    bad.write_text("p.read_text()\n", encoding="utf-8")
    assert validator.main([str(broken), str(latin1), str(bad)]) == 1
    captured = capsys.readouterr()
    assert f"{bad}:1:" in captured.out
    assert "broken.py: skipped" in captured.err and "latin1.py: skipped" in captured.err


@pytest.mark.parametrize(
    "content",
    [
        b"\xef\xbb\xbfp.read_text()\n",
        b"# -*- coding: latin-1 -*-\n# caf\xe9\np.read_text()\n",
    ],
    ids=["utf8-bom", "latin1-cookie"],
)
def test_bom_and_coding_cookie_files_are_checked(
    tmp_path: Path, content: bytes
) -> None:
    source = tmp_path / "src.py"
    source.write_bytes(content)
    assert validator.main([str(source)]) == 1
