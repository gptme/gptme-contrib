"""Flat ``findings[]`` items that use an alternate body key are kept (#3570)."""

from gptme_review.core import parse_review


def _payload() -> str:
    return """
```json
{"findings": [
  {"file": "a.py", "line": 3, "severity": "P0", "message": "SQL injection in query()"},
  {"file": "a.py", "line": 9, "severity": "P1", "description": "Missing auth check"}
]}
```
"""


def test_flat_findings_message_and_description_are_kept():
    parsed = parse_review(_payload())
    assert parsed is not None
    findings, _summary = parsed
    assert [f["body"] for f in findings] == [
        "SQL injection in query()",
        "Missing auth check",
    ]
    assert [f["severity"] for f in findings] == ["P0", "P1"]


def test_flat_finding_with_only_blank_body_keys_is_still_dropped():
    parsed = parse_review(
        '```json\n{"findings": [{"body": "  ", "message": " ", "file": "a.py"}]}\n```'
    )
    assert parsed == ([], {"summary": "", "files": []})


def test_misplaced_files_change_row_is_not_a_finding():
    # A ``files[]`` change row nested under ``findings`` by mistake.
    parsed = parse_review(
        '```json\n{"findings": [{"path": "a.py", "description": "Adds foo()"}]}\n```'
    )
    assert parsed == ([], {"summary": "", "files": []})


def test_description_finding_with_path_and_severity_is_kept():
    parsed = parse_review(
        '```json\n{"findings": [{"path": "a.py", "severity": "P1",'
        ' "description": "Missing auth check"}]}\n```'
    )
    assert parsed is not None
    assert [f["body"] for f in parsed[0]] == ["Missing auth check"]


def test_description_finding_with_path_and_finding_only_keys_is_kept():
    # A real finding that drifted ``file`` to ``path`` and left out
    # ``severity`` still carries finding-only keys; it must not be dropped.
    parsed = parse_review(
        '```json\n{"findings": [{"path": "a.py",'
        ' "description": "Missing auth check in handler()", "class": "bug",'
        ' "quote": "def handler():"}]}\n```'
    )
    assert parsed is not None
    assert [f["body"] for f in parsed[0]] == ["Missing auth check in handler()"]
    assert [f["file"] for f in parsed[0]] == ["a.py"]
