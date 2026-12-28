"""Long index tables ship their first rows and load the rest from a file."""

import functools
import http.server
import threading
from pathlib import Path

import pytest
from gptme_dashboard import generate as gen

LONG = gen._MAX_INLINE_ROWS + 20


def _site(tmp_path: Path, tasks: int, lessons: int) -> Path:
    ws = tmp_path / "ws"
    (ws / "tasks").mkdir(parents=True, exist_ok=True)
    (ws / "lessons" / "tools").mkdir(parents=True, exist_ok=True)
    (ws / "gptme.toml").write_text('[agent]\nname = "Long"\n')
    for old in [*(ws / "tasks").glob("*.md"), *(ws / "lessons" / "tools").glob("*.md")]:
        old.unlink()
    for i in range(tasks):
        state = "waiting" if i % 2 else "todo"
        (ws / "tasks" / f"t{i:03}.md").write_text(f"---\nstate: {state}\n---\n# Task {i:03}\n")
    for i in range(lessons):
        (ws / "lessons" / "tools" / f"l{i:03}.md").write_text(
            f"---\nmatch:\n  keywords: [kw{i:03}]\nstatus: active\n---\n# Lesson {i:03}\n"
        )
    out = tmp_path / "site"
    gen.generate(ws, out)
    return out


def test_long_tables_open_with_their_first_rows_only(tmp_path: Path):
    out = _site(tmp_path, LONG, LONG)
    index = (out / "index.html").read_text()
    for name, link, shown in (("tasks", "tasks/t", 15), ("guidance", "lessons/tools/l", 5)):
        assert index.count(f'<a href="{link}') == shown
        assert f'data-rows-src="{name}-rows.html"' in index
        rows = (out / f"{name}-rows.html").read_text()
        assert rows.count("<tr ") == rows.count(f'<a href="{link}') == LONG
        assert rows.count('class="collapsed-row"') == LONG - shown
    assert f"Show all {LONG} tasks" in index


def test_short_tables_stay_in_the_page_and_drop_an_old_row_file(tmp_path: Path):
    _site(tmp_path, LONG, LONG)
    out = _site(tmp_path, 20, 20)
    index = (out / "index.html").read_text()
    assert index.count('<a href="tasks/t') == 20
    assert index.count('<a href="lessons/tools/l') == 20
    assert "data-rows-src=" not in index
    assert not list(out.glob("*-rows.html"))


def test_rows_load_when_the_reader_asks(tmp_path: Path):
    """Real browser: nothing is fetched on opening, a failure says so, a retry works."""
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import Error as PlaywrightError  # noqa: PLC0415
    from playwright.sync_api import sync_playwright  # noqa: PLC0415

    out = _site(tmp_path, LONG, LONG)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(out))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except PlaywrightError as e:
                pytest.skip(f"no browser: {e}")
            page = browser.new_page()
            asked: list[str] = []
            page.on(
                "request", lambda r: asked.append(r.url) if r.url.endswith("-rows.html") else None
            )
            page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="networkidle")
            assert asked == []

            tasks = page.locator("#tasks-table tbody tr:visible")
            chip = page.locator('#task-state-filters [data-state="waiting"]')
            page.route("**/tasks-rows.html", lambda route: route.fulfill(status=503))
            chip.click()
            page.locator("#tasks-table-error").wait_for()
            assert tasks.count() == 15
            assert "active" not in (chip.get_attribute("class") or "").split()

            page.unroute("**/tasks-rows.html")
            chip.click()
            page.wait_for_function(
                "n => document.querySelectorAll('#tasks-table tbody tr').length === n", arg=LONG
            )
            assert tasks.count() == LONG // 2
            assert page.locator("#tasks-table-error").count() == 0

            page.locator('#task-state-filters [data-state="all"]').click()
            assert tasks.count() == 15
            page.click("#tasks-show-more")
            assert tasks.count() == LONG
            page.click("#tasks-show-more")
            assert tasks.count() == 15

            lessons = page.locator("#guidance-table tbody tr:visible")
            page.click("#guidance-show-more")
            page.locator("#guidance-search").wait_for()
            assert lessons.count() == LONG
            page.fill("#guidance-search", f"kw{LONG - 1:03}")
            assert lessons.count() == 1
            page.fill("#guidance-search", "")
            page.click("#guidance-show-more")
            assert lessons.count() == 5
            assert len([u for u in asked if u.endswith("guidance-rows.html")]) == 1

            page.goto((out / "index.html").as_uri())
            page.click("#guidance-show-more")
            page.locator("#guidance-table-error", has_text="gptme-dashboard serve").wait_for()
            browser.close()
    finally:
        server.shutdown()
