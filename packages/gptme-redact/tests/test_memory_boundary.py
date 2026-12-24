"""Tests for the read-only memory-boundary auditor (slice 2.1).

Exercises the fixture workspace shipped in slice 1.1/1.2 of
``tasks/memory-boundary-auditor-5517.md`` and asserts the verdict contract in
``tests/fixtures/memory-boundary-auditor/verdict-spec.json``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from redact.memory_boundary import (
    CLASSIFICATIONS,
    CONFIDENCE_FLOOR,
    audit_workspace,
    classify_file,
    main,
    preview_migration,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "memory-boundary-auditor"
SPEC = json.loads((FIXTURE / "verdict-spec.json").read_text())


def _verdict_by_suffix(result, suffix: str):
    matches = [v for v in result.verdicts if v.path.endswith(suffix)]
    assert matches, f"no verdict for {suffix}: {[v.path for v in result.verdicts]}"
    return matches[0]


def test_fixture_and_spec_exist():
    assert FIXTURE.is_dir()
    assert SPEC["required"] == [
        "path",
        "classification",
        "confidence",
        "rationale",
        "provenance",
        "migration_preview",
    ]


def test_classifications_cover_the_four_categories():
    result = audit_workspace(FIXTURE)
    found = {v.classification for v in result.verdicts}
    assert found == set(CLASSIFICATIONS), found


def test_durable_project_memory():
    result = audit_workspace(FIXTURE)
    for suffix in ("project-memory/core-goal.md", "project-memory/archive-policy.md"):
        verdict = _verdict_by_suffix(result, suffix)
        assert verdict.classification == "durable_project_memory"
        assert verdict.migration_preview["action"] == "migrate_verbatim"
        assert verdict.confidence >= CONFIDENCE_FLOOR


def test_cache_is_dropped():
    verdict = _verdict_by_suffix(audit_workspace(FIXTURE), "cache/rag-results.md")
    assert verdict.classification == "cache"
    assert verdict.migration_preview["action"] == "drop"
    assert verdict.migration_preview["target_layer"] is None


def test_transcript_is_resumable_session_state():
    verdict = _verdict_by_suffix(audit_workspace(FIXTURE), "transcript-snippet.md")
    assert verdict.classification == "resumable_session_state"
    assert verdict.migration_preview["action"] == "migrate_if_session_active"


def test_secrets_are_refused_not_persisted():
    verdict = _verdict_by_suffix(audit_workspace(FIXTURE), "secrets-fixture.md")
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.migration_preview["target_layer"] is None
    assert verdict.confidence >= 0.9
    assert any("credential" in w for w in verdict.migration_preview["warnings"])


def test_layered_root_conflict_is_reported_and_resolved():
    result = audit_workspace(FIXTURE)
    conflict = next((c for c in result.conflicts if c["name"] == "shared-policy"), None)
    assert conflict is not None, result.conflicts

    project = _verdict_by_suffix(result, "conflicting-roots/project-layer.md")
    user = _verdict_by_suffix(result, "conflicting-roots/user-layer.md")

    assert project.classification == "durable_project_memory"
    assert user.classification == "durable_project_memory"
    assert project.provenance["layer"] == "project"
    assert user.provenance["layer"] == "user"
    assert conflict["resolved_layer"] == "project"
    # The conflict is durable information: both sides carry the collision warning.
    for verdict in (project, user):
        assert any("name collision" in w for w in verdict.migration_preview["warnings"])


def test_every_verdict_conforms_to_the_spec():
    result = audit_workspace(FIXTURE)
    assert result.verdicts
    for verdict in result.verdicts:
        payload = verdict.to_dict()
        for required in SPEC["required"]:
            assert required in payload, (verdict.path, required)
        assert payload["classification"] in SPEC["properties"]["classification"]["enum"]
        assert 0.0 <= payload["confidence"] <= 1.0
        assert (
            payload["provenance"]["layer"]
            in SPEC["properties"]["provenance"]["properties"]["layer"]["enum"]
        )
        for required in SPEC["properties"]["provenance"]["required"]:
            assert required in payload["provenance"], (verdict.path, required)
        assert (
            payload["migration_preview"]["action"]
            in SPEC["properties"]["migration_preview"]["properties"]["action"]["enum"]
        )


def test_read_only_audit_does_not_modify_files():
    before = {p: p.read_bytes() for p in FIXTURE.rglob("*") if p.is_file()}
    audit_workspace(FIXTURE)
    after = {p: p.read_bytes() for p in FIXTURE.rglob("*") if p.is_file()}
    assert before == after


def test_low_confidence_is_surfaced(tmp_path: Path):
    # A file with no boundary signal is refused, not silently classified.
    path = tmp_path / "notes.md"
    path.write_text("just a plain note with nothing distinctive\n")
    audit = audit_workspace(tmp_path)
    verdict = _verdict_by_suffix(audit, "notes.md")
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.confidence < CONFIDENCE_FLOOR
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.migration_preview["target_layer"] is None
    assert audit.to_dict()["summary"]["below_confidence_floor"] == ["notes.md"]

    preview = preview_migration(tmp_path)
    assert preview.safe_to_proceed is False
    assert [entry["path"] for entry in preview.actions["refuse"]] == ["notes.md"]
    assert preview.requires_operator == [
        {"path": "notes.md", "reason": "refused by classification"}
    ]


def test_unclassifiable_file_falls_back_to_refusal(tmp_path: Path):
    stray = tmp_path / "notes.md"
    stray.write_text("just a plain note with nothing distinctive\n")
    verdict = classify_file(stray, root=tmp_path)
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.confidence < CONFIDENCE_FLOOR
    assert any("operator" in w for w in verdict.migration_preview["warnings"])


def test_migration_preview_groups_actions():
    preview = preview_migration(FIXTURE)
    assert preview.to_dict()["dry_run"] is True
    assert {e["path"] for e in preview.actions["migrate_verbatim"]} >= {
        "workspace/project-memory/core-goal.md",
        "workspace/project-memory/archive-policy.md",
    }
    assert [e["path"] for e in preview.actions["drop"]] == [
        "workspace/cache/rag-results.md"
    ]
    assert [e["path"] for e in preview.actions["refuse"]] == [
        "workspace/secrets-fixture.md"
    ]


def test_migration_preview_blocks_on_secrets():
    preview = preview_migration(FIXTURE)
    assert preview.safe_to_proceed is False
    blocked = {item["path"] for item in preview.requires_operator}
    assert "workspace/secrets-fixture.md" in blocked
    assert any("refused" in item["reason"] for item in preview.requires_operator)


def test_migration_preview_preserves_conflict_resolution():
    preview = preview_migration(FIXTURE)
    conflict = next(c for c in preview.conflicts if c["name"] == "shared-policy")
    assert conflict["resolved_layer"] == "project"
    # Both files still preview as durable migrations; the conflict is information,
    # not a reason to silently drop the shadowed entry.
    migrated = {e["path"] for e in preview.actions["migrate_verbatim"]}
    assert "workspace/conflicting-roots/project-layer.md" in migrated
    assert "workspace/conflicting-roots/user-layer.md" in migrated


def test_migration_preview_is_read_only():
    before = {p: p.read_bytes() for p in FIXTURE.rglob("*") if p.is_file()}
    preview_migration(FIXTURE)
    after = {p: p.read_bytes() for p in FIXTURE.rglob("*") if p.is_file()}
    assert before == after


@pytest.mark.parametrize(
    "filename", ["README.md", "verdict-spec.md", "verdict-spec.json"]
)
@pytest.mark.parametrize("workspace_dir", ["", "workspace"])
@pytest.mark.parametrize("content", ["Durable goal.", "token=placeholder"])
def test_audit_does_not_exempt_documentation_filenames(
    tmp_path: Path, filename: str, workspace_dir: str, content: str
):
    project = tmp_path / workspace_dir / "project-memory"
    project.mkdir(parents=True)
    path = project / filename
    path.write_text(content)

    verdict = _verdict_by_suffix(audit_workspace(tmp_path), filename)
    assert verdict.path == str(path.relative_to(tmp_path))
    preview = preview_migration(tmp_path)
    if content == "token=placeholder":
        assert verdict.classification == "ambiguous_leakage"
        assert verdict.migration_preview["action"] == "refuse"
        assert preview.safe_to_proceed is False
        assert [item["path"] for item in preview.requires_operator] == [verdict.path]
    else:
        assert verdict.classification == "durable_project_memory"
        assert verdict.migration_preview["action"] == "migrate_verbatim"
        assert preview.safe_to_proceed is True


@pytest.mark.parametrize(
    "key",
    [
        "sk-proj-" + "Ab3_-" * 20,
        "sk-svcacct-" + "Ab3_-" * 20,
        "sk-ant-api03-" + "Ab3_-" * 20,
        "sk-ant-oat01-" + "Ab3_-" * 20,
        "sk-ant-ort01-" + "Ab3_-" * 20,
        "sk-ant-admin01-" + "Ab3_-" * 20,
        "github_pat_" + "A" * 22 + "_" + "b" * 59,
    ],
    ids=[
        "openai-project",
        "openai-service",
        "anthropic-api",
        "anthropic-access",
        "anthropic-refresh",
        "anthropic-admin",
        "github-finegrained",
    ],
)
def test_modern_keys_in_project_memory_are_refused(tmp_path: Path, key: str):
    project = tmp_path / "project-memory"
    project.mkdir()
    path = project / "goal.md"
    # Prose (not an assignment), with every durable signal present.
    path.write_text("---\nname: goal\nstatus: living\n---\n\nDurable goal. " + key)

    verdict = classify_file(path, root=tmp_path)
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.confidence >= 0.9
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.migration_preview["target_layer"] is None
    preview = preview_migration(tmp_path)
    assert preview.safe_to_proceed is False
    assert preview.actions["migrate_verbatim"] == []
    assert [item["path"] for item in preview.requires_operator] == [
        "project-memory/goal.md"
    ]
    assert key not in json.dumps(verdict.to_dict())
    assert key not in json.dumps(preview.to_dict())


@pytest.mark.parametrize(
    "content",
    ["token=x", "sk-" + "Z" * 16, "-----BEGIN PRIVATE KEY-----"],
)
def test_stricter_auditor_placeholder_checks_are_preserved(
    tmp_path: Path, content: str
):
    path = tmp_path / "goal.md"
    path.write_text("---\nname: goal\nstatus: living\n---\n\n" + content)
    verdict = classify_file(path, root=tmp_path)
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.confidence >= 0.9


def test_shared_scanner_high_severity_credentials_are_refused(tmp_path: Path):
    path = tmp_path / "goal.md"
    path.write_text(
        "---\nname: goal\nstatus: living\n---\n\n"
        "Integration endpoint: https://discord.com/api/webhooks/"
        + "1" * 18
        + "/"
        + "A" * 60
    )
    assert classify_file(path).migration_preview["action"] == "refuse"
    assert preview_migration(tmp_path).safe_to_proceed is False


def test_contextual_pii_is_not_a_credential_signal(tmp_path: Path):
    path = tmp_path / "goal.md"
    path.write_text(
        "---\nname: goal\nstatus: living\n---\n\n"
        "Contact maintainer@example.com; workspace /home/alice/project."
    )
    assert classify_file(path).classification == "durable_project_memory"
    assert preview_migration(tmp_path).safe_to_proceed is True


def test_safe_preview_on_clean_workspace(tmp_path: Path):
    project = tmp_path / "workspace" / "project-memory"
    project.mkdir(parents=True)
    (project / "goal.md").write_text(
        "---\nname: goal\nstatus: living\n---\n\nDurable goal.\n"
    )
    preview = preview_migration(tmp_path)
    assert preview.safe_to_proceed is True
    assert preview.requires_operator == []
    assert len(preview.actions["migrate_verbatim"]) == 1


@pytest.mark.parametrize("field", ["name", "supersedes", "type"])
@pytest.mark.parametrize(
    "secret", ["sk-proj-" + "Ab3_-" * 20, "sk-" + "Z" * 16, "token=x"]
)
def test_credential_metadata_never_enters_reports(
    tmp_path: Path, field: str, secret: str
):
    for layer in ("project", "user"):
        path = tmp_path / layer / "goal.md"
        path.parent.mkdir()
        path.write_text(f"---\nname: goal\nstatus: living\n{field}: {secret}\n---\n")
        verdict = classify_file(path, root=tmp_path)
        assert secret not in json.dumps(verdict.to_dict())
    audit = audit_workspace(tmp_path)
    assert secret not in json.dumps(audit.to_dict())
    assert secret not in json.dumps(preview_migration(tmp_path).to_dict())


@pytest.mark.parametrize("field", ["name", "supersedes", "type"])
@pytest.mark.parametrize(
    "secret",
    ["sk-\u200b" + "Z" * 16, "tok\u200ben=hunter2", "sk-\ufeff" + "Q" * 20],
)
def test_invisible_characters_do_not_hide_credential_metadata(
    tmp_path: Path, field: str, secret: str
):
    path = tmp_path / "project" / "goal.md"
    path.parent.mkdir()
    path.write_text(f"---\nname: goal\nstatus: living\n{field}: {secret}\n---\n")
    verdict = classify_file(path, root=tmp_path)
    assert secret not in json.dumps(verdict.to_dict(), ensure_ascii=True)
    assert secret not in json.dumps(verdict.to_dict(), ensure_ascii=False)
    # ensure_ascii=True escapes U+200B/U+FEFF, so it could never match the secret.
    assert secret not in json.dumps(
        audit_workspace(tmp_path).to_dict(), ensure_ascii=False
    )
    assert secret not in json.dumps(
        preview_migration(tmp_path).to_dict(), ensure_ascii=False
    )


def test_redacted_names_do_not_create_false_collisions(tmp_path: Path):
    for layer, key in (
        ("project", "sk-proj-" + "A" * 50),
        ("user", "sk-proj-" + "B" * 50),
    ):
        path = tmp_path / layer / "goal.md"
        path.parent.mkdir()
        path.write_text(f"---\nname: {key}\nstatus: living\n---\n")
    assert audit_workspace(tmp_path).conflicts == []


def test_credential_paths_are_sanitized_and_refused(tmp_path: Path):
    secret = "sk-proj-" + "Ab3_-" * 20
    root = tmp_path / secret
    root.mkdir()
    path = root / (secret + ".md")
    path.write_text("---\nname: safe-name\nstatus: living\n---\n")
    verdict = classify_file(path, root=root)
    assert secret not in json.dumps(verdict.to_dict())
    assert verdict.migration_preview["action"] == "refuse"
    preview = preview_migration(root)
    assert secret not in json.dumps(preview.to_dict())
    assert preview.safe_to_proceed is False


def test_safe_metadata_identity_is_preserved_without_env_dependence(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("TEST_API_KEY", "safe-policy-name")
    for layer in ("project", "user"):
        path = tmp_path / layer / "goal.md"
        path.parent.mkdir()
        path.write_text(
            "---\nname: safe-policy-name\nsupersedes: old-policy\nstatus: living\n---\n"
        )
    audit = audit_workspace(tmp_path)
    assert audit.conflicts[0]["name"] == "safe-policy-name"
    assert audit.conflicts[0]["resolved_layer"] == "project"
    assert all(v.provenance["supersedes"] == "old-policy" for v in audit.verdicts)


@pytest.mark.parametrize("kind", ["missing", "file"])
@pytest.mark.parametrize("operation", [audit_workspace, preview_migration])
def test_invalid_audit_root_is_rejected(tmp_path: Path, kind: str, operation):
    root = tmp_path / kind
    if kind == "file":
        root.write_text("not a directory")
    with pytest.raises(ValueError, match="directory"):
        operation(root)


@pytest.mark.parametrize("kind", ["missing", "file"])
@pytest.mark.parametrize(
    "flags", [[], ["--json"], ["--dry-run"], ["--dry-run", "--json"]]
)
def test_cli_invalid_root_fails_gracefully(
    tmp_path: Path, kind: str, flags: list[str], capsys
):
    from redact.memory_boundary import main

    root = tmp_path / kind
    if kind == "file":
        root.write_text("not a directory")
    with pytest.raises(SystemExit) as exc:
        main([str(root), *flags])
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "directory" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    "flags", [[], ["--json"], ["--dry-run"], ["--dry-run", "--json"]]
)
def test_secret_collision_metadata_is_safe_in_cli_and_json(
    tmp_path: Path, flags: list[str], capsys
):
    from redact.memory_boundary import main

    key = "sk-proj-" + "Ab3_-" * 20
    for layer in ("project", "user"):
        path = tmp_path / layer / "goal.md"
        path.parent.mkdir()
        path.write_text(f"---\nname: {key}\nsupersedes: {key}\nstatus: living\n---\n")
    audit = audit_workspace(tmp_path)
    assert len(audit.conflicts) == 1
    assert audit.conflicts[0]["resolved_layer"] == "project"
    assert audit.conflicts[0]["name"] != key
    assert all(
        "name collision" in v.migration_preview["warnings"][-1] for v in audit.verdicts
    )
    assert key not in json.dumps(audit.to_dict())
    assert key not in json.dumps(preview_migration(tmp_path).to_dict())
    assert main([str(tmp_path), *flags]) == 0
    captured = capsys.readouterr()
    assert key not in captured.out + captured.err


def test_empty_existing_directory_is_a_valid_root(tmp_path: Path):
    assert audit_workspace(tmp_path).verdicts == []
    assert preview_migration(tmp_path).safe_to_proceed is True


_CREDENTIAL_NOTE = "GITHUB_TOKEN=abcdefghijklmnop\n"


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-16", "utf-32-le"])
def test_credential_is_refused_in_any_encoding(tmp_path: Path, encoding: str):
    """A re-encoded credential note must not migrate (gptme/gptme-contrib#3425)."""
    note = tmp_path / "workspace" / "project-memory" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_bytes(_CREDENTIAL_NOTE.encode(encoding))

    [verdict] = audit_workspace(tmp_path).verdicts
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.migration_preview["target_layer"] is None
    assert preview_migration(tmp_path).safe_to_proceed is False


@pytest.mark.parametrize(
    "invisible",
    ["\ufeff", "\u200b", "\u2060", "\u00ad", "\u200f"],
    ids=["bom", "zero-width-space", "word-joiner", "soft-hyphen", "rlm"],
)
@pytest.mark.parametrize(
    "template",
    [
        "{}passphrase: hunter2\n",
        "# Notes\n{}passphrase: hunter2\n",
        "pass{}phrase: x\n",
    ],
    ids=["first-line", "later-line", "inside-name"],
)
def test_invisible_character_does_not_hide_a_credential(
    tmp_path: Path, template: str, invisible: str
):
    """Only the line-anchored check knows ``passphrase``."""
    note = tmp_path / "project-memory" / "note.md"
    note.parent.mkdir()
    note.write_text(template.format(invisible), encoding="utf-8")
    assert classify_file(note, root=tmp_path).migration_preview["action"] == "refuse"


@pytest.mark.parametrize(
    "separator", ["\r\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"], ids=ascii
)
def test_any_line_separator_starts_a_credential_line(tmp_path: Path, separator: str):
    note = tmp_path / "project-memory" / "note.md"
    note.parent.mkdir()
    note.write_bytes(f"# Notes{separator}passphrase: hunter2".encode())
    assert classify_file(note, root=tmp_path).migration_preview["action"] == "refuse"


@pytest.mark.parametrize("separator", ["\r", "\x0c", "\u2028"], ids=ascii)
def test_line_separator_in_invalid_utf8_starts_a_credential_line(
    tmp_path: Path, separator: str
):
    """Invalid UTF-8 keeps its credential check: a cache file must not drop unseen.

    ``bearer: 1`` is short enough that only the line-anchored assignment check
    sees it, so the lossy text needs the same line splitting as valid UTF-8.
    """
    note = tmp_path / "cache" / "old.md"
    note.parent.mkdir()
    note.write_bytes(b"caf\xe9" + f"{separator}bearer: 1{separator}".encode())
    verdict = classify_file(note, root=tmp_path)
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.classification != "cache"


def test_removing_invisible_characters_does_not_hide_a_credential(tmp_path: Path):
    """The raw text is checked as well: stripping joins ``password`` to ``note``."""
    note = tmp_path / "project-memory" / "note.md"
    note.parent.mkdir()
    note.write_text("note\u200bpassword=hunter2abc\n", encoding="utf-8")
    assert classify_file(note, root=tmp_path).migration_preview["action"] == "refuse"


def test_bom_does_not_hide_frontmatter(tmp_path: Path):
    note = tmp_path / "note.md"
    note.write_text("---\nname: n\nstatus: living\n---\nText\n", encoding="utf-8-sig")
    assert classify_file(note).classification == "durable_project_memory"


@pytest.mark.parametrize(
    "content",
    [b"caf\xe9 notes\n", b"plain\x00binary\n"],
    ids=["latin-1", "embedded-nul"],
)
def test_uninspectable_content_is_not_migrated(tmp_path: Path, content: bytes):
    note = tmp_path / "project-memory" / "note.md"
    note.parent.mkdir()
    note.write_bytes(content)

    verdict = classify_file(note, root=tmp_path)
    assert verdict.migration_preview["action"] == "refuse"
    assert "not inspected" in verdict.rationale
    assert verdict.confidence < CONFIDENCE_FLOOR


def test_uninspectable_transcript_is_not_migrated(tmp_path: Path):
    transcript = tmp_path / "transcript.md"
    transcript.write_bytes(_CREDENTIAL_NOTE.encode("utf-16-le"))
    assert classify_file(transcript).migration_preview["action"] == "refuse"


def test_binary_cache_is_still_dropped(tmp_path: Path):
    blob = tmp_path / "cache" / "index.bin"
    blob.parent.mkdir()
    blob.write_bytes(b"\x00\xff\x00")
    assert classify_file(blob, root=tmp_path).migration_preview["action"] == "drop"


def test_non_ascii_utf8_note_is_still_durable(tmp_path: Path):
    note = tmp_path / "project-memory" / "note.md"
    note.parent.mkdir()
    note.write_text("Café – 東京 notes\n", encoding="utf-8")
    assert classify_file(note, root=tmp_path).classification == "durable_project_memory"


@pytest.mark.parametrize("field", ["name", "supersedes", "layer"])
# Latin-1 only: under UTF-16/32 the NULs stop frontmatter from parsing at all,
# so those cases could not detect the echo this test guards.
@pytest.mark.parametrize("encoding", ["latin-1"])
def test_uninspectable_content_reports_no_frontmatter_values(
    tmp_path: Path, field: str, encoding: str
):
    """A bad byte splits a credential past the patterns; the lossy text must not be echoed."""
    secret = "sk-" + "Z" * 12 + "\xe9" + "Z" * 12
    note = tmp_path / "project-memory" / "note.md"
    note.parent.mkdir()
    note.write_bytes(
        f"---\n{field}: {secret}\nstatus: living\n---\nBody\n".encode(encoding)
    )

    verdict = classify_file(note, root=tmp_path)
    assert verdict.migration_preview["action"] == "refuse"
    for report in (
        verdict.to_dict(),
        audit_workspace(tmp_path).to_dict(),
        preview_migration(tmp_path).to_dict(),
    ):
        assert "ZZZZZZZZZZZZ" not in json.dumps(report, ensure_ascii=True)
        assert "\xe9" not in json.dumps(report, ensure_ascii=False)


def test_uninspectable_content_ignores_frontmatter_layer(tmp_path: Path):
    """A recognised `layer:` in unreadable text must not steer the reported layer."""
    note = tmp_path / "project-memory" / "note.md"
    note.parent.mkdir()
    note.write_bytes(
        "---\nlayer: user\nstatus: living\n---\ncaf\xe9\n".encode("latin-1")
    )

    verdict = classify_file(note, root=tmp_path)
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.provenance["layer"] == "project"


def test_only_cache_and_leakage_are_exempt_from_the_uninspectable_refusal():
    """A new migratable class is refused when uninspectable; a new non-migrating one is a review."""
    from redact.memory_boundary import _MIGRATION

    assert {c for c, (_, migrates) in _MIGRATION.items() if not migrates} == {
        "cache",
        "ambiguous_leakage",
    }


def test_invisible_character_does_not_hide_credential_filename(tmp_path: Path):
    note = tmp_path / "project-memory" / "pass\u200bword.md"
    note.parent.mkdir()
    note.write_text("hunter2\n", encoding="utf-8")
    verdict = classify_file(note, root=tmp_path)
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.migration_preview["action"] == "refuse"


def test_uninspectable_fallback_says_it_was_not_inspected(tmp_path: Path):
    note = tmp_path / "notes.md"
    note.write_bytes("plain notes\n".encode("utf-16-le"))
    verdict = classify_file(note, root=tmp_path)
    assert verdict.migration_preview["action"] == "refuse"
    assert "not inspected" in verdict.rationale
    assert verdict.confidence == 0.0


def test_uninspectable_content_cache_marker_is_surfaced(tmp_path: Path):
    """A lossy ttl marker must not drop a file whose credential check never ran."""
    note = tmp_path / "notes.md"
    # The \xe9 stands in for a byte that splits a key past the credential patterns.
    note.write_bytes(b'{"ttl_seconds": 60, "note": "caf\xe9"}\n')
    verdict = classify_file(note, root=tmp_path)
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.migration_preview["action"] == "refuse"
    preview = preview_migration(tmp_path).to_dict()
    assert "notes.md" in json.dumps(preview["requires_operator"])


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test unreadable directories",
)
@pytest.mark.parametrize("mode", [0o000, 0o444], ids=["chmod-000", "chmod-444"])
def test_unreadable_directory_is_refused_and_blocks_migration(
    tmp_path: Path, mode: int
):
    """An unreadable or unsearchable directory must not be silently omitted."""
    ws = tmp_path / "workspace"
    locked = ws / "locked"
    locked.mkdir(parents=True)
    (locked / "leak.md").write_text("password: hunter2hunter2xx\n", encoding="utf-8")
    (ws / "clean.md").write_text(
        "---\nstatus: durable\nlayer: project\nname: clean\n---\nSafe note.\n",
        encoding="utf-8",
    )

    locked.chmod(mode)
    try:
        result = audit_workspace(tmp_path)
        verdict = _verdict_by_suffix(result, "workspace/locked")
        assert verdict.classification == "ambiguous_leakage"
        assert verdict.confidence == 0.0
        assert verdict.migration_preview["action"] == "refuse"
        assert verdict.migration_preview["target_layer"] is None

        preview = preview_migration(tmp_path)
        assert preview.safe_to_proceed is False
        assert any(
            item["path"] == "workspace/locked" for item in preview.requires_operator
        )
    finally:
        locked.chmod(0o755)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test unreadable directories",
)
def test_unreadable_directory_with_credential_name_is_redacted(tmp_path: Path):
    """Unreadable directory paths still pass through _safe_metadata redaction."""
    ws = tmp_path / "workspace"
    secret_dir = ws / "password=hunter2hunter2xx"
    secret_dir.mkdir(parents=True)
    (secret_dir / "note.md").write_text("ok\n", encoding="utf-8")

    secret_dir.chmod(0o000)
    try:
        result = audit_workspace(tmp_path)
        assert len(result.verdicts) == 1
        verdict = result.verdicts[0]
        assert verdict.classification == "ambiguous_leakage"
        assert "hunter2" not in verdict.path
        assert "hunter2" not in verdict.provenance["name"]
        assert verdict.path.startswith("[REDACTED:sha256:")
    finally:
        secret_dir.chmod(0o755)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test unreadable directories",
)
def test_unreadable_workspace_root_is_refused(tmp_path: Path):
    """If workspace/ itself cannot be listed, the audit refuses rather than returning empty."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "note.md").write_text("ok\n", encoding="utf-8")

    ws.chmod(0o000)
    try:
        preview = preview_migration(tmp_path)
        assert preview.safe_to_proceed is False
        assert any(item["path"] == "workspace" for item in preview.requires_operator)
    finally:
        ws.chmod(0o755)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test unreadable files",
)
def test_unreadable_file_is_refused_and_blocks_migration(tmp_path: Path, capsys):
    """An lstat-able but unreadable file must be refused, not abort the audit."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    locked = ws / "locked.md"
    locked.write_text("password: hunter2hunter2xx\n", encoding="utf-8")
    (ws / "clean.md").write_text(
        "---\nstatus: durable\nlayer: project\nname: clean\n---\nSafe note.\n",
        encoding="utf-8",
    )

    locked.chmod(0o000)
    try:
        result = audit_workspace(tmp_path)
        verdict = _verdict_by_suffix(result, "workspace/locked.md")
        assert verdict.classification == "ambiguous_leakage"
        assert verdict.confidence == 0.0
        assert verdict.migration_preview["action"] == "refuse"
        assert verdict.migration_preview["target_layer"] is None
        # The rest of the workspace is still audited.
        assert _verdict_by_suffix(result, "workspace/clean.md").classification

        preview = preview_migration(tmp_path)
        assert preview.safe_to_proceed is False
        assert any(
            item["path"] == "workspace/locked.md" for item in preview.requires_operator
        )

        # The CLI path must not traceback on an unreadable file.
        assert main([str(tmp_path), "--dry-run"]) == 0
        assert "safe_to_proceed: False" in capsys.readouterr().out
    finally:
        locked.chmod(0o644)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test unreadable files",
)
def test_unreadable_file_with_credential_name_is_redacted(tmp_path: Path):
    """Unreadable file paths still pass through _safe_metadata redaction."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    secret = ws / "password=hunter2hunter2xx.md"
    secret.write_text("ok\n", encoding="utf-8")

    secret.chmod(0o000)
    try:
        result = audit_workspace(tmp_path)
        assert len(result.verdicts) == 1
        verdict = result.verdicts[0]
        assert verdict.classification == "ambiguous_leakage"
        assert "hunter2" not in verdict.path
        assert "hunter2" not in verdict.provenance["name"]
        assert verdict.path.startswith("[REDACTED:sha256:")
    finally:
        secret.chmod(0o644)


def test_lstat_failure_names_the_entry_not_the_parent(tmp_path: Path, monkeypatch):
    """A child that cannot be stat'ed is refused by name; the listed parent is not blamed."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "clean.md").write_text(
        "---\nstatus: durable\nlayer: project\nname: clean\n---\nSafe note.\n",
        encoding="utf-8",
    )
    ghost = ws / "ghost.md"
    ghost.write_text("x\n", encoding="utf-8")

    real_lstat = os.lstat

    def flaky_lstat(path, *args, **kwargs):
        if Path(path).name == "ghost.md":
            raise PermissionError(13, "denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", flaky_lstat)

    result = audit_workspace(tmp_path)
    paths = [v.path for v in result.verdicts]
    assert "workspace/ghost.md" in paths
    assert "workspace" not in paths
    verdict = _verdict_by_suffix(result, "workspace/ghost.md")
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.migration_preview["action"] == "refuse"


