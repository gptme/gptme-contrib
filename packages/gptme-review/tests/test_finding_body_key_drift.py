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
