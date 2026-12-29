"""Tell a summary about code that handles missing input from one about the review's own input.

``summary_disclaims_coverage`` (in ``core``) looks for a summary saying the
reviewer could not read its input. The same words also describe code ("the diff
makes load() return {} when the file is missing"); this module holds the clause
rules that separate the two. A guard that misses a real disclaimer scores a
false 5/5, one that wrongly rejects a summary costs a review, so every rule here
errs towards rejecting.
"""

import re

#: What may stand between the reviewer's input and the verb that says it is
#: missing: anything but a conjunction with its own subject ("the diff makes
#: load() return {} when the file is missing"). "Since" still matches: a missed
#: disclaimer scores 5/5. An aside that opens with a conjunction does not start
#: a new clause, so it is skipped as one unit and the verb after it still
#: belongs to the diff: between commas ("The diff, although referenced, was not
#: included"), in brackets, or between dashes.
_CONJ = r"(?:if|when|whenever|where|whereas|while|unless|so|although|though|whether|because)"
SAME_CLAUSE = (
    r"\b(?:\s+where\b)?(?:,\s*(?:even\s+)?" + _CONJ + r"\b[^.;,]{0,40},"
    r"|\([^()]{0,60}\)"
    r"|(?:[–—]\s*|(?<=\s)-{1,2}\s+)(?:even\s+)?"
    + _CONJ
    + r"\b[^.;–—]{0,40}?(?:\s*[–—]|\s+-{1,2}(?=\s))"
    r"|(?!\b(?:if|when|whenever|where|while|unless|so(?! far)"
    r"|although|though|whether|because(?! of))\b|\([^()]{0,60}\))[^.;]){0,48}\b(?<!\bthat )"
)

#: "when the git diff is empty" is about the code; "once again the diff is empty" is not.
_CONDITION_BEFORE_RE = re.compile(
    r"\b(?:if|when|whenever|where|unless|whether|which)"
    r"(?:\s+(?:the|a|an|any|no|its|this|that))?(?:\s+(?!(?:the|this|i|we)\b)[\w'’-]+){0,2}\s+$",
    re.I,
)

#: "I read the prompt, in which the diff was not included" and "a PR where the
#: file contents were not provided": the relative clause is about the review's
#: own input, not the code, so it is not a condition.
_OWN_INPUT_RELATIVE_RE = re.compile(
    r"(?:,\s*in|\b(?:prompt|input|PR|pull request|review|request|context|message|conversation|task)\b,?)\s+$",
    re.I,
)

#: The reviewer, in the first person, saying it could not check something. A
#: condition after it ("I could not verify this when the diff was not provided")
#: describes the reviewer's input, not the code, so it is never skipped. Said
#: after the phrase in the same sentence it counts the same.
_INABILITY_BEFORE_RE = re.compile(
    r"\b(?:(?:I|we)\s+(?:could\s*not|couldn['’]t|cannot|can\s*not|can['’]t"
    r"|(?:was|were|am)\s+(?:not\s+able|unable)\s+to"
    r"|(?:did|do|have)\s*not|(?:did|do|have)n['’]t)"
    r"|(?:unable|not\s+able)\s+to)\s+(?:\w+\s+){0,3}?"
    r"(?:verify|review|check|assess|confirm|evaluate|validate|judge|inspect)\b",
    re.I,
)

#: "If the diff is missing, as it is here, nothing can be said": the aside after
#: the phrase says the condition holds for this review.
_AS_HERE_AFTER_RE = re.compile(
    r"\s*,?\s*as\s+(?:it\s+(?:is|was)\s+|is\s+the\s+case\s+)?here\b", re.I
)


def describes_code_condition(prose: str, m: re.Match[str]) -> bool:
    """Whether ``m`` (a non-coverage phrase in ``prose``) is about the code's own condition."""
    before = prose[: m.start()]
    condition = _CONDITION_BEFORE_RE.search(before)
    if not condition or re.search(r"(?:be reviewed|to review)\b", m.group(0), re.I):
        return False
    if _AS_HERE_AFTER_RE.match(prose, m.end()):
        return False
    before_condition = before[: condition.start()]
    if condition.group(0).split()[0].lower() in (
        "where",
        "which",
    ) and _OWN_INPUT_RELATIVE_RE.search(before_condition):
        return False
    sentence = (
        re.split(r"[.;!?]", before_condition)[-1]
        + " "
        + re.split(r"[.;!?]", prose[m.end() :])[0]
    )
    return not _INABILITY_BEFORE_RE.search(sentence)