@pytest.mark.skipif(
    os.name != "posix",
    reason="POSIX special files (FIFO) required",
)
def test_non_regular_entry_is_refused(tmp_path: Path):
    """A FIFO cannot be content-audited; it must be refused, not silently dropped."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    os.mkfifo(ws / "pipe")
    (ws / "clean.md").write_text(
        "---\nstatus: durable\nlayer: project\nname: clean\n---\nSafe note.\n",
        encoding="utf-8",
    )

    result = audit_workspace(tmp_path)
    verdict = _verdict_by_suffix(result, "workspace/pipe")
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.migration_preview["action"] == "refuse"

    preview = preview_migration(tmp_path)
    assert preview.safe_to_proceed is False
    assert any(item["path"] == "workspace/pipe" for item in preview.requires_operator)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test an unreadable root",
)
def test_unreadable_audit_root_is_named(tmp_path: Path):
    """An unlistable audit root is named, not reported as a bare '.'."""
    root = tmp_path / "audit-root"
    root.mkdir()
    (root / "note.md").write_text("ok\n", encoding="utf-8")

    root.chmod(0o000)
    try:
        preview = preview_migration(root)
        assert preview.safe_to_proceed is False
        assert any(item["path"] == "audit-root" for item in preview.requires_operator)
        assert not any(item["path"] == "." for item in preview.requires_operator)
    finally:
        root.chmod(0o755)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test unreadable directories",
)
def test_unreadable_directory_does_not_fabricate_a_name_collision(tmp_path: Path):
    """An uninspected refusal names a path entry, not a memory entry.

    ``_mark_conflicts`` grouped the refusal's bare basename with a durable
    entry of the same name in another layer, reporting layered-root shadowing
    that does not exist and warning the real entry that it lost.
    """
    ws = tmp_path / "workspace"
    locked = ws / "locked"
    locked.mkdir(parents=True)
    (locked / "leak.md").write_text("password: hunter2hunter2xx\n", encoding="utf-8")
    durable = ws / "project" / "locked.md"
    durable.parent.mkdir()
    durable.write_text(
        "---\nstatus: durable\nname: locked\n---\nSafe note.\n", encoding="utf-8"
    )

    locked.chmod(0o000)
    try:
        result = audit_workspace(tmp_path)
        assert result.conflicts == []
        verdict = _verdict_by_suffix(result, "workspace/project/locked.md")
        assert not any(
            "name collision" in warning
            for warning in verdict.migration_preview["warnings"]
        )
        assert verdict.migration_preview["action"] == "migrate_verbatim"

        preview = preview_migration(tmp_path)
        assert preview.conflicts == []
        # The refusal itself still blocks the migration.
        assert preview.safe_to_proceed is False
    finally:
        locked.chmod(0o755)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test unreadable files",
)
def test_unreadable_file_does_not_fabricate_a_name_collision(tmp_path: Path):
    """An unreadable file's stem is not a memory name it can shadow with."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    locked = ws / "locked.md"
    locked.write_text("password: hunter2hunter2xx\n", encoding="utf-8")
    durable = ws / "project" / "locked.md"
    durable.parent.mkdir()
    durable.write_text(
        "---\nstatus: durable\nname: locked\n---\nSafe note.\n", encoding="utf-8"
    )

    locked.chmod(0o000)
    try:
        result = audit_workspace(tmp_path)
        assert result.conflicts == []
        verdict = _verdict_by_suffix(result, "workspace/project/locked.md")
        assert not any(
            "name collision" in warning
            for warning in verdict.migration_preview["warnings"]
        )
        assert preview_migration(tmp_path).safe_to_proceed is False
    finally:
        locked.chmod(0o644)


