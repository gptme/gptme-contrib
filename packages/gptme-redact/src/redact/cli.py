"""CLI entry point for the secret-safe export redactor."""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import secrets
import stat
import sys
import tempfile
from pathlib import Path

from . import (
    DEFAULT_ALLOWLIST,
    Result,
    Severity,
    collect_secret_literals,
    redact,
    scan_prompt_injection,
    trufflehog_scan,
)
from .sanitize_document import scan_document


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Secret-safe export redactor — layered fail-closed redaction.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("file", help="file to redact (use - for stdin)")
    ap.add_argument(
        "--out", help="write redacted text here (default: stdout unless --report)"
    )
    ap.add_argument(
        "--report",
        action="store_true",
        help="print findings report instead of redacted text",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="machine-readable report (implies --report)",
    )
    ap.add_argument(
        "--literal",
        action="append",
        default=[],
        help="extra literal secret; any occurrence is critical and blocks (repeatable)",
    )
    ap.add_argument(
        "--allowlist",
        action="append",
        default=[],
        help="exact known-public literal to exempt from non-critical redaction (repeatable)",
    )
    ap.add_argument(
        "--no-default-allowlist",
        action="store_true",
        help="don't apply the built-in known-public allowlist (DEFAULT_ALLOWLIST)",
    )
    ap.add_argument(
        "--trufflehog",
        action="store_true",
        help="enable layer 3 TruffleHog scanning (gracefully skips when binary absent)",
    )
    ap.add_argument(
        "--scan-injection",
        action="store_true",
        help="enable layer 6 prompt-injection surface scan (advisory, does not block)",
    )
    ap.add_argument(
        "--block-severity",
        default="critical",
        help="minimum severity that blocks the whole artifact (default: critical)",
    )
    ap.add_argument(
        "--no-env-secrets",
        action="store_true",
        help="skip layer-1 env-value redaction (useful for deterministic tests)",
    )
    return ap


def _read_input(file: str) -> str | None:
    """The input text, or None (after an error message) when reading fails.

    Newline bytes are preserved. stdin is decoded strictly with its declared
    encoding. `sys.stdin.read()` uses `errors="surrogateescape"`, so an invalid
    byte survives as a lone surrogate
    (`0xff` -> "\\udcff") and passed every pattern, while the same bytes from a
    file were refused; the same payload must not behave differently by how it
    was supplied.
    """
    try:
        if file == "-":
            buf = getattr(sys.stdin, "buffer", None)
            if buf is not None:
                raw = bytes(buf.read())
                enc = sys.stdin.encoding or "utf-8"
                try:
                    text = raw.decode(enc)
                except UnicodeDecodeError:
                    if enc.lower().replace("_", "-") in (
                        "ascii",
                        "us-ascii",
                        "ansi-x3.4-1968",
                    ):
                        text = raw.decode("utf-8")
                    else:
                        raise
            else:
                # A replaced stdin (tests) has no buffer; round-trip the text back
                # through the bytes surrogateescape produced.
                text = (
                    sys.stdin.read().encode("utf-8", "surrogateescape").decode("utf-8")
                )
        else:
            # Preserve non-secret newline bytes, as on the current base.
            with open(file, encoding="utf-8", newline="") as fh:
                text = fh.read()
    except OSError as exc:
        print(f"error: cannot read {file}: {exc}; refusing artifact", file=sys.stderr)
        return None
    except UnicodeDecodeError:
        # UTF-16 with a BOM (or other binary) does not decode at all.
        print(
            "error: input is not valid UTF-8 (binary or UTF-16?); refusing artifact",
            file=sys.stderr,
        )
        return None
    if "\x00" in text:
        # BOM-less UTF-16 of ASCII decodes as "valid" UTF-8 with a NUL between
        # every character, which splits every secret/formula past all patterns.
        # Refuse rather than report a NUL-interleaved (or binary) artifact as clean.
        print(
            "error: input contains NUL bytes (binary or UTF-16?); refusing artifact",
            file=sys.stderr,
        )
        return None
    return text


