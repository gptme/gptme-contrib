"""Document finding previews use the secret-redaction policy before truncation."""

import json

import pytest
from redact import redact
from redact.cli import main
from redact.sanitize_document import scan_document


@pytest.mark.parametrize("padding", ["", "context " * 3])
@pytest.mark.parametrize(
    "template, category, code",
    [
        ("<!-- author: {padding}{token} -->", "metadata_leak", 0),
        ('<a href="javascript:{padding}{token}">link</a>', "html_script", 2),
    ],
)
@pytest.mark.parametrize("output_flag", ["--json", "--report"])
def test_finding_previews_redact_secrets(
    tmp_path, capsys, padding, template, category, code, output_flag
):
    token = "ghp_" + "a" * 36
    text = template.format(padding=padding, token=token)
    assert token not in redact(text).redacted  # supported secret detector
    result = scan_document(text)
    finding = next(f for f in result.findings if f.category == category)
    assert token[:12] not in finding.preview
    assert "[REDACTED:" in finding.preview
    assert len(finding.preview.split(": ", 1)[1]) <= 62  # quoted 60-char sample
    assert result.input_chars == len(text)

    path = tmp_path / "document.md"
    path.write_text(text)
    assert main(["sanitize-doc", output_flag, str(path)]) == code
    captured = capsys.readouterr()
    assert token[:12] not in captured.out + captured.err
    assert "[REDACTED:" in captured.out
    if output_flag == "--json":
        assert json.loads(captured.out) == result.to_dict()


def test_benign_preview_remains_useful():
    result = scan_document("<!-- author: public documentation -->")
    assert result.findings[0].preview == "metadata_leak: 'author: public documentation'"
    assert result.findings[0].count == 1
    assert not result.blocked
