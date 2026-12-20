"""Re-encode source files to the UTF-8 that tree-sitter expects."""

from __future__ import annotations

import codecs
import io
import tokenize


# Keep valid UTF-8 sequences and read only the offending bytes as latin-1.
def _latin1_fallback(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeDecodeError):
        raise error
    return error.object[error.start : error.end].decode("latin-1"), error.end


def utf8_source(code: bytes, lang_name: str) -> bytes:
    """Re-encode non-UTF-8 source so identifiers are not truncated.

    tree-sitter expects UTF-8 and cuts an identifier at the first invalid byte.
    Python files are decoded with their declared coding cookie, if any.
    """
    try:
        code.decode("utf-8")
        return code
    except UnicodeDecodeError:
        pass
    if lang_name == "python":
        try:
            encoding = tokenize.detect_encoding(io.BytesIO(code).readline)[0]
            if encoding not in ("utf-8", "utf-8-sig"):
                return code.decode(encoding).encode("utf-8")
        except (SyntaxError, LookupError, UnicodeError):
            pass
    # Registered on first use, so importing the library has no codec side effect.
    codecs.register_error("gptme_codegraph.latin1", _latin1_fallback)
    return code.decode("utf-8", errors="gptme_codegraph.latin1").encode("utf-8")