def _refuse(result: Result, reason: str, args: argparse.Namespace) -> int:
    """Refuse the artifact (exit 2) while keeping the ``--json`` contract.

    ``--json`` callers parse stdout, so a refusal must still print a report
    there; the human-readable error goes to stderr in every mode.
    """
    print(f"error: {reason}; refusing artifact", file=sys.stderr)
    result.blocked = True
    result.block_reasons.append(reason)
    if args.json:
        _print_stdout(result.to_json())
    return 2


def _main_redact(argv: list[str] | None = None) -> int:
    """Original redact entry point (secrets + patterns)."""
    ap = _build_parser()
    args = ap.parse_args(argv)

    try:
        block_sev = Severity.parse(args.block_severity)
    except KeyError:
        print(f"error: unknown severity {args.block_severity!r}", file=sys.stderr)
        return 1

    text = _read_input(args.file)
    if text is None:
        if args.json:
            # --json callers parse stdout: a refusal must still be a blocked report.
            print(
                Result(
                    input_chars=0,
                    redacted="",
                    blocked=True,
                    block_reasons=[
                        "unreadable input (I/O error, binary, UTF-16, or NUL bytes)"
                    ],
                ).to_json()
            )
        return 2
    literals = (
        collect_secret_literals(args.literal)
        if not args.no_env_secrets
        else list(args.literal)
    )
    allowlist = list(args.allowlist)
    if not args.no_default_allowlist:
        allowlist.extend(DEFAULT_ALLOWLIST)
    result = redact(
        text, literals=literals, allowlist=allowlist, block_severity=block_sev
    )

    # Layer 3: optional TruffleHog scan.
    if args.trufflehog:
        try:
            th_findings = trufflehog_scan(text)
        except RuntimeError as exc:
            return _refuse(result, str(exc), args)
        existing_cats = {f.category for f in result.findings}
        for f in th_findings:
            if f.category in existing_cats:
                for existing in result.findings:
                    if existing.category == f.category:
                        existing.count += 1
                        break
            else:
                result.findings.append(f)
                existing_cats.add(f.category)
        # Recompute the fail-closed gate over the merged finding set. Rebuilding
        # block_reasons from the (category-keyed) findings keeps exactly one
        # reason per blocking category and avoids the previous fragile substring
        # dedup (``f.category in br``), which could drop a reason whose category
        # string was a substring of another reason, or duplicate one otherwise.
        result.findings.sort(key=lambda f: (-int(f.severity), f.category))
        blocking = [f for f in result.findings if f.severity >= block_sev]
        result.block_reasons = [
            f"{f.count}× {f.category} ({f.severity.name.lower()})" for f in blocking
        ]
        result.blocked = bool(blocking)

    # Layer 6: optional prompt-injection surface scan. Advisory only — findings
    # are reported but never flip result.blocked, regardless of severity.
    if args.scan_injection:
        existing_cats = {f.category for f in result.findings}
        for f in scan_prompt_injection(text):
            if f.category not in existing_cats:
                result.findings.append(f)
                existing_cats.add(f.category)

    result.findings.sort(key=lambda f: (-int(f.severity), f.category))

    if args.json:
        _print_stdout(result.to_json())
    elif args.report:
        print_report(result)
    else:
        if result.blocked:
            print(
                "error: artifact blocked (fail-closed); run with --report for reasons",
                file=sys.stderr,
            )
            return 2
        out = result.redacted
        if args.out:
            try:
                _write_atomic(Path(args.out), out)
            except OSError as exc:
                print(f"error: cannot write {args.out}: {exc}", file=sys.stderr)
                return 2
        else:
            try:
                out_buf = getattr(sys.stdout, "buffer", None)
                if out_buf is not None:
                    data = _encode_output(out)
                    sys.stdout.flush()
                    out_buf.write(data)
                    out_buf.flush()
                else:
                    sys.stdout.write(out)
            except UnicodeEncodeError:
                print(
                    "error: stdout encoding cannot represent artifact", file=sys.stderr
                )
                return 2

    return 2 if result.blocked else 0


def _encode_output(text: str, *, report: bool = False) -> bytes:
    """Preserve the declared encoding; only ASCII streams opt into UTF-8.

    Reports may escape unrepresentable preview characters. Artifacts must not
    silently transcode or replace content for a non-ASCII declared encoding.
    Writing bytes preserves newlines, matching raw stdin reads.
    """
    encoding = sys.stdout.encoding or "utf-8"
    if encoding.lower().replace("_", "-") in {"ascii", "us-ascii", "ansi-x3.4-1968"}:
        encoding = "utf-8"
    return text.encode(encoding, errors="backslashreplace" if report else "strict")


