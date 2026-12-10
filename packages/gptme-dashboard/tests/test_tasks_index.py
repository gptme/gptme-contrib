"""Task index (tasks/index.html): per-row data for the client-side filter/sort toolbar."""

from pathlib import Path

from gptme_dashboard.generate import generate


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "gptme.toml").write_text('[agent]\nname = "TestAgent"\n')
    return ws


def test_tasks_index_filter_toolbar_and_row_data(tmp_path: Path):
    """The task index carries per-row data for the client-side filter/sort toolbar.

    Every tag is kept for filtering (no 5-tag cap in the data), and the toolbar
    offers each tag, assignee and priority present in the workspace.
    """
    workspace = _workspace(tmp_path)
    tasks_dir = workspace / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "many-tags.md").write_text(
        "---\nstate: active\npriority: high\nassigned_to: erik\ncreated: 2026-03-01\n"
        'tags: [a, b, c, d, e, sixth]\n---\n# Many "Tags" <Task>\n'
    )
    (tasks_dir / "plain.md").write_text(
        "---\nstate: backlog\ncreated: 2026-01-01\ntags: [a]\n---\n# Plain\n"
    )
    output = tmp_path / "site"
    data = generate(workspace, output)
    by_id = {t["id"]: t for t in data["tasks"]}
    assert by_id["many-tags"]["tags"] == ["a", "b", "c", "d", "e", "sixth"]

    html = (output / "tasks" / "index.html").read_text()
    assert 'id="task-controls"' in html
    assert 'data-tags="a|b|c|d|e|sixth"' in html
    assert 'data-priority="high"' in html and 'data-assignee="erik"' in html
    assert 'data-created="2026-03-01"' in html
    # Titles are attribute-escaped (autoescape), so quotes can't break out.
    assert 'data-title="Many &#34;Tags&#34; &lt;Task&gt;"' in html
    assert '<option value="a">a (2)</option>' in html
    assert '<option value="sixth">sixth (1)</option>' in html
    assert '<option value="erik">erik</option>' in html
    # Priority chips: "high" plus "none" for the task without a priority.
    assert 'data-value="high"' in html and ">none</button>" in html
