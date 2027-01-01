"""LSP tool for gptme - provides code intelligence via Language Server Protocol.

This tool provides access to LSP features:
- diagnostics: Get errors/warnings for a file
- definition: Jump to definition (Phase 2.1)
- references: Find all references (Phase 2.1)
- hover: Get documentation (Phase 2.1)
- rename: Rename symbols across project (Phase 2.2)
- actions: Get code actions/quick fixes (Phase 3)
- symbols: Search for symbols across workspace (Phase 3)
- format: Format document using LSP (Phase 4)
- signature: Get function signature help (Phase 4)
- hints: Get inlay hints showing parameter names and types (Phase 5)
- callers: Find functions that call a symbol (Phase 5)
- callees: Find functions called by a symbol (Phase 5)
- tokens: Get semantic tokens for syntax highlighting (Phase 6)
- links: Get document links (URLs, file paths) (Phase 6)
- lens: Get code lenses (actionable annotations) (Phase 6)

Uses proper LSP protocol to communicate with language servers generically,
supporting pyright (Python), typescript-language-server (JS/TS), gopls (Go),
rust-analyzer (Rust), and any other LSP-compliant server.
"""

import logging
import re
import shutil
import subprocess
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING

from gptme.message import Message
from gptme.tools.base import ConfirmFunc, Parameter, ToolSpec

from ..lsp_client import (
    KNOWN_SERVERS,
    CallHierarchyCall,
    CallHierarchyItem,
    HoverInfo,
    InlayHint,
    Location,
    LSPManager,
    LSPServer,
    SemanticToken,
    SignatureInfo,
    SymbolInfo,
    TextEdit,
    WorkspaceEdit,
)
from ..workspace_files import changed_files

if TYPE_CHECKING:
    from gptme.commands import CommandContext
    from gptme.tools.base import ConfirmFunc  # noqa: F811

logger = logging.getLogger(__name__)

# `lsp check` runs the server once per file, so it stops after this many.
MAX_CHECK_FILES = 10

# Extension to language mapping for LSP server selection
EXTENSION_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
}

# Global server instances (per workspace/language)
_servers: dict[str, LSPServer] = {}


def _get_workspace() -> Path | None:
    """Get the current workspace directory."""
    # Try to find git root
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return Path(result.stdout.strip())
    except Exception:
        pass

    # Fall back to current directory
    return Path.cwd()


def _get_or_start_server(language: str, workspace: Path) -> LSPServer | None:
    """Get or start an LSP server for the given language.

    Uses proper LSP protocol for generic language server support.
    """
    global _servers
    key = f"{workspace}:{language}"

    if key in _servers:
        server = _servers[key]
        if server.process and server.process.poll() is None:
            return server
        # Server died, remove and restart
        del _servers[key]

    # Check if server command is known and available
    if language not in KNOWN_SERVERS:
        logger.debug(f"No known LSP server for {language}")
        return None

    command = KNOWN_SERVERS[language]
    server_binary = command[0]

    # Check if server is available
    if not shutil.which(server_binary):
        logger.debug(f"LSP server not found: {server_binary}")
        return None

    # Start the server
    server = LSPServer(name=server_binary, command=command, workspace=workspace)
    if server.start():
        _servers[key] = server
        return server
    return None


def _server_installed(suffix: str) -> bool:
    """Whether a known language server binary exists for this file suffix.

    Only looks at the path; it starts nothing, so it is cheap for files that
    ``check`` is not going to diagnose anyway.
    """
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    command = KNOWN_SERVERS.get(language) if language else None
    return bool(command and shutil.which(command[0]))


def _get_lsp_diagnostics(file: Path, workspace: Path | None = None) -> str | None:
    """Get diagnostics using proper LSP protocol.

    Works with any LSP-compliant server (pyright, typescript-language-server, etc.)
    Returns formatted diagnostics string, or None if LSP not available.
    """

    # Determine language from file extension
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None

    if workspace is None:
        workspace = _get_workspace() or file.parent

    # Get or start server
    server = _get_or_start_server(language, workspace)
    if server is None:
        return None

    # Get diagnostics
    diagnostics = server.get_diagnostics(file)

    if not diagnostics:
        return "✅ No errors or warnings found."

    # Format diagnostics
    lines = []
    error_count = sum(1 for d in diagnostics if d.severity == "error")
    warning_count = sum(1 for d in diagnostics if d.severity == "warning")
    info_count = len(diagnostics) - error_count - warning_count

    for diag in diagnostics:
        sev_emoji = {"error": "❌", "warning": "⚠️", "info": "ℹ️", "hint": "💡"}.get(
            diag.severity, "ℹ️"
        )
        lines.append(f"{sev_emoji} Line {diag.line}: {diag.message}")
        if diag.code:
            lines[-1] += f" ({diag.code})"

    summary = []
    if error_count:
        summary.append(f"{error_count} error(s)")
    if warning_count:
        summary.append(f"{warning_count} warning(s)")
    if info_count:
        summary.append(f"{info_count} info")

    header = f"Found {', '.join(summary)}:\n\n" if summary else ""
    return header + "\n".join(lines)


# Note: Removed hardcoded _run_pyright() and _run_typescript_diagnostics() functions.
# The plugin now uses the generic LSP protocol via _get_lsp_diagnostics() which
# works with any LSP-compliant server (pyright, typescript-language-server, gopls, etc.)


