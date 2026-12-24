"""Rule 1c keys each diff section by the same path as ``touched_files``."""

from __future__ import annotations

import pytest
from gptme_review import writer
from gptme_review.sweep import sweep_identity


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def test_visual_rule_keys_c_quoted_paths(alice_io):
    """A path Git C-quotes must be keyed like ``touched_files`` (rule 1c).

    gptme-contrib#3576: ``+++ "b/web/components/B\\303\\274tton.tsx"`` was not
    recognised, the section was keyed under nothing, and the file was dropped.
    """
    w = writer.bind_io(alice_io)
    path = "web/src/components/Bütton.tsx"
    q = '"b/web/src/components/B\\303\\274tton.tsx"'
    diff = (
        f"diff --git {q.replace('b/', 'a/', 1)} {q}\n"
        f"--- {q.replace('b/', 'a/', 1)}\n+++ {q}\n"
        "@@ -1 +1 @@\n-<div className='a'/>\n+<div className='b'/>\n"
    )
    assert writer.split_file_sections(diff)[0].path == path  # touched_files' parser
    findings = w._check_visual_screenshot("", diff, [path])
    assert len(findings) == 1 and findings[0]["severity"] == "P1"


@pytest.mark.parametrize(
    ("path", "header"),
    [
        ("web/src/components/Button.tsx", "b/web/src/components/Button.tsx"),
        (
            "web/src/components/Bütton.tsx",
            '"b/web/src/components/B\\303\\274tton.tsx"',
        ),
    ],
)
def test_visual_rule_exempts_whole_file_deletions(alice_io, path, header):
    """Deleting a component renders nothing, so rule 1c must not fire.

    Measured FP gptme/gptme#4290; the section is keyed by its ``--- a/`` path
    since the post-image is ``/dev/null`` (erbot on gptme-contrib#3608).
    """
    w = writer.bind_io(alice_io)
    old = header.replace("b/", "a/", 1)
    diff = (
        f"diff --git {old} {header}\ndeleted file mode 100644\n"
        f"--- {old}\n+++ /dev/null\n"
        "@@ -1 +0,0 @@\n-<div className='a'/>\n"
    )
    assert writer.split_file_sections(diff)[0].path == path
    assert w._check_visual_screenshot("", diff, [path]) == []
