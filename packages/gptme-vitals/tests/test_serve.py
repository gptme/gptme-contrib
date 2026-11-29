"""``gptme-vitals serve``: loopback-only, no listings, no escape from the root."""

from __future__ import annotations

import threading
import urllib.error
import urllib.request

import pytest
from gptme_vitals.cli import main
from gptme_vitals.serve import ServeError, make_server


def _root(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "index.html").write_text("<h1>private dashboard</h1>")
    (private / "nested").mkdir()
    (private / "nested" / "page.html").write_text("<h1>nested</h1>")
    (tmp_path / "outside.txt").write_text("secret")
    return private


@pytest.fixture
def served(tmp_path):
    private = _root(tmp_path)
    httpd = make_server(private, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    try:
        yield private, f"http://{host}:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_serves_a_private_page(served):
    _, base = served
    status, body = _get(f"{base}/index.html")
    assert status == 200
    assert "private dashboard" in body


def test_directory_listing_is_disabled(served):
    _, base = served
    # The directory holds page.html; a listing would still be a leak of names.
    status, body = _get(f"{base}/nested/")
    assert status == 404
    assert "page.html" not in body


def test_missing_page_is_404(served):
    _, base = served
    status, _ = _get(f"{base}/nope.html")
    assert status == 404


def test_path_traversal_cannot_leave_the_root(served):
    _, base = served
    # urllib normalises literal "..", so ask for the parent via an encoded form.
    status, body = _get(f"{base}/%2e%2e/outside.txt")
    assert status == 404
    assert "secret" not in body


def test_symlink_escape_is_refused(served, tmp_path):
    private, base = served
    link = private / "leak.txt"
    link.symlink_to(tmp_path / "outside.txt")
    status, body = _get(f"{base}/leak.txt")
    assert status == 404
    assert "secret" not in body


def test_non_loopback_bind_requires_opt_in(tmp_path):
    private = _root(tmp_path)
    with pytest.raises(ServeError, match="allow-non-loopback"):
        make_server(private, host="0.0.0.0", port=0)


def test_missing_root_is_a_usage_error(tmp_path):
    with pytest.raises(ServeError, match="not a directory"):
        make_server(tmp_path / "absent", port=0)


def test_cli_rejects_missing_root_with_exit_2(tmp_path, capsys):
    assert main(["serve", "--private-root", str(tmp_path / "absent")]) == 2
    assert "not a directory" in capsys.readouterr().err
