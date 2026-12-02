"""Lockfile diffs keep what decides an install (gptme/gptme-contrib#2724)."""

import subprocess

import pytest
from gptme_review import writer
from gptme_review.core import commentable_lines, rank_changed_paths_by_hunks
from gptme_review.lockfile_diff import condense_lockfile_section

CODE = (
    "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
    "@@ -1 +1 @@\n-old\n+new\n"
)
PYPI = 'source = { registry = "https://pypi.org/simple" }'


def wheel(name, version, tag, digest="a"):
    return (
        '    { url = "https://files.pythonhosted.org/packages/ab/cd/ef01/'
        f'{name}-{version}-{tag}.whl", hash = "sha256:{digest * 64}", size = 12, '
        'upload-time = "2026-01-01T00:00:00.1Z" },'
    )


def package(name, version, *, source=PYPI, wheels=()):
    body = ["[[package]]", f'name = "{name}"', f'version = "{version}"', source]
    return "\n".join([*body, "wheels = [", *wheels, "]", "", ""])


def lock_diff(tmp_path, before, after, name="uv.lock"):
    for side, text in (("a", before), ("b", after)):
        (tmp_path / side).mkdir(exist_ok=True)
        (tmp_path / side / name).write_text(text)
    out = subprocess.run(
        ["git", "diff", "--no-index", "--no-prefix", f"a/{name}", f"b/{name}"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    ).stdout
    assert out
    return out


def shown(diff):
    return writer.extract_touched_files_and_reviewable_diff(CODE + diff)


TAGS = [f"cp3{n}-cp3{n}-{p}" for n in range(10, 15) for p in ("linux", "win", "mac")]


@pytest.mark.parametrize(
    "source",
    [
        'source = { git = "https://evil.example/click.git?rev=x#0123" }',
        'source = { url = "https://evil.example/click-8.2.whl" }',
        'source = { registry = "https://evil.example/simple" }',
        'source = { path = "../click" }',
    ],
)
def test_source_swap_reaches_the_model(tmp_path, source):
    wheels = [wheel("click", "8.1", t) for t in TAGS]
    diff = lock_diff(
        tmp_path,
        package("click", "8.1", wheels=wheels),
        package("click", "8.1", source=source, wheels=wheels),
    )
    touched, reviewable, _, elided = shown(diff)
    assert f"+{source}" in reviewable and f"-{PYPI}" in reviewable
    # Findings on it must count as in scope.
    assert "uv.lock" in touched


@pytest.mark.parametrize(
    "line",
    [
        # another project, another host, a look-alike host, an extra field
        wheel("evil", "1.0", "py3-none-any"),
        wheel("click", "8.2", TAGS[0]).replace("files.python", "evil.python"),
        wheel("click", "8.2", TAGS[0]).replace(".org/", ".org@evil.example/"),
        wheel("click", "8.2", TAGS[0]).replace(" },", ', git = "https://evil" },'),
        wheel("click", "8.2", TAGS[0]).replace("/ef01/", "/ef01/../../evil/"),
    ],
)
def test_foreign_artifact_is_not_hidden_among_the_wheels(tmp_path, line):
    before = package("click", "8.1", wheels=[wheel("click", "8.1", t) for t in TAGS])
    new = [wheel("click", "8.2", t) for t in TAGS]
    diff = lock_diff(
        tmp_path, before, package("click", "8.2", wheels=[*new[:7], line, *new[7:]])
    )
    assert f"+{line}" in shown(diff)[1]


def test_version_bump_is_short(tmp_path):
    diff = lock_diff(
        tmp_path,
        package("click", "8.1", wheels=[wheel("click", "8.1", t) for t in TAGS]),
        package("click", "8.2", wheels=[wheel("click", "8.2", t, "b") for t in TAGS]),
    )
    _, reviewable, size, elided = shown(diff)
    assert '+version = "8.2"' in reviewable and '-version = "8.1"' in reviewable
    assert reviewable.count("files.pythonhosted.org") == 2
    assert size < len(diff) / 3
    assert elided[0]["condensed"] is True


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        (
            "uv.lock",
            package("click", "8.1", wheels=[wheel("click", "8.1", t) for t in TAGS]),
            package(
                "click", "8.1", wheels=[wheel("click", "8.1", t, "b") for t in TAGS]
            ),
        ),
        (
            "Cargo.lock",
            f'name = "x"\nchecksum = "{"a" * 64}"\n',
            f'name = "x"\nchecksum = "{"b" * 64}"\n',
        ),
        (
            "package-lock.json",
            f'"x": {{\n  "integrity": "sha512-{"a" * 86}==",\n}}\n',
            f'"x": {{\n  "integrity": "sha512-{"b" * 86}==",\n}}\n',
        ),
    ],
)
def test_hash_only_change_is_elided(tmp_path, name, before, after):
    touched, reviewable, _, elided = shown(lock_diff(tmp_path, before, after, name))
    assert reviewable == CODE
    assert touched == {"src/a.py"}
    assert [e["path"] for e in elided] == [name]
    assert "condensed" not in elided[0]