def _print_stdout(text: str) -> None:
    """print()-shaped write that survives a stream encoding narrower than *text*.

    Reports and previews carry a U+2026 ellipsis, which an ASCII locale cannot
    encode through the text layer. Write bytes like the artifact path does.
    """
    buf = getattr(sys.stdout, "buffer", None)
    if buf is None:
        encoding = sys.stdout.encoding or "utf-8"
        safe = text.encode(encoding, errors="backslashreplace").decode(encoding)
        sys.stdout.write(safe + "\n")
        return
    data = _encode_output(text + "\n", report=True)
    sys.stdout.flush()
    buf.write(data)
    buf.flush()


def _stream_fd(path: Path) -> int | None:
    """The inherited fd *path* names, when it is a process stream.

    ``/dev/stdout`` is a symlink into ``/proc/self/fd``. Opening it for writing
    truncates the redirect target and uses a fresh file offset, so a caller
    that later writes to its own fd (``{ redact --out /dev/stdout f; echo ok; }
    > report``) overwrites or orphans what we wrote. Writing to the inherited
    fd keeps one shared offset and never truncates.
    """
    fixed = {"/dev/stdin": 0, "/dev/stdout": 1, "/dev/stderr": 2}
    current = os.fspath(path)
    for _ in range(40):
        if current in fixed:
            return fixed[current]
        match = re.fullmatch(r"/(?:dev|proc/self)/fd/(\d+)", current)
        if match:
            return int(match.group(1))
        try:
            target = os.readlink(current)
        except OSError:
            return None
        if os.path.isabs(target):
            current = target
        else:
            current = os.path.normpath(os.path.join(os.path.dirname(current), target))
    return None


def _write_in_place(path: Path, data: bytes) -> None:
    """Write *data* to *path* without a sibling rename.

    Used when mkstemp or os.replace cannot run (read-only directory, sticky
    dir holding another user's file). ``open(path, "wb")`` truncates first, so
    a later write error would destroy the original; keep a copy and restore it.
    An unreadable pre-image is refused before truncation: without it a failed
    write cannot be rolled back.
    """
    try:
        original: bytes | None = path.read_bytes()
    except FileNotFoundError:
        original = None

    try:
        with open(path, "wb") as fh:
            fh.write(data)
            fh.flush()
    except BaseException:
        if original is not None:
            try:
                with open(path, "wb") as fh:
                    fh.write(original)
                    fh.flush()
            except OSError:
                pass
        raise


def _new_file_mode(directory: Path) -> int:
    """The mode a plain ``open()`` would give a new file in *directory*.

    The kernel applies the umask to a short-lived empty file. ``os.umask`` can
    only be read by setting it, for every thread of the process at once.
    """
    probe = directory / f".redact-{secrets.token_hex(8)}.probe"
    fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        return stat.S_IMODE(os.fstat(fd).st_mode)
    finally:
        os.close(fd)
        os.unlink(probe)


