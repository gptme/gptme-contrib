#!/usr/bin/env -S uv run --script
# /// script
# dependencies = [
#     "pyyaml",
# ]
# ///
"""
Validation script for lesson files.

Checks lesson quality and structure against requirements.
Supports two formats:
1. Original format: Full lesson with all sections (pre-Issue #45)
2. Two-file format: Concise primary + companion doc (Issue #45)

Combines functionality from:
- scripts/learn/validate.py (section validation, format detection)
- scripts/lesson-checker.py (length checks, companion doc validation)
"""

import re
import sys
from pathlib import Path
from typing import List, Tuple

import click
import yaml
from gptme_agent_utils.frontmatter import split_frontmatter

# Configuration
TARGET_LENGTH = 100  # lines (soft target for primary lessons)
COMPANION_DIR = Path("knowledge/lessons")
VALID_TARGET_GRADE_FIELDS = frozenset(
    {"trajectory_grade", "productivity", "alignment", "harm"}
)


def _lesson_category(filepath: Path) -> Path:
    """Return the lesson's category path relative to the lessons root.

    Handles single-level and deeper nesting without relying on a global
    LESSONS_DIR constant.

    Examples::

        /abs/path/lessons/monitoring/foo.md  → Path("monitoring")
        /abs/path/lessons/foo/bar/foo.md     → Path("foo/bar")
        lessons/monitoring/foo.md            → Path("monitoring")
    """
    parts = filepath.parts
    # Find the rightmost "lessons" component not immediately preceded by "knowledge".
    for i in range(len(parts) - 1, -1, -1):
        if parts[i] == "lessons" and (i == 0 or parts[i - 1] != "knowledge"):
            cat_parts = parts[i + 1 : -1]  # segments between "lessons" and the stem
            return Path(*cat_parts) if cat_parts else Path(".")
    # Fallback: immediate parent name (single-level category at minimum)
    return Path(filepath.parent.name)


