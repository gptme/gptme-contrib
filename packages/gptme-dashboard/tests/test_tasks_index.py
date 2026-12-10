"""Task index (tasks/index.html): per-row data for the client-side filter/sort toolbar."""

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from gptme_dashboard.generate import _priority_options, generate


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
    assert 'data-tags=\'["a", "b", "c", "d", "e", "sixth"]\'' in html
    assert 'data-priority="high"' in html and 'data-assignee="erik"' in html
    assert 'data-created="2026-03-01"' in html
    # Titles are attribute-escaped (autoescape), so quotes can't break out.
    assert 'data-title="Many &#34;Tags&#34; &lt;Task&gt;"' in html
    assert '<option value="a">a (2)</option>' in html
    assert '<option value="sixth">sixth (1)</option>' in html
    assert '<option value="erik">erik</option>' in html
    # Priority chips: "high" plus "none" for the task without a priority.
    assert 'data-value="high"' in html and ">none</button>" in html


def test_tasks_index_tag_with_pipe_and_unknown_priority(tmp_path: Path):
    """A tag containing the old ``|`` delimiter round-trips as one tag, and a priority
    outside high/medium/low still gets a chip (otherwise any chip press hides it)."""
    workspace = _workspace(tmp_path)
    tasks_dir = workspace / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "odd.md").write_text(
        '---\nstate: active\npriority: urgent\ntags: ["ui|ux", "it\'s"]\n---\n# Odd\n'
    )
    (tasks_dir / "plain.md").write_text("---\nstate: backlog\npriority: low\n---\n# Plain\n")
    output = tmp_path / "site"
    generate(workspace, output)
    html = (output / "tasks" / "index.html").read_text()
    # JSON in a single-quoted attribute: the apostrophe is \\u0027-escaped, so it
    # cannot close the attribute.
    assert 'data-tags=\'["ui|ux", "it\\u0027s"]\'' in html
    assert '<option value="ui|ux">ui|ux (1)</option>' in html
    assert 'data-value="urgent"' in html
    assert html.index('data-value="low"') < html.index('data-value="urgent"')


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("?state=none", {"state": ["none"], "priority": []}),
        ("?priority=none", {"state": [], "priority": [""]}),
        (
            "?state=none,active&priority=none,high",
            {"state": ["none", "active"], "priority": ["", "high"]},
        ),
    ],
)
def test_filter_url_none_is_only_a_priority_sentinel(tmp_path: Path, query, expected):
    """Execute the rendered URL reader: a custom state named none stays literal."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the client-side URL reader")
    workspace = _workspace(tmp_path)
    tasks = workspace / "tasks"
    tasks.mkdir()
    (tasks / "none.md").write_text("---\nstate: none\n---\n# None state\n")
    output = tmp_path / "site"
    generate(workspace, output)
    html = (output / "tasks" / "index.html").read_text()
    reader = re.search(r"  function readUrl\(\) \{.*?\n  \}", html, re.DOTALL)
    assert reader is not None
    script = """
const location = {search: QUERY};
const q = {};
const sortSel = null, tagSel = null, assigneeSel = null;
const SORTS = ['state'];
const chipGroups = {state: [], priority: []};
function ensureOption() {}
function ensureChip(name, value) {
  chipGroups[name].push({
    dataset: {value},
    setAttribute(key, value) { this[key] = value; },
  });
}
READER
readUrl();
console.log(JSON.stringify(Object.fromEntries(
  Object.entries(chipGroups).map(([name, chips]) => [
    name, chips.filter(c => c['aria-pressed'] === 'true').map(c => c.dataset.value),
  ])
)));
""".replace("QUERY", json.dumps(query)).replace("READER", reader.group())
    result = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True, timeout=15
    )
    assert json.loads(result.stdout) == expected


@pytest.mark.parametrize("name", ["state", "priority"])
@pytest.mark.parametrize(
    "values", [["urgent,critical"], ["urgent,critical", "high"], ["a%,&[]+雪", "none"]]
)
def test_filter_url_round_trips_delimiters(tmp_path: Path, name, values):
    """The actual URL writer/reader must preserve each selected chip as one value."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the client-side URL functions")
    workspace = _workspace(tmp_path)
    tasks = workspace / "tasks"
    tasks.mkdir()
    (tasks / "sample.md").write_text("---\nstate: active\n---\n# Sample\n")
    output = tmp_path / "site"
    generate(workspace, output)
    html = (output / "tasks" / "index.html").read_text()
    functions = []
    for function in ("pressed", "readUrl", "writeUrl"):
        match = re.search(rf"  function {function}\([^)]*\) \{{.*?\n  \}}", html, re.DOTALL)
        assert match is not None
        functions.append(match.group())
    script = """
const name = NAME, values = VALUES;
const location = {search: '', pathname: '/tasks/', hash: '#tasks'};
const history = {replaceState(_state, _title, url) {
  location.search = new URL(url, 'https://example.test/tasks/').search;
}};
const q = {value: ''};
const sortSel = null, tagSel = null, assigneeSel = null;
const SORTS = ['state'];
const chipGroups = {state: [], priority: []};
function ensureOption() {}
function ensureChip(name, value) {
  if (chipGroups[name].some(c => c.dataset.value === value)) return;
  chipGroups[name].push({
    dataset: {value},
    setAttribute(key, value) { this[key] = value; },
    getAttribute(key) { return this[key]; },
  });
}
FUNCTIONS
values.forEach(value => ensureChip(name, value));
chipGroups[name].forEach(c => c.setAttribute('aria-pressed', 'true'));
writeUrl();
const saved = location.search;
chipGroups.state = []; chipGroups.priority = [];
readUrl();
console.log(JSON.stringify({saved, selected: Array.from(pressed(name))}));
"""
    script = (
        script.replace("NAME", json.dumps(name))
        .replace("VALUES", json.dumps(values))
        .replace("FUNCTIONS", "\n".join(functions))
    )
    result = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True, timeout=15
    )
    expected = ["" if name == "priority" and v == "none" else v for v in values]
    assert json.loads(result.stdout)["selected"] == expected