def _write_atomic(path: Path, text: str) -> None:
    """Write *text* to *path* via a sibling temp file and rename.

    ``open(path, "w")`` truncates before encoding, so an encode or disk error
    would destroy the existing file (e.g. ``redact - --out f < f``).
    """
    data = text.encode("utf-8")
    # A device, FIFO or /dev/stdout cannot be replaced by a rename: swapping
    # /dev/null for a regular file would capture every later write to it.
    # Write through such targets, as open(path, "w") always did.
    try:
        existing = os.stat(path)
    except FileNotFoundError:
        existing = None
    # os.stat follows symlinks, so `/dev/stdout` redirected to a regular file
    # looks regular. Renaming there would swap a new inode in at the redirect
    # target while the shell's fd 1 keeps the old one, losing later writes.
    stream_fd = _stream_fd(path)
    if stream_fd is not None:
        while data:
            n = os.write(stream_fd, data)
            # POSIX write() may return 0 on a non-blocking fd instead of
            # EAGAIN. data[0:] is a no-op, so the loop would spin forever.
            if n == 0:
                raise OSError("write returned 0 bytes")
            data = data[n:]
        return
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        with open(path, "wb") as fh:
            fh.write(data)
        return
    # Replace the symlink's target, not the link, and keep the file's mode
    # (a new file gets the mode open() would give it, not mkstemp's 0600).
    path = Path(os.path.realpath(path))
    try:
        mode: int | None = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = None
    else:
        # os.replace only needs write permission on the *directory*, so the
        # atomic path would silently replace a target that the old
        # open(path, "w") refused with PermissionError -- detaching hardlinks
        # and resetting ownership as a side effect. Keep the old contract.
        if not os.access(path, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
    try:
        if mode is None:
            mode = _new_file_mode(path.parent)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    except OSError:
        # A writable file inside a non-writable directory: the atomic path
        # needs a temp file beside the target, the in-place write it replaced
        # did not, so keep the in-place write as the fallback.
        _write_in_place(path, data)
        return
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        try:
            os.replace(tmp, path)
        except OSError:
            # Sticky world-writable directory (EPERM) or a bind-mounted file
            # (EBUSY): replacing fails, writing the file itself does not.
            _write_in_place(path, data)
            Path(tmp).unlink(missing_ok=True)
            return
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def print_report(result: Result) -> None:
    """Print a human-readable findings report."""
    status = "BLOCKED (fail-closed)" if result.blocked else "OK"
    _print_stdout(f"status: {status}")
    if result.block_reasons:
        _print_stdout("block reasons: " + ", ".join(result.block_reasons))
    _print_stdout(f"input chars: {result.input_chars}")
    if result.findings:
        _print_stdout("findings:")
        for f in result.findings:
            _print_stdout(
                f"  - {f.severity.name.lower():8} {f.category:18} x{f.count:<4} {f.preview}"
            )
    else:
        _print_stdout("findings: none")


def _build_sanitize_doc_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="redact sanitize-doc",
        description="Scan a Markdown document for formula / HTML / metadata injection.",
    )
    ap.add_argument("file", help="file to scan (use - for stdin)")
    ap.add_argument(
        "--report",
        action="store_true",
        help="print findings report (default: silent unless --json)",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="machine-readable JSON report (implies --report)",
    )
    ap.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero on any finding, not only when blocked",
    )
    ap.add_argument(
        "--block-severity",
        default="high",
        help="minimum severity that sets result.blocked (default: high)",
    )
    return ap


def _main_sanitize_doc(argv: list[str] | None = None) -> int:
    """Entry point for the ``redact sanitize-doc`` subcommand."""
    ap = _build_sanitize_doc_parser()
    args = ap.parse_args(argv)

    try:
        block_sev = Severity.parse(args.block_severity)
    except KeyError:
        print(f"error: unknown severity {args.block_severity!r}", file=sys.stderr)
        return 1

    text = _read_input(args.file)
    if text is None:
        if args.json:
            # --json callers parse stdout: a refusal must still be a blocked report.
            print(
                json.dumps(
                    {
                        "input_chars": 0,
                        "blocked": True,
                        "findings": [],
                        "block_reasons": [
                            "unreadable input (I/O error, binary, UTF-16, or NUL bytes)"
                        ],
                    }
                )
            )
        return 2
    result = scan_document(text, block_severity=block_sev)

    if args.json:
        _print_stdout(json.dumps(result.to_dict()))
    elif args.report or result.findings:
        status = (
            "BLOCKED" if result.blocked else ("FINDINGS" if result.findings else "OK")
        )
        _print_stdout(f"status: {status}")
        _print_stdout(f"input chars: {result.input_chars}")
        if result.findings:
            _print_stdout("findings:")
            for f in result.findings:
                _print_stdout(
                    f"  - {f.severity.name.lower():8} {f.category:18} x{f.count:<4} {f.preview}"
                )
        else:
            _print_stdout("findings: none")

    if args.strict and result.findings:
        return 2
    return 2 if result.blocked else 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns exit code (0 = ok, 2 = blocked)."""
    if argv is None:
        argv = sys.argv[1:]

    # Dispatch to sanitize-doc subcommand before the main redact parser sees it.
    if argv and argv[0] == "sanitize-doc":
        return _main_sanitize_doc(argv[1:])

    return _main_redact(argv)


if __name__ == "__main__":
    sys.exit(main())
