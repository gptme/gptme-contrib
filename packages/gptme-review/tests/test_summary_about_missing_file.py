"""A summary about code that handles missing input is not a failed review."""

import pytest
from gptme_review.core import ReviewError, finalize_review, summary_disclaims_coverage


@pytest.mark.parametrize(
    "summary",
    [
        "The diff makes load() return {} when the file is missing.",
        "Prints a warning when lines are omitted; load() returns {} if the file contents are not available.",
        "The diff adds a check so the cache is not included in backups.",
        "This diff changes what happens when the lockfile is not present.",
        "The hunks in core.py handle a header that is missing.",
        "The parser returns None when the diff is missing.",
        "Skips the upload if no diff is present.",
        "The diff covers the case where a token is not fully provided.",
        "The command exits 0 when the diff is empty.",
        "The script exits early when the git diff is empty.",
        "Posts nothing if the PR's diff is missing.",
        "Warns when the diff hunks are missing.",
        "Warns when the new diff hunks are missing.",
        "Logs a warning when the post-change file excerpts are missing.",
        "Collapses output when unchanged context lines are elided.",
        "The command exits when the diff preview is missing.",
        "The diff returns {} because the file is missing.",
        "The diff collapses the output when context lines are elided.",
        "The diff, when the file is missing, makes load() return {}.",
    ],
)
def test_summary_about_missing_input_in_the_code_is_accepted(summary):
    assert summary_disclaims_coverage(summary) == ""


@pytest.mark.parametrize(
    "summary",
    [
        "The diff is missing.",
        "Exits early when the diff is empty. The supplied diff is missing.",
        "When I opened the prompt, the diff was missing.",
        "All hunks and lines of the change are elided.",
        "No findings are reported because the diff is not available.",
        "The diff for this PR was not included in the prompt.",
        "The hunks in the diff are elided.",
        "The diff that was supplied is missing.",
        "The diff which was supplied is missing.",
        "The diff since the last review is missing.",
        "The hunks, which should hold the change, are omitted.",
        "The hunks that should hold the change are omitted.",
        "The diff I received for this change is elided, so nothing can be checked.",
        "The diff is empty.",
        "No diff was provided.",
        "The diff content is absent.",
        "The diff hunks are not shown.",
        "The excerpts of the changed files are omitted.",
        "The file contents were not provided.",
        "The post-change file excerpts are missing.",
        "The post-change contents of the module are not present.",
        "The diff was not fully provided in the prompt.",
        "The diff is partially shown.",
        "Once again the diff is missing.",
        "The tool exits early if the diff is empty, but the post-change file excerpts were not provided.",
        "The hunks where the change lives are elided.",
        "The diff so far is missing.",
        "The diff, because of a size limit, is missing.",
        "The diff once again is missing.",
        "Once again the supplied diff cannot be reviewed.",
        "While reviewing this the diff was missing.",
        "Unless I am mistaken the diff is missing.",
        "If I'm right no diff was provided.",
        "If the supplied diff cannot be reviewed, no score applies.",
        "The diff, although referenced, was not included in the prompt.",
        "The diff, though requested, was not provided.",
        "The diff, while mentioned, is missing.",
        "The diff hunks, if any, were not provided.",
        "The excerpts, whether complete or not, were not available.",
        "I could not verify this when the diff was not provided.",
        "I did not review the changes when the diff was not provided.",
        "When the diff was missing, I did not review the changes.",
        "We didn't check anything when the diff was missing.",
        "I read the prompt, in which the diff was not included.",
        "This is a PR where the file contents were not provided.",
        "The diff (although referenced) was not included.",
        "The diff - although referenced - was not included.",
        "The diff \u2013 although referenced \u2013 was not included.",
        "The diff\u2014although referenced\u2014was not included.",
        "If the diff is missing, as it is here, nothing can be said.",
        "If the diff is missing, as here, nothing can be said.",
    ],
)
def test_summary_that_could_not_read_its_input_is_still_caught(summary):
    assert summary_disclaims_coverage(summary)


@pytest.mark.parametrize(
    "summary",
    [
        "The PR touches core.py, for which the diff was not provided.",
        "Two files, where the excerpts were not provided, were skipped",
        "The attachment for which the post-change file contents were not provided is absent.",
        "The message where the diff is missing contains no code.",
        "No findings were produced when the diff was not provided in the prompt.",
        "No findings are reported when the diff is missing.",
        "When the diff was not provided in the prompt, I could not identify any issues.",
        "I couldn't reason about the changes when the diff was missing.",
        "Nothing could be verified when the diff was missing.",
        "No issues were found when the diff hunks were not shown.",
        "It is unclear whether the diff was not included.",
        "When the diff was missing, nothing could be verified.",
        "When the diff hunks were not shown, no issues were found.",
        "Whether the diff was not included is unclear.",
        "Zero defects were identified when the diff was missing.",
        "No problems were detected when the diff was missing.",
        "Verification was not possible when the diff was missing.",
        "The changes couldn't be assessed when the diff was missing.",
        "Coverage is uncertain when the diff was missing.",
        "When the diff was missing, review was impossible.",
        "Review was impossible when the diff was missing.",
        "When the diff was missing, verification was infeasible.",
    ],
)
@pytest.mark.parametrize("policy", ["suppress", "informational"])
def test_input_disclaimer_cannot_finalize_as_clean(summary, policy):
    with pytest.raises(ReviewError, match="could not read the input"):
        finalize_review(
            [],
            change_summary={"summary": summary},
            fully_preloaded_paths={"core.py"},
            file_contents={"core.py": "value = 1\n"},
            touched_files={"core.py"},
            out_of_scope_policy=policy,
        )


@pytest.mark.parametrize(
    "summary",
    [
        "Prints a marker so readers know which hunks were elided.",
        "The helper returns early, and I could not find a caller, when the git diff is empty.",
        "No warning is printed when the diff is missing.",
        "The command does not upload when the diff is missing.",
    ],
)
def test_ambiguous_code_description_is_conservatively_rejected(summary):
    # Relative words and first-person negation cannot reliably distinguish
    # code behavior from missing reviewer input. Prefer repeating the review.
    assert summary_disclaims_coverage(summary)


@pytest.mark.parametrize(
    "summary",
    [
        "Returns {} if the diff is missing, as it should.",
        "The diff (see the docs) makes load() return {} when the file is missing.",
        "The diff - a small one - makes load() return {} when the file is missing.",
    ],
)
def test_asides_and_relative_clauses_about_the_code_are_still_accepted(summary):
    assert summary_disclaims_coverage(summary) == ""


@pytest.mark.parametrize(
    "summary",
    [
        "The diff " + "(x)" * 25 + " changes behavior.",
        "The diff " + "(x) " * 25 + "changes behavior.",
        "The diff " + " - x " * 25 + "changes behavior.",
        "The diff " + "\u2014x" * 25 + " changes behavior.",
    ],
)
def test_chained_asides_do_not_stall_the_match(summary):
    assert summary_disclaims_coverage(summary) == ""