def _parse_position(target: str) -> tuple[Path, int, int]:
    """Parse a position string like 'file.py:10:5' into (path, line, col).

    Args:
        target: Position string in format 'file:line:col' or 'file:line'

    Returns:
        Tuple of (Path, line, column) - line and column are 1-indexed

    Raises:
        ValueError: If target format is invalid

    Note:
        Handles Windows paths with drive letters (e.g., C:/path/file.py:10:5)
    """
    # Handle Windows drive letters (e.g., C:/path/file.py:10:5)
    # We need to be careful not to split on the drive letter colon
    if len(target) >= 2 and target[1] == ":" and target[0].isalpha():
        # Windows path - split only from after the drive letter
        rest = target[2:]
        parts = rest.rsplit(":", 2)
        # Reconstruct file path with drive letter
        if len(parts) >= 1:
            parts[0] = target[0:2] + parts[0]
    else:
        parts = target.rsplit(":", 2)

    if len(parts) < 2:
        raise ValueError(
            f"Invalid position format: {target}. Expected 'file:line' or 'file:line:col'"
        )

    if len(parts) == 2:
        file_path, line_str = parts
        col = 1
    else:
        file_path, line_str, col_str = parts
        try:
            col = int(col_str)
        except ValueError:
            raise ValueError(f"Invalid column number: {col_str}")

    try:
        line = int(line_str)
    except ValueError:
        raise ValueError(f"Invalid line number: {line_str}")

    return Path(file_path), line, col


def _get_lsp_definition(
    file: Path, line: int, column: int, workspace: Path | None = None
) -> list[Location] | None:
    """Get definition location(s) for a symbol using LSP.

    Returns list of Location objects, or None if LSP not available.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return None

    return server.get_definition(file, line, column)


def _get_lsp_references(
    file: Path, line: int, column: int, workspace: Path | None = None
) -> list[Location] | None:
    """Find all references to a symbol using LSP.

    Returns list of Location objects, or None if LSP not available.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return None

    return server.get_references(file, line, column)


def _get_lsp_hover(
    file: Path, line: int, column: int, workspace: Path | None = None
) -> HoverInfo | None:
    """Get hover information for a symbol using LSP.

    Returns HoverInfo object, or None if LSP not available or no info.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return None

    return server.get_hover(file, line, column)


def _get_lsp_rename(
    file: Path, line: int, column: int, new_name: str, workspace: Path | None = None
) -> WorkspaceEdit | None:
    """Rename a symbol using LSP.

    Returns WorkspaceEdit containing all changes, or None if LSP not available.
    Uses prepare_rename to validate the symbol can be renamed first.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return None

    # Validate rename is possible using prepare_rename (optional server feature)
    # This provides better error messages and catches non-renameable symbols early
    prepare_result = server.prepare_rename(file, line, column)
    if prepare_result is None:
        logger.debug(
            "prepare_rename returned None - symbol may not be renameable or "
            "server doesn't support prepareRename"
        )
        # Continue anyway - not all servers support prepareRename

    return server.rename(file, line, column, new_name)


def _get_lsp_format(
    file: Path,
    workspace: Path | None = None,
    tab_size: int = 4,
    insert_spaces: bool = True,
) -> list[TextEdit] | None:
    """Format a document using LSP.

    Returns list of TextEdit objects to apply, or None if LSP not available.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return None

    return server.format_document(file, tab_size, insert_spaces)


def _get_lsp_signature(
    file: Path, line: int, column: int, workspace: Path | None = None
) -> SignatureInfo | None:
    """Get signature help for a function call using LSP.

    Returns SignatureInfo object or None if LSP not available.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return None

    return server.get_signature_help(file, line, column)


def _get_lsp_inlay_hints(
    file: Path,
    start_line: int = 1,
    end_line: int | None = None,
    workspace: Path | None = None,
) -> list[InlayHint]:
    """Get inlay hints for a file range using LSP (Phase 5).

    Returns list of InlayHint objects or empty list if LSP not available.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return []

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return []

    return server.get_inlay_hints(file, start_line, end_line)


def _get_lsp_callers(
    file: Path, line: int, column: int, workspace: Path | None = None
) -> tuple[CallHierarchyItem | None, list[CallHierarchyCall]]:
    """Get callers of a symbol using LSP call hierarchy (Phase 5).

    Returns tuple of (target item, list of callers) or (None, []) if not available.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None, []

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return None, []

    # First, prepare the call hierarchy
    items = server.prepare_call_hierarchy(file, line, column)
    if not items:
        return None, []

    target = items[0]
    callers = server.get_incoming_calls(target)
    return target, callers


def _get_lsp_callees(
    file: Path, line: int, column: int, workspace: Path | None = None
) -> tuple[CallHierarchyItem | None, list[CallHierarchyCall]]:
    """Get callees of a symbol using LSP call hierarchy (Phase 5).

    Returns tuple of (target item, list of callees) or (None, []) if not available.
    """
    suffix = file.suffix.lower()
    language = EXTENSION_TO_LANGUAGE.get(suffix)
    if not language:
        return None, []

    if workspace is None:
        workspace = _get_workspace() or file.parent

    server = _get_or_start_server(language, workspace)
    if server is None:
        return None, []

    # First, prepare the call hierarchy
    items = server.prepare_call_hierarchy(file, line, column)
    if not items:
        return None, []

    target = items[0]
    callees = server.get_outgoing_calls(target)
    return target, callees