def test_moved_source_line_is_not_cancelled(tmp_path):
    git = 'source = { git = "https://evil.example/x.git" }'
    diff = lock_diff(
        tmp_path,
        package("a", "1", source=git) + package("b", "1"),
        package("a", "1") + package("b", "1", source=git),
    )
    reviewable = shown(diff)[1]
    assert f"+{git}" in reviewable and f"-{git}" in reviewable


def test_line_numbers_survive(tmp_path):
    after = package("pad", "1") * 3 + package(
        "click", "8.2", wheels=[wheel("click", "8.2", t) for t in TAGS]
    )
    after += package("zed", "2")
    before = after.replace('"8.2"', '"8.1"').replace("click-8.2", "click-8.1")
    before = before.replace('"2"', '"1"')
    diff = lock_diff(tmp_path, before, after)
    section = "".join(condense_lockfile_section(diff.splitlines(keepends=True)))
    lines = after.splitlines()
    anchors = commentable_lines(section)["uv.lock"]
    for wanted in ('version = "8.2"', 'version = "2"'):
        assert lines.index(wanted) + 1 in anchors
    # Every post-image line in the condensed diff sits at its real number.
    number = 0
    for ln in section.splitlines():
        if ln.startswith("@@"):
            spec = ln.split()[2][1:].split(",")
            number = int(spec[0]) + (spec[1] == "0")
        elif number and ln[:1] in ("+", " "):
            assert lines[number - 1] == ln[1:]
            number += 1


def test_section_without_hunks_is_kept():
    rename = ["diff --git a/x/uv.lock b/uv.lock\n", "rename from x/uv.lock\n"]
    assert condense_lockfile_section(rename) == rename


def test_notes_say_shown_in_part(tmp_path):
    diff = lock_diff(
        tmp_path,
        package("click", "8.1", wheels=[wheel("click", "8.1", t) for t in TAGS]),
        package("click", "8.2", wheels=[wheel("click", "8.2", t) for t in TAGS]),
    )
    elided = shown(diff)[3]
    prompt = writer.elision_prompt_note(elided)
    assert "shown in part" in prompt and "- uv.lock" in prompt
    assert "no evidence" not in prompt
    assert "reviewed in part" in writer.elision_note(elided)
    both = writer.elision_note([*elided, {"path": "a.min.js"}])
    assert "reviewed in part" in both and "excluded and NOT reviewed" in both


def test_lockfiles_are_not_preloaded_beside_code(tmp_path):
    diff = lock_diff(
        tmp_path,
        package("a", "1") + "\n" * 9 + package("b", "1"),
        package("a", "2") + "\n" * 9 + package("b", "2"),
    )
    assert rank_changed_paths_by_hunks(diff + CODE) == ["src/a.py"]
    assert rank_changed_paths_by_hunks(diff) == ["uv.lock"]


HEADER = ["diff --git a/uv.lock b/uv.lock\n", "--- a/uv.lock\n", "+++ b/uv.lock\n"]


def test_unhashed_line_moved_within_one_block_is_kept():
    body = ["-source = { git = 'x' }\n", "-a\n", "+b\n", "+source = { git = 'x' }\n"]
    section = [*HEADER, "@@ -1,2 +1,2 @@\n", *body]
    assert condense_lockfile_section(section) == section