class LessonValidator:
    """Validates lesson and skill structure and content.

    Supports two lesson formats and one skill format:
    1. Original format: Full lesson with all sections in one file
    2. Two-file format: Concise primary lesson + companion documentation
    3. Skill format: Anthropic SKILL.md standard (auto-detected by path/frontmatter)

    Attributes:
        ORIGINAL_REQUIRED_SECTIONS: List of required sections for original format
        TWO_FILE_REQUIRED_SECTIONS: List of required sections for two-file format
        SKILL_REQUIRED_FRONTMATTER_FIELDS: Required frontmatter fields for skills
        MIN_FAILURE_SIGNALS: Minimum number of failure signals required
        MIN_VERIFICATION_ITEMS: Minimum number of verification checklist items
        MIN_AUTOMATION_HOOKS: Minimum number of automation hooks
        filepath: Path to lesson/skill file being validated
        content: Content of lesson/skill file
        errors: List of validation errors
        warnings: List of validation warnings
        format_type: Detected format ('original', 'two-file', or 'skill')
        is_skill: Whether the file is a skill (SKILL.md)
    """

    # Original format (verbose, all-in-one)
    ORIGINAL_REQUIRED_SECTIONS = [
        "Rule",
        "Context",
        "Failure Signals",
        "Anti-pattern (concise)",
        "Recommended Pattern",
        "Fix Recipe",
        "Rationale",
        "Verification Checklist",
        "Exceptions",
        "Automation Hooks",
        "Origin",
        "Related",
    ]

    # Two-file format (concise primary lesson)
    TWO_FILE_REQUIRED_SECTIONS = [
        "Rule",
        "Context",
        "Detection",
        "Pattern",
        "Outcome",
        "Related",
    ]

    MIN_FAILURE_SIGNALS = 2
    MIN_VERIFICATION_ITEMS = 1
    MIN_AUTOMATION_HOOKS = 1

    SKILL_REQUIRED_FRONTMATTER_FIELDS = frozenset({"name", "description"})

    def __init__(self, filepath: Path):
        """Initialize validator for a lesson or skill file.

        Args:
            filepath: Path to lesson/skill file to validate
        """
        self.filepath = filepath
        self.content = filepath.read_text(encoding="utf-8")
        self.errors: List[str] = []
        self.warnings: List[str] = []
        self.format_type: str | None = None
        self.is_skill = self._detect_skill()
        self.status = self._parse_status()

    def _parse_status(self) -> str | None:
        """Parse the lifecycle ``status`` field from frontmatter.

        Returns the status string (e.g. ``active``, ``archived``) or ``None`` if
        the file has no parseable frontmatter or no ``status`` field. Used to
        skip soft (warning-level) checks on frozen lessons.
        """
        if not self.content.startswith("---"):
            return None
        try:
            frontmatter = yaml.safe_load(split_frontmatter(self.content)[0])
        except (ValueError, yaml.YAMLError):
            return None
        if not isinstance(frontmatter, dict):
            return None
        status = frontmatter.get("status")
        return status if isinstance(status, str) else None

    def _detect_skill(self) -> bool:
        """Detect whether this file is a skill (SKILL.md format).

        Detection is path-based only: files must be named ``SKILL.md``.
        Frontmatter-based heuristics were removed because they can silently
        reclassify a partially-authored lesson (with ``name`` + ``description``
        but no ``match.keywords``) as a skill, bypassing all lesson-section
        checks and reporting it as valid.
        """
        return self.filepath.name == "SKILL.md"

    def _detect_format(self) -> str:
        """Detect which format this lesson uses.

        Returns:
            'two-file' if lesson uses concise format with companion doc,
            'original' if using full all-in-one format
        """
        # Check for two-file format indicators
        has_detection = bool(
            re.search(
                r"^##\s+Detection\s*$", self.content, re.MULTILINE | re.IGNORECASE
            )
        )
        has_pattern = bool(
            re.search(r"^##\s+Pattern\s*$", self.content, re.MULTILINE | re.IGNORECASE)
        )
        has_outcome = bool(
            re.search(r"^##\s+Outcome\s*$", self.content, re.MULTILINE | re.IGNORECASE)
        )

        # Check for companion doc link in Related section
        has_companion_link = bool(
            re.search(r"knowledge/lessons/.*\.md", self.content, re.IGNORECASE)
        )

        # If has Detection, Pattern, and Outcome (or companion link), it's two-file format
        if (has_detection and has_pattern and has_outcome) or has_companion_link:
            return "two-file"

        # Otherwise assume original format
        return "original"

    def validate(self) -> bool:
        """Run all validation checks on the lesson/skill file.

        Returns:
            True if file passes all validation checks, False otherwise
        """
        self._check_frontmatter()

        # Skills skip lesson-format section checks
        if self.is_skill:
            self.format_type = "skill"
            self._validate_skill()
        else:
            self.format_type = self._detect_format()

            if self.format_type == "two-file":
                self._validate_two_file_format()
            else:
                self._validate_original_format()

        return len(self.errors) == 0

    def _validate_skill(self):
        """Validate a skill file (SKILL.md format).

        Checks frontmatter for required fields (name, description), ensures
        the body is non-empty, and warns if the file is unusually long.
        """
        # Check frontmatter has required fields
        if self.content.startswith("---"):
            try:
                frontmatter_text, body_text = split_frontmatter(self.content)
                frontmatter = yaml.safe_load(frontmatter_text)
                if not isinstance(frontmatter, dict):
                    self.errors.append("Frontmatter must be a mapping")
                    return

                for field in self.SKILL_REQUIRED_FRONTMATTER_FIELDS:
                    if field not in frontmatter:
                        self.errors.append(
                            f"Missing required SKILL.md frontmatter field: {field}"
                        )
                    elif (
                        not isinstance(frontmatter[field], str)
                        or not frontmatter[field].strip()
                    ):
                        self.errors.append(
                            f"SKILL.md frontmatter field '{field}' must be a non-empty string"
                        )

            except (ValueError, yaml.YAMLError) as e:
                self.errors.append(f"Invalid YAML frontmatter: {e}")
                return
        else:
            # _check_frontmatter() already appended "Missing YAML frontmatter"
            return

        # Check body is non-empty
        body = body_text.strip()
        if not body:
            self.errors.append("SKILL.md body is empty")

        # Warn on unusually long skills
        body_lines = len(body.split("\n"))
        if body_lines > 200:
            self.warnings.append(
                f"Skill body is {body_lines} lines. Consider if content can be condensed "
                "or split into a companion doc."
            )

    def _check_frontmatter(self):
        """Check for required YAML frontmatter and validate structure.

        Ensures frontmatter exists, is valid YAML, and contains only allowed fields.

        Frontmatter philosophy — only stable, write-once metadata belongs here:
        - ``match`` / ``status``: Core lesson routing and lifecycle fields.
        - ``target_grade``: Optional per-dim LOO target (single dim or list of dims).
        - ``version``: Optional integer or semver string tracking lesson revision history.
          Increment when making significant keyword or content changes so effectiveness
          data can be correlated to a specific lesson variant.
        - ``automated_by`` / ``automated_date``: Set once when a lesson is automated.
        - ``automation``: Structured automation metadata (alternative to the flat
          ``automated_by``/``automated_date`` fields). Nested mapping that may carry
          ``status`` (``automated``), ``validator`` (relative path to enforcer),
          ``enforcement`` (``warning`` | ``error``), ``automated_date``, and
          ``notes`` (free-form description of partial automation or caveats).
        - ``deprecated_by`` / ``deprecated_date``: Set once on deprecation.
        - ``archived_reason`` / ``archived_date``: Set once on archival.
        - ``confound_note``: Optional string documenting a known confound that causes
          LOO analysis to misattribute harm (e.g. corrective lessons that fire in
          inherently higher-risk contexts).  Consumed by agent-workspace tooling
          (e.g. ``lesson_confidence.py``) to skip automated archival.  Set once
          and left stable; not recalculated.

        Do NOT add auto-computed or frequently-updated scores here (e.g. ``confidence``,
        ``effectiveness``, ``score``).  Such values are recalculated on every analysis
        run, which would produce a noisy stream of lesson-file diffs and make git history
        hard to read.  Store them in dedicated state files instead
        (e.g. ``state/lesson-confidence/``).
        """
        if not self.content.startswith("---"):
            self.errors.append("Missing YAML frontmatter")
            return

        try:
            # Extract frontmatter
            frontmatter_text, _ = split_frontmatter(self.content)
            frontmatter = yaml.safe_load(frontmatter_text)

            if frontmatter is None:
                self.errors.append("Empty frontmatter")
                return
            # LX3: a list or scalar is not frontmatter; report instead of crashing
            if not isinstance(frontmatter, dict):
                self.errors.append("Frontmatter must be a mapping")
                return

            # Only stable, write-once fields are allowed — see docstring above.
            allowed_fields = {
                "match",
                "status",
                "target_grade",
                "version",
                "automated_by",
                "automated_date",
                "automation",
                "deprecated_by",
                "deprecated_date",
                "archived_reason",
                "archived_date",
                "confound_note",
                # Used by hybrid semantic matcher (gptme#2469) for description-
                # based lesson retrieval — removing it silently degrades matching.
                "description",
                # Structural categorisation (e.g. metadata.tags) — not a score,
                # not operational state; safe to keep in frontmatter.
                "metadata",
                # Admission evidence — write-once provenance for *why* the lesson
                # exists, not a score or operational state. Bob's
                # scripts/lesson-admission-evidence-audit.py and
                # validate_lesson_admission_evidence.py require one of these, so
                # warning them away makes two validators give opposite advice.
                "verified_by",
                "human_reviewed",
                "provenance",
                "admission",
            }
            # Skill files use different frontmatter fields (name, description, license, etc.)
            extra_fields = set(frontmatter.keys()) - allowed_fields
            if self.is_skill:
                skill_allowed = {
                    "name",
                    "license",
                    "keywords",
                    "compatibility",
                    "tags",
                }
                extra_fields = extra_fields - skill_allowed
            if extra_fields:
                self.warnings.append(
                    f"Frontmatter should be minimal. Consider removing: {', '.join(extra_fields)}"
                )

            # Validate version field if present
            if "version" in frontmatter:
                self._check_version_field(frontmatter["version"])
            if "target_grade" in frontmatter:
                self._check_target_grade_field(frontmatter["target_grade"])
            if "automation" in frontmatter:
                self._check_automation_field(frontmatter["automation"])
                flat_automation_fields = {"automated_by", "automated_date"} & set(
                    frontmatter.keys()
                )
                if flat_automation_fields:
                    self.warnings.append(
                        f"Both 'automation' block and flat field(s) "
                        f"{', '.join(sorted(flat_automation_fields))} are present; "
                        "remove the flat fields in favour of the 'automation' block"
                    )
            if "confound_note" in frontmatter:
                self._check_confound_note_field(frontmatter["confound_note"])

        except (ValueError, yaml.YAMLError) as e:
            self.errors.append(f"Invalid YAML frontmatter: {e}")

    def _check_version_field(self, value: object) -> None:
        """Validate the optional ``version`` frontmatter field.

        Accepted forms:
        - Positive integer  (``1``, ``2``, ``3``, …)
        - Semver string     (``"1.0"``, ``"2.1.3"``)
        - Descriptive tag   (``"v2-compact-primary"``) — any non-empty string

        Args:
            value: The raw value parsed from YAML for the ``version`` key.
        """
        if isinstance(value, bool):
            self.errors.append(
                f"version must be an integer or a string, got {type(value).__name__}"
            )
        elif isinstance(value, int):
            if value < 1:
                self.errors.append(
                    "version must be a positive integer when given as an int"
                )
        elif isinstance(value, str):
            if not value.strip():
                self.errors.append("version string must not be empty")
        else:
            self.errors.append(
                f"version must be an integer or a string, got {type(value).__name__}"
            )

    def _check_target_grade_field(self, value: object) -> None:
        """Validate the optional ``target_grade`` frontmatter field."""
        targets: list[str] = []
        if isinstance(value, str):
            normalized = value.strip()
            if not normalized:
                self.errors.append("target_grade string must not be empty")
                return
            targets = [normalized]
        elif isinstance(value, list):
            if not value:
                self.errors.append("target_grade list must not be empty")
                return
            for item in value:
                if not isinstance(item, str):
                    self.errors.append(
                        "target_grade list items must all be non-empty strings"
                    )
                    return
                normalized = item.strip()
                if not normalized:
                    self.errors.append(
                        "target_grade list items must all be non-empty strings"
                    )
                    return
                targets.append(normalized)
        else:
            self.errors.append(
                "target_grade must be a string or a list of non-empty strings"
            )
            return

        unknown = sorted(set(targets) - VALID_TARGET_GRADE_FIELDS)
        if unknown:
            allowed = ", ".join(sorted(VALID_TARGET_GRADE_FIELDS))
            unknown_list = ", ".join(unknown)
            self.errors.append(
                f"target_grade contains unknown dimensions: {unknown_list} "
                f"(allowed: {allowed})"
            )

    def _check_automation_field(self, value: object) -> None:
        """Validate the optional ``automation`` frontmatter field.

        Allowed sub-fields:
        - ``status``: Lifecycle marker (typically ``automated``).
        - ``validator``: Relative path to the enforcing script.
        - ``enforcement``: ``warning`` or ``error``.
        - ``automated_date``: ISO date the lesson was automated.
        - ``notes``: Free-form description of partial automation or caveats.
        """
        if not isinstance(value, dict):
            self.errors.append(
                f"automation must be a mapping, got {type(value).__name__}"
            )
            return
        allowed_sub = {"status", "validator", "enforcement", "automated_date", "notes"}
        unknown = sorted(set(value.keys()) - allowed_sub)
        if unknown:
            self.warnings.append(
                f"automation contains unknown sub-fields: {', '.join(unknown)} "
                f"(allowed: {', '.join(sorted(allowed_sub))})"
            )
        enforcement = value.get("enforcement")
        if enforcement is not None and enforcement not in ("warning", "error"):
            self.errors.append(
                f"automation.enforcement must be 'warning' or 'error', got {enforcement!r}"
            )

    def _check_confound_note_field(self, value: object) -> None:
        """Validate the optional ``confound_note`` frontmatter field.

        Must be a non-empty string describing the confound.  Boolean values are
        rejected (YAML ``true``/``false`` are a common accidental substitution).
        """
        if isinstance(value, bool):
            self.errors.append(
                "confound_note must be a non-empty string, not a boolean"
            )
        elif not isinstance(value, str):
            self.errors.append(
                f"confound_note must be a non-empty string, got {type(value).__name__}"
            )
        elif not value.strip():
            self.errors.append("confound_note must not be an empty string")

    def _validate_two_file_format(self):
        """Validate two-file format (concise primary + companion)."""
        # Check required sections
        self._check_required_sections(self.TWO_FILE_REQUIRED_SECTIONS)

        # Check Detection section has meaningful content
        self._check_detection_content()

        # Check for companion doc
        self._check_companion_doc()

        # Check length (soft warning)
        self._check_length()

        # Check for verbose sections that belong in companion
        self._check_verbose_sections()

    def _validate_original_format(self):
        """Validate original format (complete lesson in one file)."""
        # Check required sections
        self._check_required_sections(self.ORIGINAL_REQUIRED_SECTIONS)

        # Additional quality checks for original format
        self._check_failure_signals()
        self._check_verification_checklist()
        self._check_automation_hooks()

    def _check_required_sections(self, required_sections: List[str]):
        """Check for presence of required sections."""
        for section in required_sections:
            # Escape special regex characters in section name
            section_pattern = re.escape(section)
            pattern = rf"^##\s+{section_pattern}\s*$"

            if not re.search(pattern, self.content, re.MULTILINE | re.IGNORECASE):
                self.errors.append(f"Missing required section: {section}")

    def _check_detection_content(self):
        """Check Detection section has meaningful content."""
        detection_match = re.search(
            r"^##\s+Detection\s*$(.+?)(?=^##(?!#)|\Z)",
            self.content,
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )

        if detection_match:
            detection_content = detection_match.group(1).strip()
            # Should have multiple detection signals (list items or paragraphs)
            if len(detection_content) < 50:  # Minimum meaningful content
                self.warnings.append(
                    "Detection section seems too brief. Should describe observable signals."
                )

    def _check_companion_doc(self):
        """Check for companion doc existence and linking."""
        # Archived lessons are frozen historical guidance — don't nag about
        # companion linking or length on superseded files.
        if self.status == "archived":
            return
        # Check if companion doc exists (search subdirectories too).
        # Only count a match as *this* lesson's companion when it lives in the
        # same category subdir — a match in a different category shares only the
        # stem name, not the intent.  Falling back to an arbitrary cross-category
        # match would send the author to the wrong document.
        companion_matches = list(COMPANION_DIR.rglob(f"{self.filepath.stem}.md"))
        lesson_cat = _lesson_category(self.filepath)
        own_companion = next(
            (
                m
                for m in companion_matches
                # Use the full category-relative path, not just the leaf name, so
                # nested categories (e.g. lessons/foo/bar/) and different categories
                # that share a leaf name don't produce false matches.
                if m.relative_to(COMPANION_DIR).parent == lesson_cat
            ),
            None,
        )

        # Check if linked in Related section (allow zero or more subdirectory components).
        # Use finditer rather than search so ALL occurrences are captured — a prose
        # mention of an existing cross-category companion earlier in the document must
        # not suppress the dead-link error on a later Related-section link that points
        # at a non-existent own-category path.
        # Use [^\]/]+ (exclude "]" and "/") for path components so any valid filesystem
        # name is matched, including those with spaces or non-ASCII characters.
        # Excluding "]" is critical: without it, the regex greedily matches across the
        # markdown link text/URL boundary — e.g. in "[knowledge/lessons/foo/bar.md](url)"
        # the intermediate pattern [^/]+/ would match "bar.md](../../knowledge/" as a
        # single component, producing a spurious path that does not exist on disk.
        # Also exclude \n so the pattern does not greedily match across lines — without
        # this, a lesson whose Related section has both "[knowledge/lessons/X/file.md](url)"
        # and a nearby "gptme-contrib/lessons/X/file.md" reference can produce a
        # spurious multi-line match that spans from the URL to the gptme-contrib line,
        # resulting in a path like "knowledge/lessons/X/file.md)\n- ...gptme-contrib/X/file.md"
        # which of course does not exist on disk.
        _companion_link_matches = list(
            re.finditer(
                rf"(knowledge/lessons/(?:[^\]/\n]+/)*{re.escape(self.filepath.stem)}\.md)",
                self.content,
                re.IGNORECASE,
            )
        )
        has_companion_link = bool(_companion_link_matches)
        # A link is "live" only when ALL companion path mentions exist on disk.
        # If any mention names a non-existent path it is a dead reference — even when
        # earlier mentions happen to be valid (e.g. cross-category prose references).
        linked_companion_exists = has_companion_link and all(
            Path(m.group(1)).exists() for m in _companion_link_matches
        )
        # Is the own-category companion's exact path specifically mentioned?
        # has_companion_link is True for ANY companion mention (cross-category too);
        # this narrower flag checks only for the lesson's own companion path so the
        # "exists but not linked" warning is not silenced by an unrelated mention.
        own_companion_linked = own_companion is not None and bool(
            re.search(
                re.escape(own_companion.as_posix()),
                self.content,
                re.IGNORECASE,
            )
        )

        # Get line count
        lines = self.content.split("\n")
        frontmatter_end = self.content.index("---", 3) if "---" in self.content else 0
        body_start = len(self.content[:frontmatter_end].split("\n"))
        body_lines = len(lines) - body_start

        # Suggested companion path. When the companion already exists in the
        # lesson's own category subdir, name its actual location so that any
        # Related link written from this suggestion passes markdown-link checks.
        # Otherwise mirror the full category path so the author creates the file
        # in the right place from the start (including nested categories).
        if own_companion is not None:
            suggested_companion = own_companion.as_posix()
        else:
            target_dir = (
                COMPANION_DIR if lesson_cat == Path(".") else COMPANION_DIR / lesson_cat
            )
            suggested_companion = (target_dir / f"{self.filepath.stem}.md").as_posix()

        # If lesson is long but no own-category companion, suggest creating one.
        if body_lines > TARGET_LENGTH and own_companion is None:
            self.warnings.append(
                f"Primary lesson is {body_lines} lines (target: {TARGET_LENGTH}). "
                f"Consider creating companion: {suggested_companion}"
            )

        # If lesson links a companion that does not exist, that is a dead reference.
        # Verified against ALL matched paths — a companion in a different category
        # does not make a stale or flat link live.
        # Note: the dead link may use a flat path while the canonical location is
        # category-prefixed — remind the author to update the link too.
        if has_companion_link and not linked_companion_exists:
            dead_paths = [
                m.group(1)
                for m in _companion_link_matches
                if not Path(m.group(1)).exists()
            ]
            if own_companion is not None and own_companion_linked:
                # Own companion IS correctly linked — the dead reference is a different
                # mention (e.g. a prose cross-category reference). Report only the dead
                # path(s) so the author knows what to remove or fix.
                dead_list = ", ".join(dead_paths)
                self.errors.append(
                    f"Links a non-existent companion path. Remove or fix the dead "
                    f"reference: {dead_list}"
                )
            elif own_companion is not None:
                # Companion exists but the Related link doesn't point to it — guide
                # the author to fix the link rather than create a duplicate file.
                self.errors.append(
                    f"Links a companion doc that does not exist. Update the Related "
                    f"link to point to the correct path: {suggested_companion}, "
                    f"or remove the link."
                )
            else:
                self.errors.append(
                    f"Links a companion doc that does not exist. Either create it at "
                    f"{suggested_companion} (and update the Related link to match), "
                    f"or remove the link."
                )

        # If own-category companion exists but is not specifically linked, warn.
        # Checked against own_companion_linked (not has_companion_link) so that
        # a cross-category mention elsewhere in the document doesn't silence the
        # warning — cross-category companions belong to other lessons.
        if own_companion is not None and not own_companion_linked:
            self.warnings.append(
                f"Companion doc exists but not linked. Add to Related section: "
                f"{suggested_companion}"
            )

    def _check_length(self):
        """Check primary lesson length."""
        # Archived lessons are frozen — skip the soft length target.
        if self.status == "archived":
            return
        lines = self.content.split("\n")

        # Calculate body lines (exclude frontmatter)
        if self.content.startswith("---"):
            try:
                end_idx = self.content.index("---", 3)
                body_start = len(self.content[:end_idx].split("\n"))
                body_lines = len(lines) - body_start
            except ValueError:
                body_lines = len(lines)
        else:
            body_lines = len(lines)

        # Soft target warning
        if body_lines > TARGET_LENGTH:
            self.warnings.append(
                f"Primary lesson is {body_lines} lines (target: {TARGET_LENGTH}). "
                "Consider if more content could move to companion."
            )

    def _check_verbose_sections(self):
        """Check for sections that belong in companion doc."""
        verbose_sections = [
            "Verification Checklist",
            "Automation Hooks",
            "Origin",
            "Exceptions",
            "Common Pitfalls",
            "Implementation",
            "Rationale",
        ]

        found_verbose = []
        for section in verbose_sections:
            pattern = rf"^##\s+{re.escape(section)}\s*$"
            if re.search(pattern, self.content, re.MULTILINE | re.IGNORECASE):
                found_verbose.append(section)

        if found_verbose:
            companion_matches = list(COMPANION_DIR.rglob(f"{self.filepath.stem}.md"))
            if not companion_matches:
                self.warnings.append(
                    f"Contains sections better suited for companion doc: {', '.join(found_verbose)}. "
                    f"Consider creating: knowledge/lessons/<subdir>/{self.filepath.stem}.md"
                )

    def _check_failure_signals(self):
        """Check for minimum number of failure signals (original format)."""
        # Find Failure Signals section
        signals_match = re.search(
            r"^##\s+Failure Signals\s*$(.+?)(?=^##(?!#)|\Z)",
            self.content,
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )

        if not signals_match:
            return  # Already reported as missing section

        signals_content = signals_match.group(1)

        # Count list items (lines starting with -, *, or numbers with .)
        # Matches: "- item", "* item", or "1. item", "1) item"
        signals = re.findall(
            r"^\s*(?:[-*]|\d+[.)])\s+.+$", signals_content, re.MULTILINE
        )

        if len(signals) < self.MIN_FAILURE_SIGNALS:
            self.errors.append(
                f"Insufficient failure signals: found {len(signals)}, "
                f"need at least {self.MIN_FAILURE_SIGNALS}"
            )

    def _check_verification_checklist(self):
        """Check for minimum number of verification items (original format)."""
        # Find Verification Checklist section
        checklist_match = re.search(
            r"^##\s+Verification Checklist\s*$(.+?)(?=^##(?!#)|\Z)",
            self.content,
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )

        if not checklist_match:
            return  # Already reported as missing section

        checklist_content = checklist_match.group(1)

        # Count checkbox items (lines with - [ ])
        checklist_items = re.findall(
            r"^\s*[-*]\s+\[[ xX]\]\s+.+$", checklist_content, re.MULTILINE
        )

        if len(checklist_items) < self.MIN_VERIFICATION_ITEMS:
            self.errors.append(
                f"Insufficient verification items: found {len(checklist_items)}, "
                f"need at least {self.MIN_VERIFICATION_ITEMS}"
            )

    def _check_automation_hooks(self):
        """Check for minimum number of automation hooks (original format)."""
        # Find Automation Hooks section
        hooks_match = re.search(
            r"^##\s+Automation Hooks\s*$(.+?)(?=^##(?!#)|\Z)",
            self.content,
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )

        if not hooks_match:
            return  # Already reported as missing section

        hooks_content = hooks_match.group(1)

        # Count list items or mentions of automation tools
        automation_patterns = [
            r"pre-commit",
            r"CI",
            r"lint",
            r"grep",
            r"pattern",
            r"script",
            r"check",
        ]

        found_hooks = False
        for pattern in automation_patterns:
            if re.search(pattern, hooks_content, re.IGNORECASE):
                found_hooks = True
                break

        if not found_hooks:
            self.errors.append(
                f"No automation hooks found. Include at least {self.MIN_AUTOMATION_HOOKS} "
                "automation mechanism (pre-commit, CI, lint, grep pattern, etc.)"
            )

    def print_results(self, verbose: bool = False):
        """Print validation results."""
        format_label = (
            self.format_type
            if self.format_type in ("two-file", "skill")
            else "original"
        )

        if self.errors:
            print(
                f"❌ Validation failed for {self.filepath.name} ({format_label} format)\n"
            )
            print("Errors:")
            for error in self.errors:
                print(f"  - {error}")

        if self.warnings and (verbose or not self.errors):
            if not self.errors:
                print(f"⚠️  Warnings for {self.filepath.name} ({format_label} format)")
            else:
                print("\nWarnings:")
            for warning in self.warnings:
                print(f"  - {warning}")

        if not self.errors:
            print(f"✅ {self.filepath.name} is valid ({format_label} format)")