# Trailing arguments that may follow the path or position in ``target``,
# as (pattern, maximum count). Actions not listed take a single argument.
_TARGET_SUFFIXES = {
    "rename": (r"\S+", 1),  # new_name
    "actions": (r"\d+:\d+", 1),  # end_line:end_col
    "format": (r"\d+|(?i:tabs|spaces)", 2),  # tab_size, tabs|spaces
    "hints": (r"\d+|\d*:\d*", 1),  # start:end
    "tokens": (r"\d+|\d*:\d*", 1),  # start:end
}


def _split_target(action: str, target: str) -> list[str]:
    """Split a native tool call's ``target`` into arguments, keeping paths whole."""
    head = target.strip()
    if not head:
        return []
    pattern, count = _TARGET_SUFFIXES.get(action.lower(), ("", 0))
    suffixes: list[str] = []
    while len(suffixes) < count:
        parts = head.rsplit(maxsplit=1)
        if len(parts) < 2 or not re.fullmatch(pattern, parts[1]):
            break
        head = parts[0]
        suffixes.insert(0, parts[1])
    if len(head) > 1 and head[0] == head[-1] and head[0] in "\"'":
        head = head[1:-1]
    return [head, *suffixes]


def execute(
    code: str | None,
    args: list[str] | None,
    kwargs: dict[str, str] | None,
    confirm: "ConfirmFunc | None" = None,
) -> Message:
    """Execute the LSP tool.

    Usage:
        lsp diagnostics <file>     - Get errors/warnings for a file
        lsp definition <file:line:col> - Jump to definition
        lsp references <file:line:col> - Find all references
        lsp hover <file:line:col>      - Get documentation/type info
        lsp rename <file:line:col> <new_name> - Rename symbol across project
        lsp status                 - Show available language servers
        lsp check                  - Run diagnostics on all changed files
    """
    if not args and kwargs and kwargs.get("action"):
        # Native tool calls pass the declared parameters as kwargs, not args.
        args = [
            kwargs["action"],
            *_split_target(kwargs["action"], kwargs.get("target") or ""),
        ]
    elif not args and code and code.strip():
        # An ``lsp`` block carries the command in its body, one per line.
        lines = [line.strip() for line in code.splitlines() if line.strip()]
        if len(lines) > 1:
            replies = [execute(line, None, None, confirm).content for line in lines]
            return Message("system", "\n\n".join(replies))
        parts = lines[0].split(None, 1)
        if parts and parts[0].lower() == "lsp":
            parts = parts[1].split(None, 1) if len(parts) > 1 else []
        if parts:
            body_action = parts[0]
            body_target = parts[1] if len(parts) > 1 else ""
            args = [body_action, *_split_target(body_action, body_target)]
    if args is None or not args:
        return Message(
            "system",
            "Usage: lsp <action> [args]\n\n"
            "Actions:\n"
            "  diagnostics <file>       - Get errors/warnings for a file\n"
            "  definition <file:line:col> - Jump to symbol definition\n"
            "  references <file:line:col> - Find all references to symbol\n"
            "  hover <file:line:col>      - Get documentation/type info\n"
            "  rename <file:line:col> <new_name> - Rename symbol across project\n"
            "  actions <file:line:col>  - Get code actions/quick fixes\n"
            "  symbols <query>          - Search for symbols across workspace\n"
            "  format <file>            - Format document using LSP\n"
            "  signature <file:line:col> - Get function signature help\n"
            "  hints <file> [start:end] - Get inlay hints (parameter names, types)\n"
            "  callers <file:line:col>  - Find functions that call this symbol\n"
            "  callees <file:line:col>  - Find functions called by this symbol\n"
            "  status                   - Show available language servers\n"
            "  check                    - Run diagnostics on all changed files (git)",
        )

    action = args[0].lower()
    workspace = _get_workspace()

    if action == "diagnostics":
        if len(args) < 2:
            return Message("system", "Usage: lsp diagnostics <file>")

        file_path = args[1]
        file = Path(file_path)

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        # Determine file type and run appropriate checker
        suffix = file.suffix.lower()

        supported_extensions = {
            ".py",
            ".pyi",
            ".ts",
            ".tsx",
            ".js",
            ".jsx",
            ".go",
            ".rs",
        }
        if suffix not in supported_extensions:
            return Message(
                "system",
                f"Unsupported file type: {suffix}\n\n"
                "Supported: .py, .pyi (Python), .ts, .tsx, .js, .jsx (TypeScript/JavaScript), "
                ".go (Go), .rs (Rust)",
            )

        # Use proper LSP protocol (generic, works with any language server)
        result = _get_lsp_diagnostics(file, workspace)

        # If LSP server isn't available, provide helpful installation instructions
        if result is None:
            install_hints = {
                ".py": "pyright (npm install -g pyright) or pylsp (pip install python-lsp-server)",
                ".pyi": "pyright (npm install -g pyright) or pylsp (pip install python-lsp-server)",
                ".ts": "typescript-language-server (npm install -g typescript-language-server typescript)",
                ".tsx": "typescript-language-server (npm install -g typescript-language-server typescript)",
                ".js": "typescript-language-server (npm install -g typescript-language-server typescript)",
                ".jsx": "typescript-language-server (npm install -g typescript-language-server typescript)",
                ".go": "gopls (go install golang.org/x/tools/gopls@latest)",
                ".rs": "rust-analyzer (rustup component add rust-analyzer)",
            }
            hint = install_hints.get(
                suffix, "the appropriate LSP server for this language"
            )
            return Message(
                "system",
                f"No LSP server available for {suffix} files.\n\nInstall: {hint}",
            )

        return Message("system", f"**Diagnostics for {file.name}**\n\n{result}")

    elif action == "definition":
        if len(args) < 2:
            return Message("system", "Usage: lsp definition <file:line:col>")

        try:
            file, line, col = _parse_position(args[1])
        except ValueError as e:
            return Message("system", f"Error: {e}")

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        locations = _get_lsp_definition(file, line, col, workspace)

        if locations is None:
            suffix = file.suffix.lower()
            return Message(
                "system",
                f"No LSP server available for {suffix} files.\n\n"
                "Install the appropriate language server to enable this feature.",
            )

        if not locations:
            return Message(
                "system", f"No definition found for symbol at {file.name}:{line}:{col}"
            )

        # Format results
        lines = [f"**Definition for symbol at {file.name}:{line}:{col}**\n"]
        for loc in locations:
            lines.append(f"📍 {loc}")
        return Message("system", "\n".join(lines))

    elif action == "references":
        if len(args) < 2:
            return Message("system", "Usage: lsp references <file:line:col>")

        try:
            file, line, col = _parse_position(args[1])
        except ValueError as e:
            return Message("system", f"Error: {e}")

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        locations = _get_lsp_references(file, line, col, workspace)

        if locations is None:
            suffix = file.suffix.lower()
            return Message(
                "system",
                f"No LSP server available for {suffix} files.\n\n"
                "Install the appropriate language server to enable this feature.",
            )

        if not locations:
            return Message(
                "system", f"No references found for symbol at {file.name}:{line}:{col}"
            )

        # Format results
        lines = [
            f"**References for symbol at {file.name}:{line}:{col}** ({len(locations)} found)\n"
        ]
        for loc in locations:
            lines.append(f"📍 {loc}")
        return Message("system", "\n".join(lines))

    elif action == "hover":
        if len(args) < 2:
            return Message("system", "Usage: lsp hover <file:line:col>")

        try:
            file, line, col = _parse_position(args[1])
        except ValueError as e:
            return Message("system", f"Error: {e}")

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        hover_info = _get_lsp_hover(file, line, col, workspace)

        if hover_info is None:
            suffix = file.suffix.lower()
            return Message(
                "system",
                f"No hover information available for symbol at {file.name}:{line}:{col}\n\n"
                "This could mean:\n"
                "- No LSP server is available\n"
                "- The position doesn't point to a symbol\n"
                "- The language server doesn't have info for this symbol",
            )

        return Message(
            "system",
            f"**Hover info at {file.name}:{line}:{col}**\n\n{hover_info.contents}",
        )

    elif action == "rename":
        if len(args) < 3:
            return Message("system", "Usage: lsp rename <file:line:col> <new_name>")

        try:
            file, line, col = _parse_position(args[1])
        except ValueError as e:
            return Message("system", f"Error: {e}")

        new_name = args[2]

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        workspace_edit = _get_lsp_rename(file, line, col, new_name, workspace)

        if workspace_edit is None:
            return Message(
                "system",
                f"Cannot rename symbol at {file.name}:{line}:{col}\n\n"
                "This could mean:\n"
                "- No LSP server is available\n"
                "- The position doesn't point to a renameable symbol\n"
                "- The language server doesn't support rename",
            )

        # Format the workspace edit for display
        lines = [
            f"**Rename to '{new_name}'** - {workspace_edit.edit_count} edit(s) in {workspace_edit.file_count} file(s)\n"
        ]

        for file_path, edits in workspace_edit.edits_by_file.items():
            rel_path = Path(file_path)
            if workspace and rel_path.is_absolute():
                try:
                    rel_path = rel_path.relative_to(workspace)
                except ValueError:
                    pass

            lines.append(f"\n**{rel_path}**")
            for edit in edits:
                lines.append(
                    f"  - Line {edit.start_line}:{edit.start_column}-{edit.end_line}:{edit.end_column}: "
                    f"`{edit.new_text}`"
                )

        lines.append(
            "\n\n⚠️ **Note:** These changes are shown for preview only. "
            "Use the patch tool to apply the edits to each file."
        )

        return Message("system", "\n".join(lines))

    elif action == "format":
        if len(args) < 2:
            return Message("system", "Usage: lsp format <file>")

        file_path = args[1]
        file = Path(file_path)

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        # Parse optional formatting options
        tab_size = 4
        insert_spaces = True
        if len(args) >= 3:
            try:
                tab_size = int(args[2])
            except ValueError:
                pass
        if len(args) >= 4:
            insert_spaces = args[3].lower() != "tabs"

        edits_result = _get_lsp_format(file, workspace, tab_size, insert_spaces)

        if edits_result is None:
            suffix = file.suffix.lower()
            hint = " Pyright cannot; use `ruff format`." if suffix == ".py" else ""
            return Message(
                "system",
                f"No formatting available for {suffix} files: the language server "
                f"is missing, did not answer or cannot format.{hint}",
            )

        edits = edits_result  # Type narrowing: edits is now list[TextEdit]

        if not edits:
            return Message("system", f"✅ {file.name} is already properly formatted.")

        # Format and show the edits
        lines = [f"**Format {file.name}** - {len(edits)} edit(s)\n"]

        # Group edits by line for cleaner display
        for edit in edits[:20]:  # Limit display to 20 edits
            if edit.start_line == edit.end_line:
                preview = (
                    edit.new_text[:50] + "..."
                    if len(edit.new_text) > 50
                    else edit.new_text
                )
                preview = preview.replace("\n", "\\n")
                lines.append(f"  - Line {edit.start_line}: `{preview}`")
            else:
                lines.append(
                    f"  - Lines {edit.start_line}-{edit.end_line}: {len(edit.new_text)} chars"
                )

        if len(edits) > 20:
            lines.append(f"\n  ... and {len(edits) - 20} more edit(s)")

        lines.append(
            "\n\n⚠️ **Note:** These changes are shown for preview only. "
            "Use the patch tool to apply the edits."
        )

        return Message("system", "\n".join(lines))

    elif action == "signature":
        if len(args) < 2:
            return Message("system", "Usage: lsp signature <file:line:col>")

        try:
            file, line, col = _parse_position(args[1])
        except ValueError as e:
            return Message("system", f"Error: {e}")

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        sig_info = _get_lsp_signature(file, line, col, workspace)

        if sig_info is None or not sig_info.signatures:
            return Message(
                "system",
                f"No signature help available at {file.name}:{line}:{col}\n\n"
                "This could mean:\n"
                "- No LSP server is available\n"
                "- The position is not inside a function call\n"
                "- The language server doesn't have signature info",
            )

        # Format signature help
        lines = [f"**Signature help at {file.name}:{line}:{col}**\n"]

        for i, sig in enumerate(sig_info.signatures):
            prefix = "→ " if i == sig_info.active_signature else "  "
            lines.append(f"{prefix}`{sig.label}`")

            if sig.documentation:
                # Truncate long documentation
                doc = (
                    sig.documentation[:200] + "..."
                    if len(sig.documentation) > 200
                    else sig.documentation
                )
                lines.append(f"\n{doc}\n")

            # Show parameters if available
            if sig.parameters:
                lines.append("\n**Parameters:**")
                for j, param in enumerate(sig.parameters):
                    active = "→ " if sig_info.active_parameter == j else "  "
                    param_line = f"{active}{param.label}"
                    if param.documentation:
                        param_doc = (
                            param.documentation[:100] + "..."
                            if len(param.documentation) > 100
                            else param.documentation
                        )
                        param_line += f" - {param_doc}"
                    lines.append(param_line)

        return Message("system", "\n".join(lines))

    elif action == "hints":
        if len(args) < 2:
            return Message("system", "Usage: lsp hints <file> [start:end]")

        file_path = args[1]
        file = Path(file_path)

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        # Parse optional line range
        start_line = 1
        end_line = None
        if len(args) >= 3:
            range_str = args[2]
            if ":" in range_str:
                parts = range_str.split(":")
                try:
                    start_line = int(parts[0]) if parts[0] else 1
                    end_line = int(parts[1]) if parts[1] else None
                except ValueError:
                    return Message(
                        "system", f"Invalid range: {range_str}. Use start:end"
                    )

        hints = _get_lsp_inlay_hints(file, start_line, end_line, workspace)

        if not hints:
            return Message(
                "system",
                f"No inlay hints available for {file.name}\n\n"
                "This could mean:\n"
                "- No LSP server is available\n"
                "- The language server doesn't support inlay hints\n"
                "- No hints are configured in the server",
            )

        # Format hints by line
        lines = [f"**Inlay hints for {file.name}**\n"]
        hints_by_line: dict[int, list[InlayHint]] = {}
        for inlay_hint in hints:
            hints_by_line.setdefault(inlay_hint.line, []).append(inlay_hint)

        for line_num in sorted(hints_by_line.keys()):
            line_hints = hints_by_line[line_num]
            hint_strs = [
                f"{h.label}" + (f" ({h.kind})" if h.kind else "")
                for h in sorted(line_hints, key=lambda h: h.column)
            ]
            lines.append(f"Line {line_num}: {', '.join(hint_strs)}")

        return Message("system", "\n".join(lines))

    elif action == "callers":
        if len(args) < 2:
            return Message("system", "Usage: lsp callers <file:line:col>")

        try:
            file, line, col = _parse_position(args[1])
        except ValueError as e:
            return Message("system", f"Error: {e}")

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        target, callers = _get_lsp_callers(file, line, col, workspace)

        if target is None:
            return Message(
                "system",
                f"No call hierarchy available at {file.name}:{line}:{col}\n\n"
                "This could mean:\n"
                "- No LSP server is available\n"
                "- The position is not on a callable symbol\n"
                "- The language server doesn't support call hierarchy",
            )

        if not callers:
            return Message(
                "system",
                f"**No callers found for `{target.name}`**\n\n"
                f"The {target.kind} `{target.name}` at {target.file.name}:{target.line} "
                "is not called from anywhere in the workspace.",
            )

        # Format callers
        lines = [f"**Callers of `{target.name}` ({target.kind})**\n"]
        lines.append(f"Target: {target.file.name}:{target.line}\n")

        for call in callers:
            caller = call.item
            call_sites = ", ".join(f"L{line_num}" for line_num, _ in call.from_ranges)
            lines.append(
                f"- `{caller.name}` ({caller.kind}) at {caller.file.name}:{caller.line}"
                + (f" - calls at {call_sites}" if call.from_ranges else "")
            )

        return Message("system", "\n".join(lines))

    elif action == "callees":
        if len(args) < 2:
            return Message("system", "Usage: lsp callees <file:line:col>")

        try:
            file, line, col = _parse_position(args[1])
        except ValueError as e:
            return Message("system", f"Error: {e}")

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        target, callees = _get_lsp_callees(file, line, col, workspace)

        if target is None:
            return Message(
                "system",
                f"No call hierarchy available at {file.name}:{line}:{col}\n\n"
                "This could mean:\n"
                "- No LSP server is available\n"
                "- The position is not on a callable symbol\n"
                "- The language server doesn't support call hierarchy",
            )

        if not callees:
            return Message(
                "system",
                f"**No callees found for `{target.name}`**\n\n"
                f"The {target.kind} `{target.name}` at {target.file.name}:{target.line} "
                "doesn't call any other functions.",
            )

        # Format callees
        lines = [f"**Functions called by `{target.name}` ({target.kind})**\n"]
        lines.append(f"Source: {target.file.name}:{target.line}\n")

        for call in callees:
            callee = call.item
            call_sites = ", ".join(f"L{line_num}" for line_num, _ in call.from_ranges)
            lines.append(
                f"- `{callee.name}` ({callee.kind}) at {callee.file.name}:{callee.line}"
                + (f" - called at {call_sites}" if call.from_ranges else "")
            )

        return Message("system", "\n".join(lines))

    elif action == "actions":
        # Get code actions for a location
        if len(args) < 2:
            return Message(
                "system",
                "Usage: lsp actions <file:line:col> [end_line:end_col]\n\n"
                "Examples:\n"
                "  lsp actions src/main.py:10:5\n"
                "  lsp actions src/main.py:10:5 15:10  (for a range)",
            )

        try:
            file, line, col = _parse_position(args[1])
        except ValueError as e:
            return Message("system", f"Error: {e}")

        # Make absolute if relative
        if not file.is_absolute() and workspace:
            file = workspace / file

        if not file.exists():
            return Message("system", f"Error: File not found: {file}")

        # Parse optional end position
        end_line = line
        end_col = col
        if len(args) > 2:
            end_parts = args[2].split(":")
            if len(end_parts) >= 2:
                try:
                    end_line = int(end_parts[0])
                    end_col = int(end_parts[1])
                except ValueError:
                    pass

        # Get language and server
        suffix = file.suffix.lower()
        language = EXTENSION_TO_LANGUAGE.get(suffix)
        if not language:
            return Message(
                "system",
                f"Unsupported file type: {suffix}\n\n"
                "Supported: Python (.py), TypeScript/JS (.ts, .js), Go (.go), Rust (.rs)",
            )

        server = _get_or_start_server(language, workspace or file.parent)
        if not server:
            return Message(
                "system",
                f"No LSP server available for {language}.\n\n"
                f"Install the appropriate server (e.g., pyright for Python).",
            )

        # Get code actions
        code_actions = server.get_code_actions(file, line, col, end_line, end_col)

        if not code_actions:
            return Message(
                "system",
                f"No code actions available at {file.name}:{line}:{col}",
            )

        # Format results
        result_lines = [f"**Code Actions at {file.name}:{line}:{col}**\n"]
        for i, ca in enumerate(code_actions, 1):
            preferred = " ⭐" if ca.is_preferred else ""
            kind = f"[{ca.kind}] " if ca.kind else ""
            result_lines.append(f"{i}. {kind}{ca.title}{preferred}")

            if ca.edit:
                result_lines.append(
                    f"   → {ca.edit.edit_count} edit(s) in {ca.edit.file_count} file(s)"
                )

        return Message("system", "\n".join(result_lines))

    elif action == "symbols":
        # Search for symbols across workspace
        if len(args) < 2:
            return Message(
                "system",
                "Usage: lsp symbols <query>\n\n"
                "Examples:\n"
                "  lsp symbols User          (find symbols containing 'User')\n"
                "  lsp symbols process_      (find symbols starting with 'process_')\n"
                '  lsp symbols ""            (list all symbols - may be slow)',
            )

        query = args[1]

        if workspace is None:
            return Message("system", "Error: Could not determine workspace")

        # Try each available language server
        all_symbols: list[SymbolInfo] = []
        servers_tried = []

        for language, patterns in (
            ("python", ["*.py", "*.pyi"]),
            ("typescript", ["*.ts", "*.tsx", "*.js", "*.jsx"]),
            ("go", ["*.go"]),
            ("rust", ["*.rs"]),
        ):
            server = _get_or_start_server(language, workspace)
            if server:
                servers_tried.append(language)
                server.open_any_file(patterns)
                symbols = server.get_workspace_symbols(query)
                all_symbols.extend(symbols)

        if not servers_tried:
            return Message(
                "system",
                "No LSP servers available.\n\n"
                "Install appropriate servers (pyright, typescript-language-server, gopls, rust-analyzer).",
            )

        if not all_symbols:
            return Message(
                "system",
                f"No symbols found matching '{query}'\n\n"
                f"Servers queried: {', '.join(servers_tried)}",
            )

        # Group by kind for cleaner output
        symbols_by_kind: dict[str, list[SymbolInfo]] = {}
        for sym in all_symbols:
            if sym.kind not in symbols_by_kind:
                symbols_by_kind[sym.kind] = []
            symbols_by_kind[sym.kind].append(sym)

        # Format results (limit to 50 to avoid overwhelming output)
        result_lines = [f"**Workspace Symbols matching '{query}'**\n"]
        total_shown = 0
        max_symbols = 50

        for kind in sorted(symbols_by_kind.keys()):
            if total_shown >= max_symbols:
                break

            symbols = symbols_by_kind[kind]
            result_lines.append(f"\n### {kind.title()}s ({len(symbols)})")

            for sym in symbols[: max_symbols - total_shown]:
                container = f" in {sym.container_name}" if sym.container_name else ""
                result_lines.append(f"- `{sym.name}`{container} ({sym.location})")
                total_shown += 1

        if len(all_symbols) > max_symbols:
            result_lines.append(
                f"\n*Showing {max_symbols} of {len(all_symbols)} symbols*"
            )

        return Message("system", "\n".join(result_lines))

    elif action == "status":
        status_lines = ["**LSP Status**\n"]

        # Check available language servers
        servers = [
            ("pyright", "pyright --version", "Python"),
            (
                "typescript-language-server",
                "typescript-language-server --version",
                "TypeScript/JavaScript",
            ),
            ("gopls", "gopls version", "Go"),
            ("rust-analyzer", "rust-analyzer --version", "Rust"),
        ]

        for name, check_cmd, lang in servers:
            try:
                check_result = subprocess.run(
                    check_cmd.split(),
                    capture_output=True,
                    timeout=5,
                )
                if check_result.returncode == 0:
                    status_lines.append(f"✅ {name} ({lang})")
                else:
                    status_lines.append(f"❌ {name} ({lang}) - not found")
            except Exception:
                status_lines.append(f"❌ {name} ({lang}) - not found")

        status_lines.append(
            "\n**Workspace:** " + (str(workspace) if workspace else "Unknown")
        )

        return Message("system", "\n".join(status_lines))

    elif action == "check":
        # Run diagnostics on all changed files (supports any language with LSP)
        if workspace is None:
            return Message("system", "Error: Could not determine workspace")

        try:
            # Filter to supported file types
            supported_extensions = {
                ".py",
                ".pyi",  # Python
                ".ts",
                ".tsx",
                ".js",
                ".jsx",  # TypeScript/JavaScript
                ".go",  # Go
                ".rs",  # Rust
            }
            listed, incomplete = changed_files(workspace)
            lsp_files = [
                f
                for f in listed
                if Path(f).suffix.lower() in supported_extensions
                and (workspace / f).exists()
            ]
            partial = (
                "\n\nListing the changed files failed or timed out, so some may be missing."
                if incomplete
                else ""
            )

            if not lsp_files:
                return Message(
                    "system", "No changed files with LSP support to check." + partial
                )

            all_results = []
            files_checked = 0
            unserved: set[str] = set()  # suffixes no language server answers for
            served: set[str] = set()  # suffixes a server has diagnosed
            unchecked = 0
            for lsp_file in lsp_files:
                suffix = Path(lsp_file).suffix.lower()
                if suffix in unserved:
                    continue
                if files_checked >= MAX_CHECK_FILES:
                    # Past the cap, only count files a server could have checked.
                    if suffix not in served and not _server_installed(suffix):
                        unserved.add(suffix)
                    else:
                        unchecked += 1
                    continue
                diag_result = _get_lsp_diagnostics(workspace / lsp_file, workspace)
                if diag_result is None:
                    # No LSP server available for this file type, skip
                    unserved.add(suffix)
                    continue
                served.add(suffix)
                files_checked += 1
                if (
                    "No errors" not in diag_result
                    and "No diagnostics" not in diag_result
                    and "✅" not in diag_result
                ):
                    all_results.append(f"**{lsp_file}**\n{diag_result}")

            if files_checked == 0:
                return Message(
                    "system",
                    f"No LSP servers available for the {len(lsp_files)} changed file(s).\n\n"
                    "Install appropriate LSP servers (pyright, typescript-language-server, gopls, rust-analyzer)."
                    + partial,
                )

            skipped = (
                f"\n\n{unchecked} more changed file(s) not checked."
                if unchecked
                else ""
            ) + partial

            if not all_results:
                return Message(
                    "system",
                    f"✅ All {files_checked} checked file(s) pass diagnostics.{skipped}",
                )

            return Message(
                "system",
                f"**Diagnostics for {files_checked} changed file(s):**\n\n"
                + "\n\n---\n\n".join(all_results)
                + skipped,
            )

        except Exception as e:
            return Message("system", f"Error checking files: {e}")

    elif action == "tokens":
        # Phase 6: Get semantic tokens for syntax highlighting
        if len(args) < 2:
            return Message("system", "Usage: lsp tokens <file> [start:end]")

        # Parse target: file or file:start:end
        tokens_target = args[1]
        parts = tokens_target.rsplit(":", 2)
        tokens_file = Path(parts[0])

        start_line = None
        end_line = None
        if len(parts) >= 3:
            try:
                start_line = int(parts[1])
                end_line = int(parts[2])
            except ValueError:
                return Message(
                    "system", "Invalid line range. Usage: lsp tokens <file> [start:end]"
                )

        if not tokens_file.is_absolute():
            if workspace:
                tokens_file = workspace / tokens_file
            else:
                tokens_file = Path.cwd() / tokens_file

        if not tokens_file.exists():
            return Message("system", f"File not found: {tokens_file}")

        manager = LSPManager(workspace or tokens_file.parent)
        tokens = manager.get_semantic_tokens(tokens_file, start_line, end_line)

        if not tokens:
            return Message("system", f"No semantic tokens found for {tokens_file.name}")

        # Group by line for readability
        lines_dict: dict[int, list[SemanticToken]] = {}
        for token in tokens:
            if token.line not in lines_dict:
                lines_dict[token.line] = []
            lines_dict[token.line].append(token)

        result_lines = [f"**Semantic tokens for {tokens_file.name}**\n"]

        # Limit output to avoid overwhelming response
        shown_lines = sorted(lines_dict.keys())[:30]
        for line_num in shown_lines:
            line_tokens = lines_dict[line_num]
            token_strs = [
                f"`{t.token_type}`"
                + (f"[{','.join(t.modifiers)}]" if t.modifiers else "")
                for t in line_tokens
            ]
            result_lines.append(f"L{line_num}: {', '.join(token_strs)}")

        if len(lines_dict) > 30:
            result_lines.append(f"\n... and {len(lines_dict) - 30} more lines")

        result_lines.append(f"\n**Total:** {len(tokens)} tokens")

        return Message("system", "\n".join(result_lines))

    elif action == "links":
        # Phase 6: Get document links (URLs, file paths, etc.)
        if len(args) < 2:
            return Message("system", "Usage: lsp links <file>")

        links_target = args[1]
        links_file = Path(links_target.split(":")[0])
        if not links_file.is_absolute():
            if workspace:
                links_file = workspace / links_file
            else:
                links_file = Path.cwd() / links_file

        if not links_file.exists():
            return Message("system", f"File not found: {links_file}")

        manager = LSPManager(workspace or links_file.parent)
        links = manager.get_document_links(links_file)

        if not links:
            return Message("system", f"No document links found in {links_file.name}")

        result_lines = [f"**Document links in {links_file.name}**\n"]

        for link in links[:50]:  # Limit output
            link_loc = f"L{link.start_line}:{link.start_column}"
            link_target = link.target or "(needs resolution)"
            tooltip = f" ({link.tooltip})" if link.tooltip else ""
            result_lines.append(f"- {link_loc}: {link_target}{tooltip}")

        if len(links) > 50:
            result_lines.append(f"\n... and {len(links) - 50} more links")

        return Message("system", "\n".join(result_lines))

    elif action == "lens":
        # Phase 6: Get code lenses (actionable annotations)
        if len(args) < 2:
            return Message("system", "Usage: lsp lens <file>")

        lens_target = args[1]
        lens_file = Path(lens_target.split(":")[0])
        if not lens_file.is_absolute():
            if workspace:
                lens_file = workspace / lens_file
            else:
                lens_file = Path.cwd() / lens_file

        if not lens_file.exists():
            return Message("system", f"File not found: {lens_file}")

        manager = LSPManager(workspace or lens_file.parent)
        lenses = manager.get_code_lenses(lens_file)

        if not lenses:
            return Message("system", f"No code lenses found in {lens_file.name}")

        result_lines = [f"**Code lenses in {lens_file.name}**\n"]

        for lens in lenses[:50]:  # Limit output
            title = lens.command_title or "(unresolved)"
            result_lines.append(f"- L{lens.line}: {title}")

        if len(lenses) > 50:
            result_lines.append(f"\n... and {len(lenses) - 50} more lenses")

        return Message("system", "\n".join(result_lines))

    else:
        return Message(
            "system",
            f"Unknown action: {action}\n\n"
            "Available actions: diagnostics, definition, references, hover, rename, "
            "format, signature, hints, callers, callees, tokens, links, lens, status, check",
        )


