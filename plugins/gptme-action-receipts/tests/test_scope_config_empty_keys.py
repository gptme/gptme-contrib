"""Empty or loosely typed scope.yaml keys must not switch the gate off.

``merge_repos:`` with nothing under it loads as None. Treated as a list it
raised inside the gate, which then reported no violation, so every merge was
allowed. ``scopes:`` alone made the whole manifest fall back to defaults,
silently turning ``block`` into ``warn``.
"""

from __future__ import annotations

from gptme_action_receipts.hooks.scope_gate import check_scope_decision

_MERGE = "gh pr merge 1 --repo evil/repo"


def _decide(tmp_path, monkeypatch, manifest: str):
    path = tmp_path / "scope.yaml"
    path.write_text(manifest)
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(path))
    return check_scope_decision("shell", _MERGE, None)


def test_empty_scope_list_allows_nothing(tmp_path, monkeypatch):
    d = _decide(
        tmp_path, monkeypatch, "violation_action: block\nscopes:\n  merge_repos:\n"
    )
    assert d.violation and d.action == "block"


def test_empty_scopes_keeps_block_mode(tmp_path, monkeypatch):
    d = _decide(tmp_path, monkeypatch, "violation_action: block\nscopes:\n")
    assert d.violation and d.action == "block"


def test_single_repo_string_is_one_entry(tmp_path, monkeypatch):
    manifest = "violation_action: block\nscopes:\n  merge_repos: evil/repo\n"
    assert _decide(tmp_path, monkeypatch, manifest).violation is None


def test_violation_action_case_insensitive(tmp_path, monkeypatch):
    manifest = "violation_action: BLOCK\nscopes:\n  merge_repos: [a/b]\n"
    assert _decide(tmp_path, monkeypatch, manifest).action == "block"


def test_unevaluable_allowlist_fails_closed_in_block_mode(tmp_path, monkeypatch):
    # A non-list allowlist raises inside the check; block mode must not allow.
    manifest = "violation_action: block\nscopes:\n  merge_repos: 5\n"
    d = _decide(tmp_path, monkeypatch, manifest)
    assert d.violation and d.action == "block"


def test_unevaluable_allowlist_stays_warn_in_warn_mode(tmp_path, monkeypatch):
    manifest = "violation_action: warn\nscopes:\n  merge_repos: 5\n"
    d = _decide(tmp_path, monkeypatch, manifest)
    assert d.violation is None and d.action == "warn"


def test_non_sensitive_command_unaffected_by_bad_allowlist(tmp_path, monkeypatch):
    path = tmp_path / "scope.yaml"
    path.write_text("violation_action: block\nscopes:\n  merge_repos: 5\n")
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(path))
    assert check_scope_decision("shell", "ls -la", None).violation is None