def test_symlink_refusal_does_not_fabricate_a_name_collision(tmp_path: Path):
    """A symlink refusal is not a memory entry that can collide by name."""
    target = tmp_path / "outside"
    target.mkdir()
    (target / "note.md").write_text("ok\n", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "locked").symlink_to(target, target_is_directory=True)
    durable = ws / "project" / "locked.md"
    durable.parent.mkdir()
    durable.write_text(
        "---\nstatus: durable\nname: locked\n---\nSafe note.\n", encoding="utf-8"
    )

    result = audit_workspace(tmp_path)
    assert result.conflicts == []
    verdict = _verdict_by_suffix(result, "workspace/project/locked.md")
    assert not any(
        "name collision" in warning for warning in verdict.migration_preview["warnings"]
    )
    assert preview_migration(tmp_path).safe_to_proceed is False


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="POSIX non-root permissions required to test unreadable directories",
)
def test_unsearchable_directory_is_reported_once_not_per_child(tmp_path: Path):
    """An unsearchable parent still lists names, so the walk tries each child.

    Only the unsearchable directory itself is a finding; reporting its children
    as separate unreachable entries is phantom noise for the operator.
    """
    ws = tmp_path / "workspace"
    locked = ws / "locked"
    (locked / "sub1").mkdir(parents=True)
    (locked / "sub2").mkdir()
    (locked / "note.md").write_text("ok\n", encoding="utf-8")

    locked.chmod(0o444)
    try:
        result = audit_workspace(tmp_path)
        assert [verdict.path for verdict in result.verdicts] == ["workspace/locked"]
        preview = preview_migration(tmp_path)
        assert [item["path"] for item in preview.requires_operator] == [
            "workspace/locked"
        ]
    finally:
        locked.chmod(0o755)


def test_uninspectable_content_does_not_fabricate_a_name_collision(tmp_path: Path):
    """A file whose content was never inspected has a path name, not a memory name.

    Both copies are refused and surfaced; claiming one shadows the other by
    memory name is a claim the auditor never read.
    """
    ws = tmp_path / "workspace"
    for layer in ("project", "user"):
        note = ws / layer / "notes.md"
        note.parent.mkdir(parents=True)
        note.write_bytes("plain notes\n".encode("utf-16-le"))

    result = audit_workspace(tmp_path)
    assert result.conflicts == []
    for verdict in result.verdicts:
        assert verdict.migration_preview["action"] == "refuse"
        assert verdict.provenance["inspected"] is False
    assert preview_migration(tmp_path).safe_to_proceed is False