def _lsp_command(ctx: "CommandContext") -> Generator[Message, None, None]:
    """Handler for /lsp command.

    Usage:
        /lsp                      - Show status of available LSP servers
        /lsp diagnostics <file>   - Get errors/warnings for a file
        /lsp status               - Show available language servers
        /lsp check                - Run diagnostics on all changed files
    """
    # Parse arguments
    args = ctx.args if ctx.args else []

    # Default to status if no args
    if not args:
        args = ["status"]

    # Use the execute function with the parsed args
    # CommandContext has no confirm; execute() does not need one here.
    result = execute(code=None, args=args, kwargs=None)
    yield result


# Tool specification
tool = ToolSpec(
    name="lsp",
    desc="Language Server Protocol integration for code intelligence",
    instructions="""Use LSP to provide accurate, IDE-level code intelligence when assisting users with codebases.

**Key capabilities for assisting users:**
- **Catch errors early**: Run `lsp diagnostics <file>` before suggesting changes
- **Navigate confidently**: Use `lsp definition` and `lsp references` to understand code
- **Safe refactoring**: Use `lsp rename` for project-wide symbol renames
- **Understand types**: Use `lsp hover` for type information when explaining code
- **Function signatures**: Use `lsp signature` when helping users write function calls
- **Code analysis**: Use `lsp tokens` for semantic token info, `lsp lens` for annotations

**Quick reference:**
- `lsp diagnostics <file>` - Check for errors before/after changes
- `lsp check` - Validate all modified files (git-aware)
- `lsp definition|references|hover <file:line:col>` - Navigate and understand code
- `lsp rename <file:line:col> <new_name>` - Safe project-wide renames
- `lsp format <file>` - Preview formatting changes
- `lsp signature <file:line:col>` - Get parameter documentation
- `lsp hints <file> [start:end]` - Get inlay hints
- `lsp callers|callees <file:line:col>` - Call hierarchy analysis
- `lsp tokens <file> [start:end]` - Semantic tokens for syntax info
- `lsp links <file>` - Find document links (URLs, paths)
- `lsp lens <file>` - Get code lenses (annotations)
- `lsp status` - Verify language server availability

**Supported languages:** Python, TypeScript/JavaScript, Go, Rust
""",
    execute=execute,
    block_types=["lsp"],
    parameters=[
        Parameter(
            name="action",
            type="string",
            description="Action: diagnostics, definition, references, hover, rename, format, signature, hints, callers, callees, tokens, links, lens, status, check",
            required=True,
        ),
        Parameter(
            name="target",
            type="string",
            description="File path or position (file:line:col) depending on action",
            required=False,
        ),
    ],
    commands={"lsp": _lsp_command},
)


# Note: The tool is automatically discovered by gptme's plugin system
# when loading from the tools/ directory. No explicit registration needed.