def test_priority_sort_prototype_key(tmp_path: Path):
    """Arbitrary priority names sort by chip order, including Object prototype keys."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the client-side priority ranker")
    workspace = _workspace(tmp_path)
    tasks = workspace / "tasks"
    tasks.mkdir()
    (tasks / "sample.md").write_text("---\nstate: active\n---\n# Sample\n")
    output = tmp_path / "site"
    generate(workspace, output)
    html = (output / "tasks" / "index.html").read_text()
    ranker = re.search(r"  const PRIO = .*?;\n.*?const prioRank = .*?;", html, re.DOTALL)
    assert ranker is not None
    script = """
const priorities = ['high', '__proto__', 'constructor', 'toString', ''];
const chipGroups = {priority: priorities.map(value => ({dataset: {value}}))};
RANKER
const rows = ['__proto__', 'high', '', 'constructor', 'toString'];
console.log(JSON.stringify(rows.sort((a, b) => prioRank(a) - prioRank(b))));
""".replace("RANKER", ranker.group())
    result = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True, timeout=15
    )
    assert json.loads(result.stdout) == ["high", "__proto__", "constructor", "toString", ""]


def test_priority_options_order():
    assert _priority_options(["", "urgent", "low", "high", "critical", "high"]) == [
        "high",
        "low",
        "critical",
        "urgent",
        "",
    ]
    assert _priority_options([]) == []
    assert _priority_options(["none", "high"]) == ["high", ""]


def test_carriage_return_tag_matches_its_task_and_round_trips(tmp_path: Path):
    """A browser reads the selector value and clickable tag from raw attributes,
    where the HTML parser turns CRLF/CR into LF and NUL into U+FFFD; JSON keeps the
    raw characters. The rendered row-tag parser must agree with the attributes."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the client-side row parser")
    workspace = _workspace(tmp_path)
    tasks = workspace / "tasks"
    tasks.mkdir()
    (tasks / "cr.md").write_text(
        '---\nstate: active\ntags: ["ui\\rux", "a\\r\\nb", "it\'s|x", "a\\0b"]\n---\n# CR\n'
    )
    output = tmp_path / "site"
    generate(workspace, output)
    with open(output / "tasks" / "index.html", newline="") as f:
        raw = f.read()
    # HTML preprocessing normalizes newlines; attribute parsing replaces literal NUL.
    # JSON's escaped NUL survives both steps, unlike NUL in raw attribute values.
    parsed = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\0", "\ufffd")
    row_json = re.search(r"data-tags='([^']*)'", parsed)
    assert row_json is not None
    row_tags = json.loads(row_json.group(1).replace("&#39;", "'"))
    assert row_tags == ["ui\rux", "a\r\nb", "it's|x", "a\0b"]
    select = re.search(r'<select id="tf-tag".*?</select>', parsed, re.DOTALL)
    assert select is not None
    options = [html.unescape(v) for v in re.findall(r'<option value="([^"]+)"', select.group())]
    clickable = [html.unescape(v) for v in re.findall(r'data-tag="([^"]*)"', parsed)]
    assert sorted(options) == sorted(clickable) == sorted(["ui\nux", "a\nb", "it's|x", "a\ufffdb"])

    helper = re.search(r"  function htmlValue\(value\) \{.*?\n  \}", parsed, re.DOTALL)
    tags_expr = re.search(r"    tags: (li\.dataset\.tags \?[^\n]*),\n", parsed)
    assert tags_expr is not None
    functions = []
    for function in ("pressed", "readUrl", "writeUrl"):
        match = re.search(rf"  function {function}\([^)]*\) \{{.*?\n  \}}", parsed, re.DOTALL)
        assert match is not None
        functions.append(match.group())
    script = """
HELPER
const li = {dataset: {tags: ROW_JSON}};
const rowTags = TAGS_EXPR;
const location = {search: '', pathname: '/tasks/', hash: ''};
const history = {replaceState(_state, _title, url) {
  location.search = new URL(url, 'https://example.test/tasks/').search;
}};
const q = {value: ''};
const sortSel = null, assigneeSel = null;
const tagSel = {value: ''};
const SORTS = ['state'];
const chipGroups = {state: [], priority: []};
function ensureOption() {}
function ensureChip() {}
FUNCTIONS
const out = [];
for (const selected of SELECTED) {
  tagSel.value = selected;
  writeUrl();
  tagSel.value = '';
  readUrl();
  out.push({matches: rowTags.includes(selected), restored: tagSel.value === selected});
}
console.log(JSON.stringify(out));
"""
    script = (
        script.replace("HELPER", helper.group() if helper else "")
        .replace("ROW_JSON", json.dumps(row_json.group(1).replace("&#39;", "'")))
        .replace("TAGS_EXPR", tags_expr.group(1))
        .replace("FUNCTIONS", "\n".join(functions))
        .replace("SELECTED", json.dumps(options + clickable))
    )
    result = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True, timeout=15
    )
    assert json.loads(result.stdout) == [{"matches": True, "restored": True}] * 8