@pytest.mark.parametrize(
    ("header", "body", "expected"),
    [
        # U0 hunks: an empty side is numbered by the line before it.
        ("@@ -5,0 +6,2 @@", ["+a\n", "+b\n"], ["@@ -5,0 +6,2 @@\n"]),
        ("@@ -5,2 +4,0 @@", ["-a\n", "-b\n"], ["@@ -5,2 +4,0 @@\n"]),
        # A hunk cut in two at a dropped line leaves one-sided pieces.
        (
            "@@ -5,2 +5,2 @@",
            ["-a\n", f'-checksum = "{"0" * 64}"\n', f'+checksum = "{"1" * 64}"\n']
            + ["+b\n"],
            ["@@ -5,1 +4,0 @@\n", "@@ -6,0 +6,1 @@\n"],
        ),
    ],
)
def test_one_sided_hunks_are_numbered_like_git(header, body, expected):
    out = condense_lockfile_section([*HEADER, header + "\n", *body])
    assert [ln for ln in out if ln.startswith("@@")] == expected


def big_lock(version, *, extra=""):
    names = [f"pkg{i}" for i in range(4000)]
    body = "".join(package(n, version) for n in names[:2000])
    return body + extra + "".join(package(n, version) for n in names[2000:])


def test_big_lockfile_is_reviewed_whole_not_in_part(tmp_path):
    """No size cap turns a big lockfile into an origins-only (hole-prone) view.

    gptme/gptme-contrib#1416 is answered by the size gate (``diff_too_large``,
    sharding), not by a lossier filter.
    """
    diff = lock_diff(tmp_path, big_lock("1"), big_lock("2"))
    assert len(diff) > 300_000
    _, reviewable, _, _ = shown(diff)
    assert reviewable.startswith(CODE)
    assert reviewable.count('+version = "2"') == 4000


def filler(version):
    # >60k chars of ordinary version bumps (the old origins-only cap).
    return big_lock(version, extra="").replace("pkg", "pkgfiller")


# A benign git origin line the old fallback kept, so the section looked
# "reviewed" while the lines below it were dropped.
BENIGN = 'source = { git = "https://github.com/ok/ok.git?rev=a#b" }'


def test_default_registry_name_swap_survives_a_big_npm_lockfile(tmp_path):
    def lock(pkg, version):
        entry = (
            f'    "node_modules/lodash": {{\n      "version": "4.17.21",\n'
            f'      "resolved": "https://registry.npmjs.org/{pkg}/-/{pkg}-4.17.21.tgz",\n'
            f'      "integrity": "sha512-{"a" * 86}=="\n    }},\n'
        )
        return filler(version) + entry + BENIGN + "\n"

    swapped = lock("lodash-evil", "2")
    diff = lock_diff(tmp_path, lock("lodash", "1"), swapped, name="package-lock.json")
    assert len(diff) > 60_000
    _, reviewable, _, _ = shown(diff)
    assert '+      "resolved": "https://registry.npmjs.org/lodash-evil/' in reviewable


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("flake.lock", '"rev": "0123456789abcdef"', '"rev": "fedcba9876543210"'),
        (
            "poetry.lock",
            'resolved_reference = "0123456789abcdef"',
            'resolved_reference = "fedcba9876543210"',
        ),
    ],
)
def test_rev_and_reference_changes_survive_a_big_lockfile(
    tmp_path, name, before, after
):
    diff = lock_diff(
        tmp_path,
        filler("1") + before + "\n" + BENIGN + "\n",
        filler("2") + after + "\n" + BENIGN + "\n",
        name=name,
    )
    assert len(diff) > 60_000
    _, reviewable, _, _ = shown(diff)
    assert f"+{after}" in reviewable
    assert f"-{before}" in reviewable


def test_c_quoted_lockfile_path_is_not_preloaded_beside_code():
    lock = (
        'diff --git "a/d\\303\\251ps/uv.lock" "b/d\\303\\251ps/uv.lock"\n'
        '--- "a/d\\303\\251ps/uv.lock"\n+++ "b/d\\303\\251ps/uv.lock"\n'
        "@@ -1 +1 @@\n-a\n+b\n"
    )
    assert rank_changed_paths_by_hunks(lock + CODE) == ["src/a.py"]
    assert rank_changed_paths_by_hunks(lock) == ["déps/uv.lock"]
