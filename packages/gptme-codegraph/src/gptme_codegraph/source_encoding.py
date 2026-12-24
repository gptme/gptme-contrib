"""Re-encode source files to the UTF-8 that tree-sitter expects."""

from __future__ import annotations

import codecs
import re

# Match PEP 263 cookies directly on bytes: tokenize.cookie_re is a str pattern
# before Python 3.15 and a bytes pattern from 3.15 onwards.
_COOKIE_RE = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")
_BLANK_RE = re.compile(rb"^[ \t\f]*(?:[#\r\n]|$)")


def _normalize_cookie(orig_enc: str) -> str:
    """Normalize PEP 263 cookie names like CPython's get_normal_name."""
    enc = orig_enc[:12].lower().replace("_", "-")
    if enc == "utf-8" or enc.startswith("utf-8-"):
        return "utf-8"
    if enc in ("latin-1", "iso-8859-1", "iso-latin-1") or enc.startswith(
        ("latin-1-", "iso-8859-1-", "iso-latin-1-")
    ):
        return "iso-8859-1"
    return orig_enc


# Keep valid UTF-8 sequences and read only the offending bytes as latin-1.
def _latin1_fallback(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeDecodeError):
        raise error
    return error.object[error.start : error.end].decode("latin-1"), error.end


def _python_coding_cookie(code: bytes) -> str | None:
    """Return the PEP 263 coding cookie from the first two lines, if any."""
    for idx, raw_line in enumerate(code.splitlines()[:2]):
        if idx == 0 and raw_line.startswith(codecs.BOM_UTF8):
            raw_line = raw_line[len(codecs.BOM_UTF8) :]
        match = _COOKIE_RE.match(raw_line)
        if match:
            return _normalize_cookie(match.group(1).decode("ascii"))
        if idx == 0 and not _BLANK_RE.match(raw_line):
            break
    return None


def utf8_source(code: bytes, lang_name: str) -> bytes:
    """Re-encode source to UTF-8 so identifiers are read correctly.

    tree-sitter expects UTF-8 and cuts an identifier at the first invalid byte.
    Python files are decoded with their declared coding cookie, if any, even
    when their bytes also happen to be valid UTF-8.
    """
    # CPython rejects a non-UTF-8 cookie after a UTF-8 BOM, so the BOM wins.
    if lang_name == "python" and not code.startswith(codecs.BOM_UTF8):
        encoding = _python_coding_cookie(code)
        if encoding is not None:
            try:
                # Skip UTF-16, EBCDIC, etc.: the cookie was read as ASCII.
                if "\n".encode(encoding) == b"\n":
                    return code.decode(encoding).encode("utf-8")
            except (LookupError, UnicodeError):
                pass
    try:
        code.decode("utf-8")
        return code
    except UnicodeDecodeError:
        pass
    # Registered on first use, so importing the library has no codec side effect.
    codecs.register_error("gptme_codegraph.latin1", _latin1_fallback)
    return code.decode("utf-8", errors="gptme_codegraph.latin1").encode("utf-8")
