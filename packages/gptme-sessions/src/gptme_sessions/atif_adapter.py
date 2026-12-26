"""Registered ATIF v2.0 adapter for gptme transcripts.

Registered via the ``atif.adapters`` entry-point group in ``pyproject.toml``.
Reuses ``gptme_sessions.transcript.read_transcript(..., harness="gptme")``
(backed by ``_normalize_gptme``) so tool parsing and usage extraction have a
single source of truth.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, BinaryIO, Literal

from .atif import _import_atif_v2, session_transcript_to_atif_v2
from .transcript import read_transcript

_GPTME_ROLES = frozenset({"system", "user", "assistant"})
# Keys characteristic of other JSONL harnesses (Claude Code, Codex, Antigravity)
_OTHER_HARNESS_KEYS = frozenset(
    {"parentUuid", "sessionId", "response_item", "payload", "step_type", "invocation_num"}
)


class GptmeAdapter:
    """ATIF v2.0 importer for native gptme ``conversation.jsonl`` transcripts."""

    format: str = "gptme"
    emits_format: Literal["atif@2.0"] = "atif@2.0"

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        """Return ``True`` when ``sample`` looks like a gptme ``conversation.jsonl``."""
        if filename and Path(filename).name == "conversation.jsonl":
            # Still verify it's valid JSONL with gptme message shape.
            pass
        text = sample.decode("utf-8", errors="ignore")
        saw_gptme_record = False
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                return False
            if not isinstance(rec, dict):
                return False
            if _OTHER_HARNESS_KEYS.intersection(rec.keys()):
                return False
            if rec.get("role") in _GPTME_ROLES and "content" in rec:
                saw_gptme_record = True
                break
            return False
        return saw_gptme_record

    def import_path(
        self,
        source: Path,
        destination: Path,
        *,
        options: Any | None = None,
    ) -> Any:
        """Convert a gptme transcript file or log directory to ATIF v2.0 NDJSON."""
        atif, _ = _import_atif_v2()
        from atif.adapters import ConvertResult  # type: ignore[import-not-found]

        transcript = read_transcript(source, include_reasoning=True)
        doc = session_transcript_to_atif_v2(transcript)
        payload = atif.dumps(doc)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        records_written = sum(1 for line in payload.splitlines() if line.strip())
        return ConvertResult(
            records_written=records_written,
            findings=(),
            from_format=self.format,
            to_format=self.emits_format,
            adapter_ids=(self.format,),
        )

    def import_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        options: Any | None = None,
    ) -> Any:
        """Convert a gptme JSONL byte stream to ATIF v2.0 NDJSON."""
        atif, _ = _import_atif_v2()
        from atif.adapters import ConvertResult  # type: ignore[import-not-found]

        raw_bytes = source.read()
        with tempfile.TemporaryDirectory(prefix="gptme-atif-") as tmpdir:
            tmp_path = Path(tmpdir) / "conversation.jsonl"
            tmp_path.write_bytes(raw_bytes)
            transcript = read_transcript(tmp_path, include_reasoning=True)
            doc = session_transcript_to_atif_v2(transcript)
        payload = atif.dumps(doc)
        destination.write(payload)
        records_written = sum(1 for line in payload.splitlines() if line.strip())
        return ConvertResult(
            records_written=records_written,
            findings=(),
            from_format=self.format,
            to_format=self.emits_format,
            adapter_ids=(self.format,),
        )