def validate_lesson_file(filepath: Path, verbose: bool = False) -> bool:
    """Validate a single lesson file. Returns True if valid."""
    validator = LessonValidator(filepath)
    valid = validator.validate()
    validator.print_results(verbose=verbose)
    return valid


# Directories the README find command explicitly skips.  Files under these are
# drafts, templates, or history — not live validated lessons.
EXCLUDED_DIRS: frozenset[str] = frozenset(
    {"proposed", ".candidate", "archived", "templates"}
)


def validate_directory(
    directory: Path,
    recursive: bool = True,
    verbose: bool = False,
    *,
    include_all: bool = False,
) -> Tuple[int, int]:
    """
    Validate all lesson files in a directory.
    Returns (valid_count, total_count).

    By default, skips the directories listed in ``EXCLUDED_DIRS`` (proposed,
    .candidate, archived, templates) to match the README's ``find`` recipe.
    Pass ``include_all=True`` to validate every file.
    """
    pattern = "**/*.md" if recursive else "*.md"
    lesson_files = [
        f
        for f in directory.glob(pattern)
        if f.is_file()
        and not f.name.startswith("README")
        # Skip symlinks pointing to gptme-contrib (validated separately)
        and not (f.is_symlink() and "gptme-contrib" in str(f.resolve()))
        # Skip draft/history/template directories unless the caller opts in
        and (
            include_all
            or not EXCLUDED_DIRS.intersection(f.relative_to(directory).parts)
        )
    ]

    if not lesson_files:
        print(f"No lesson files found in {directory}")
        return 0, 0

    valid_count = 0
    total_count = len(lesson_files)

    print(f"Validating {total_count} lesson files in {directory}...\n")

    for filepath in lesson_files:
        if validate_lesson_file(filepath, verbose=verbose):
            valid_count += 1
        print()  # Blank line between files

    # Summary
    print("=" * 50)
    print(f"Summary: {valid_count}/{total_count} lessons valid")
    print("=" * 50)

    return valid_count, total_count


@click.command()
@click.argument("paths", nargs=-1, required=True, type=click.Path(path_type=Path))
@click.option(
    "--recursive/--no-recursive",
    "-r",
    default=True,
    help="Recursively validate directories (default: True)",
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Show warnings and additional details",
)
@click.option(
    "--include-all",
    is_flag=True,
    default=False,
    help="Validate all files including proposed/, archived/, .candidate/, templates/",
)
def main(paths: tuple[Path, ...], recursive: bool, verbose: bool, include_all: bool):
    """Validate lesson files."""
    # Track overall success across all paths
    all_valid = True

    for path in paths:
        if not path.exists():
            print(f"Error: Path not found: {path}")
            all_valid = False
            continue

        if path.is_file():
            # Validate single file
            valid = validate_lesson_file(path, verbose=verbose)
            if not valid:
                all_valid = False
        else:
            # Validate directory
            valid_count, total_count = validate_directory(
                path, recursive=recursive, verbose=verbose, include_all=include_all
            )
            if valid_count != total_count:
                all_valid = False

    sys.exit(0 if all_valid else 1)


if __name__ == "__main__":
    main()
