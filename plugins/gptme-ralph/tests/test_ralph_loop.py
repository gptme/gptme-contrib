"""Tests for the Ralph Loop plugin."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from gptme_ralph.tools.ralph_loop import (
    Plan,
    PlanStep,
    _build_prompt,
    create_plan,
    create_project,
    run_loop,
)


class TestPlan:
    """Tests for the Plan class."""

    def test_from_markdown_basic(self):
        """Test parsing a basic markdown plan."""
        content = """# My Plan

- [ ] Step 1: Do the first thing
- [ ] Step 2: Do the second thing
- [x] Step 3: Already done
- [ ] Step 4: Final step
"""
        plan = Plan.from_markdown(content)

        assert plan.title == "My Plan"
        assert len(plan.steps) == 4
        assert plan.steps[0].description == "Step 1: Do the first thing"
        assert plan.steps[0].status == "pending"
        assert plan.steps[2].status == "completed"
        assert plan.current_step == 1

    def test_from_markdown_numbered_list(self):
        """Test parsing a numbered list plan."""
        content = """# Implementation Plan

1. First task
2. Second task
3. Third task
"""
        plan = Plan.from_markdown(content)

        assert len(plan.steps) == 3
        assert plan.steps[0].description == "First task"
        assert plan.steps[1].description == "Second task"

    def test_from_markdown_partial_completion(self):
        """Test parsing a partially completed plan."""
        content = """# Test Plan

- [x] Done step 1
- [x] Done step 2
- [ ] Pending step 3
- [ ] Pending step 4
"""
        plan = Plan.from_markdown(content)

        assert plan.current_step == 3
        assert plan.steps[0].status == "completed"
        assert plan.steps[1].status == "completed"
        assert plan.steps[2].status == "pending"

    def test_from_markdown_all_completed(self):
        """Test parsing a fully completed plan."""
        content = """# Complete Plan

- [x] Step 1
- [x] Step 2
"""
        plan = Plan.from_markdown(content)

        assert plan.current_step == 3  # Beyond the last step
        assert plan.get_current_step() is None

    @pytest.mark.parametrize("indent", [" ", "   ", "    ", "\t"])
    @pytest.mark.parametrize("marker", ["-", "*", "1."])
    @pytest.mark.parametrize("checked", [" ", "x"])
    def test_nested_checkboxes_are_details_not_steps(self, indent, marker, checked):
        nested = f"{indent}{marker} [{checked}] write handler\n"
        assert Plan.from_markdown(nested).steps == []
        for parent, expected in (
            ("1. Build API", ["Add tests"]),
            ("1. [ ] Build API", ["Build API", "Add tests"]),
        ):
            # Explicit top-level checkboxes retain precedence over plain lists.
            plan = Plan.from_markdown(f"{parent}\n{nested}2. [ ] Add tests\n")
            assert [step.description for step in plan.steps] == expected

    @pytest.mark.parametrize("fence", ["```", "~~~"])
    @pytest.mark.parametrize("indent", ["", " ", "  ", "   "])
    def test_fence_indentation_limits(self, fence, indent):
        content = (
            f"# Plan\n{indent}{fence}\n- [ ] Example\n"
            f"    {fence}\n- [ ] Still an example\n"
            f"{indent}{fence}\n- [ ] Build\n"
        )
        plan = Plan.from_markdown(content)
        assert [step.description for step in plan.steps] == ["Build"]

    def test_to_markdown_roundtrip(self):
        """Test that to_markdown produces valid markdown."""
        original = """# Test Plan

- [ ] Step 1: First
- [x] Step 2: Second
- [ ] Step 3: Third
"""
        plan = Plan.from_markdown(original)
        output = plan.to_markdown()

        assert "# Test Plan" in output
        assert "- [ ] Step 1: First" in output
        assert "- [x] Step 2: Second" in output

    def test_get_current_step(self):
        """Test getting the current step to work on."""
        content = """# Plan

- [x] Done
- [ ] Current
- [ ] Future
"""
        plan = Plan.from_markdown(content)
        step = plan.get_current_step()

        assert step is not None
        assert step.number == 2
        assert step.description == "Current"

    def test_mark_step_completed(self):
        """Test marking a step as completed."""
        content = """# Plan

- [ ] Step 1
- [ ] Step 2
"""
        plan = Plan.from_markdown(content)

        plan.mark_step_completed(1, notes="Done!")
        assert plan.steps[0].status == "completed"
        assert plan.steps[0].notes == "Done!"
        assert plan.current_step == 2

    def test_fenced_checkboxes_do_not_override_numbered_steps(self):
        plan = Plan.from_markdown(
            "# Plan\n\n```markdown\n- [ ] Example\n```\n\n1. Build\n2. Test\n"
        )
        assert [step.description for step in plan.steps] == ["Build", "Test"]


class TestPlanStep:
    """Tests for the PlanStep class."""

    def test_default_status(self):
        """Test that default status is pending."""
        step = PlanStep(number=1, description="Test step")
        assert step.status == "pending"
        assert step.notes == ""


class TestBuildPrompt:
    """Tests for prompt building."""

    def test_build_prompt_includes_spec(self):
        """Test that the prompt includes the spec."""
        spec = "This is the specification."
        plan = Plan(title="Test", steps=[PlanStep(1, "Step 1")])
        step = plan.steps[0]

        prompt = _build_prompt(spec, plan, step, plan_file_path="test_plan.md")

        assert "This is the specification." in prompt
        assert "Step 1" in prompt
        assert "step 1" in prompt.lower()

    def test_build_prompt_includes_plan(self):
        """Test that the prompt includes the plan."""
        spec = "Spec"
        plan = Plan(
            title="My Plan",
            steps=[
                PlanStep(1, "First step", status="completed"),
                PlanStep(2, "Second step"),
            ],
        )
        step = plan.steps[1]

        prompt = _build_prompt(spec, plan, step, plan_file_path="plan.md")

        assert "My Plan" in prompt
        assert "First step" in prompt
        assert "Second step" in prompt

    def test_build_prompt_includes_plan_file_path(self):
        """Test that the prompt includes the plan file path for checkbox updates."""
        spec = "Test spec"
        plan = Plan(title="Test Plan", steps=[PlanStep(1, "Step 1")])
        step = plan.steps[0]

        prompt = _build_prompt(spec, plan, step, plan_file_path="/workspace/plan.md")

        # Verify the plan file path is explicitly mentioned
        assert "/workspace/plan.md" in prompt
        # Verify checkbox update pattern is explained
        assert "- [ ]" in prompt or "[ ]" in prompt
        assert "- [x]" in prompt or "[x]" in prompt


class TestCreatePlan:
    """Tests for plan creation."""

    def test_create_plan_creates_file(self, tmp_path):
        """Test that create_plan creates a file."""
        result = create_plan(
            "Build a test feature",
            output_file="test_plan.md",
            workspace=str(tmp_path),
        )

        plan_path = tmp_path / "test_plan.md"
        assert plan_path.exists()
        assert "Build a test feature" in plan_path.read_text()
        assert "test_plan.md" in result

    def test_create_plan_includes_checkboxes(self, tmp_path):
        """Test that created plan has checkbox format."""
        create_plan(
            "Test task",
            output_file="plan.md",
            workspace=str(tmp_path),
        )

        content = (tmp_path / "plan.md").read_text()
        assert "- [ ]" in content
        assert "Step" in content


# Asked for a plan, prints one. Asked to do a step, ticks the first open checkbox.
FAKE_CLAUDE = """
import pathlib, re, sys
prompt = sys.stdin.read()
if "--model" not in sys.argv and "-m" in sys.argv:
    sys.exit("error: unknown option '-m'")
if "Generate an implementation plan" in prompt:
    print("# Implementation Plan: Demo\\n\\n- [ ] First\\n- [ ] Second")
else:
    plan = next(pathlib.Path().glob("*plan.md"))
    text = plan.read_text().replace("[ ]", "[x]", 1)
    if "ADD A STEP" in prompt and "Extra" not in text:
        text += "- [ ] Extra\\n"
    plan.write_text(text)
    print("did a step")
"""


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """Put a stand-in for a command on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def add(name: str, python_code: str) -> None:
        (bin_dir / name).write_text(f"#!{sys.executable}\n{python_code}")
        (bin_dir / name).chmod(0o755)

    return add


@pytest.fixture
def workspace(tmp_path, fake_cli):
    fake_cli("claude", FAKE_CLAUDE)
    path = tmp_path / "work space"
    path.mkdir()
    (path / "spec.md").write_text("Build a hello world script.")
    return path


def _run(workspace, plan: str, **kwargs):
    (workspace / "plan.md").write_text(plan)
    return run_loop(
        "spec.md", "plan.md", workspace=str(workspace), backend="claude", **kwargs
    )


class TestRunLoop:
    """The loop with a stand-in for the agent."""

    @pytest.mark.parametrize(
        "plan",
        [
            "# Plan\n\n- [ ] One\n- [ ] Two\n",
            "# Plan\n\n1. [ ] One\n2. [ ] Two\n",
            "# Plan\n\n1. One\n2. Two\n",
            # Nobody can tick a numbered note.
            "- [ ] One\n- [ ] Two\n\n## Notes\n\n1. Keep it short\n",
            "1. One\n   1. Detail\n2. Two\n\n## Notes\n\n1. Keep it short\n",
            "## Phase 1\n\n1. One\n\n## Phase 2\n\n1. Two\n",
        ],
    )
    def test_runs_every_step_once(self, workspace, plan):
        result = _run(workspace, plan)

        assert (result.status, result.completed_steps, result.total_steps) == (
            "completed",
            2,
            2,
        )
        assert result.output.count("did a step") == 2

    @pytest.mark.parametrize("background", [False, True])
    @pytest.mark.parametrize("fence", ["```text", "~~~~text"])
    def test_numbered_context_and_code_are_not_steps(
        self, workspace, fake_cli, monkeypatch, fence, background
    ):
        closing = fence.removesuffix("text")
        context = (
            "# Plan\n\n## Context\n\n1. The API is REST\n\n"
            "## Requirements\n\n1. Preserve compatibility\n\n"
            "## Acceptance Criteria\n\n1. Requests succeed\n\n"
            f"{fence}\n## Steps\n1. Code sample\n{closing}\n\n"
        )
        plan = context + "## Steps\n\n1. Add endpoint\n2. Add tests\n"
        if background:
            fake_cli(
                "tmux",
                "import pathlib, subprocess, sys\n"
                "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True, check=True).stdout\n"
                "pathlib.Path('log').write_text(out)\n",
            )
            monkeypatch.chdir(workspace)
        result = _run(workspace, plan, background=background, max_iterations=4)

        if background:
            assert "Background Ralph Loop started" in result
            log = (workspace / "log").read_text(encoding="utf-8")
            assert log.count("did a step") == 2
            assert "All steps completed!" in log
        else:
            assert (result.status, result.completed_steps, result.total_steps) == (
                "completed",
                2,
                2,
            )
            assert result.output.count("did a step") == 2
        saved = (workspace / "plan.md").read_text(encoding="utf-8")
        assert saved == context + "## Steps\n\n1. [x] Add endpoint\n2. [x] Add tests\n"

    @pytest.mark.parametrize("background", [False, True])
    @pytest.mark.parametrize("ticks", ["```", "````"])
    def test_inline_code_span_does_not_hide_steps(
        self, workspace, fake_cli, monkeypatch, background, ticks
    ):
        plan = f"# Plan\n\n{ticks}plan.md{ticks}\n\n1. Build\n2. Test\n"
        if background:
            fake_cli(
                "tmux",
                "import pathlib, subprocess, sys\n"
                "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True, check=True).stdout\n"
                "pathlib.Path('log').write_text(out)\n",
            )
            monkeypatch.chdir(workspace)
        result = _run(workspace, plan, background=background, max_iterations=2)
        if background:
            assert isinstance(result, str)
            assert "Background Ralph Loop started" in result
            log = (workspace / "log").read_text(encoding="utf-8")
            assert log.count("did a step") == 2
            assert "All steps completed!" in log
        else:
            assert (result.status, result.completed_steps, result.total_steps) == (
                "completed",
                2,
                2,
            )
        assert (workspace / "plan.md").read_text(encoding="utf-8") == plan.replace(
            "1. Build\n2. Test", "1. [x] Build\n2. [x] Test"
        )

    @pytest.mark.parametrize("background", [False, True])
    @pytest.mark.parametrize("backend", ["claude", "gptme"])
    @pytest.mark.parametrize("marker", ["-", "*", "1."])
    def test_nested_checkbox_does_not_replace_top_level_steps(
        self, workspace, fake_cli, monkeypatch, background, backend, marker
    ):
        plan = (
            f"1. Build API\n   {marker} [ ] write handler\n2. Add tests\n"
            "\n## Requirements\nReturn HTTP 409 for duplicate names.\n"
            "\n```text\nExample response\n```\n"
        )
        # Follow the prompt's selected source line, not a second plan parser.
        # The old background prompt instead asks for the first unchecked box,
        # which is the nested detail on iteration two.
        fake_cli(
            backend,
            """
from pathlib import Path
import re
import sys
prompt = sys.stdin.read() if Path(sys.argv[0]).name == "claude" else sys.argv[-1]
assert "write handler" in prompt
assert "Return HTTP 409 for duplicate names." in prompt
assert "```text\\nExample response\\n```" in prompt
plan = Path("plan.md")
text = plan.read_text()
selected = re.search(r"- ORIGINAL: `([^\\n]+)`", prompt)
if selected:
    original = selected.group(1)
    assert original in text
    text = text.replace(original, original.replace("[ ]", "[x]", 1), 1)
else:
    text = text.replace("[ ]", "[x]", 1)
plan.write_text(text)
print("did a step")
""",
        )
        if background:
            fake_cli(
                "tmux",
                "import pathlib, subprocess, sys\n"
                "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True, check=True).stdout\n"
                "pathlib.Path('log').write_text(out)\n",
            )
            monkeypatch.chdir(workspace)
        (workspace / "spec.md").write_text("Build the demo", encoding="utf-8")
        (workspace / "plan.md").write_text(plan, encoding="utf-8")
        result = run_loop(
            "spec.md",
            "plan.md",
            workspace=str(workspace),
            backend=backend,
            background=background,
            max_iterations=2,
        )
        if background:
            log = (workspace / "log").read_text(encoding="utf-8")
            assert log.count("did a step") == 2
            assert "All steps completed!" in log
        else:
            assert (result.status, result.completed_steps, result.total_steps) == (
                "completed",
                2,
                2,
            )
        assert (workspace / "plan.md").read_text(encoding="utf-8") == plan.replace(
            "1. Build API", "1. [x] Build API"
        ).replace("2. Add tests", "2. [x] Add tests")

    @pytest.mark.parametrize("background", [False, True])
    @pytest.mark.parametrize("indent", ["    ", "\t"])
    @pytest.mark.parametrize("fence", ["```", "~~~"])
    def test_indented_code_fence_does_not_hide_real_step(
        self, workspace, fake_cli, monkeypatch, background, indent, fence
    ):
        plan = f"# Plan\n\n{indent}{fence}\n{indent}example\n\n- [ ] Build\n"
        if background:
            fake_cli(
                "tmux",
                "import pathlib, subprocess, sys\n"
                "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True, check=True).stdout\n"
                "pathlib.Path('log').write_text(out)\n",
            )
            monkeypatch.chdir(workspace)
        result = _run(workspace, plan, background=background, max_iterations=1)
        if background:
            assert isinstance(result, str)
            log = (workspace / "log").read_text(encoding="utf-8")
            assert log.count("did a step") == 1
            assert "All steps completed!" in log
        else:
            assert (result.status, result.completed_steps, result.total_steps) == (
                "completed",
                1,
                1,
            )
        assert (workspace / "plan.md").read_text(encoding="utf-8") == plan.replace(
            "- [ ] Build", "- [x] Build"
        )

    @pytest.mark.parametrize("background", [False, True])
    @pytest.mark.parametrize("indent", [" ", "  ", "   "])
    def test_indented_notes_heading_is_not_an_executable_step(
        self, workspace, fake_cli, monkeypatch, background, indent
    ):
        plan = f"# Plan\n1. Build\n\n{indent}## Notes\n1. Keep the existing API\n"
        if background:
            fake_cli(
                "tmux",
                "import pathlib, subprocess, sys\n"
                "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True, check=True).stdout\n"
                "pathlib.Path('log').write_text(out)\n",
            )
            monkeypatch.chdir(workspace)
        result = _run(workspace, plan, background=background, max_iterations=3)
        if background:
            log = (workspace / "log").read_text(encoding="utf-8")
            assert log.count("did a step") == 1
            assert "All steps completed!" in log
        else:
            assert (result.status, result.completed_steps, result.total_steps) == (
                "completed",
                1,
                1,
            )
        assert (workspace / "plan.md").read_text(encoding="utf-8") == plan.replace(
            "1. Build", "1. [x] Build"
        )

    @pytest.mark.parametrize("background", [False, True])
    def test_completed_plan_with_fenced_example_never_runs_agent(
        self, workspace, fake_cli, monkeypatch, background
    ):
        fake_cli("claude", "raise RuntimeError('No step should execute')")
        fake_cli(
            "tmux",
            "import pathlib, subprocess, sys\n"
            "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True, check=True)\n"
            "pathlib.Path('log').write_text(out.stdout + out.stderr)\n",
        )
        monkeypatch.chdir(workspace)
        plan = "- [x] Actual\n\n```markdown\n- [ ] Example\n```\n"
        result = _run(workspace, plan, background=background, max_iterations=2)
        if background:
            log = (workspace / "log").read_text(encoding="utf-8")
            assert "All steps completed!" in log
            assert "No step should execute" not in log
        else:
            assert result.status == "completed"
            assert result.output == ""
        assert (workspace / "plan.md").read_text(encoding="utf-8") == plan

    def test_step_added_by_the_agent_counts(self, workspace):
        (workspace / "spec.md").write_text("ADD A STEP")
        result = _run(workspace, "- [ ] One\n")

        assert (result.status, result.completed_steps, result.total_steps) == (
            "completed",
            2,
            2,
        )

    @pytest.mark.parametrize("background", [False, True])
    def test_plan_without_steps_is_an_error(self, workspace, background):
        result = _run(workspace, "# Plan\n\nJust do it.\n", background=background)

        assert result.status == "failed"
        assert "No steps found" in result.error

    @pytest.mark.parametrize("background", [False, True])
    def test_indented_numbered_plan_is_not_virtually_converted(
        self, workspace, background
    ):
        content = "  1. Build\n  2. Test\n"
        result = _run(workspace, content, background=background)
        assert result.status == "failed"
        assert "No steps found" in result.error
        assert (workspace / "plan.md").read_text(encoding="utf-8") == content

    @pytest.mark.parametrize("backend", ["claude", "gptme"])
    @pytest.mark.parametrize("background", [False, True])
    @pytest.mark.parametrize("max_iterations", [1, 3])
    def test_agent_erasing_plan_is_not_completion(
        self, workspace, fake_cli, monkeypatch, backend, background, max_iterations
    ):
        fake_cli(
            backend,
            "from pathlib import Path\nPath('plan.md').write_text('# Plan\\n')",
        )
        fake_cli(
            "tmux",
            "import pathlib, subprocess, sys\n"
            "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True)\n"
            "pathlib.Path('log').write_text(out.stdout + out.stderr)\n"
            "pathlib.Path('exit-code').write_text(str(out.returncode))\n",
        )
        monkeypatch.chdir(workspace)
        (workspace / "plan.md").write_text("- [ ] One\n- [ ] Two\n")
        result = run_loop(
            "spec.md",
            "plan.md",
            workspace=str(workspace),
            backend=backend,
            background=background,
            max_iterations=max_iterations,
        )
        if background:
            assert "Background Ralph Loop started" in result
            log = (workspace / "log").read_text(encoding="utf-8")
            assert "All steps completed!" not in log
            assert "No steps found" in log
            assert (workspace / "exit-code").read_text(encoding="utf-8") == "1"
        else:
            assert result.status == "failed"
            assert "No steps found" in result.error

    def test_background_loop_runs_every_step(self, workspace, fake_cli, monkeypatch):
        # Runs the script right away instead of in a session.
        fake_cli(
            "tmux",
            "import pathlib, subprocess, sys\n"
            "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True).stdout\n"
            "pathlib.Path('log').write_text(out)\n",
        )
        (workspace / "my plan.md").write_text(
            "1. One\n2. Two\n\nTick each [ ] when done.\n"
        )
        monkeypatch.chdir(workspace)
        run_loop(
            "spec.md", "my plan.md", backend="claude", background=True, max_iterations=4
        )

        log = (workspace / "log").read_text()
        assert log.count("did a step") == 2
        assert "All steps completed!" in log
        assert "1. [x] One\n2. [x] Two" in (workspace / "my plan.md").read_text()

    @pytest.mark.parametrize("backend", ["claude", "gptme"])
    @pytest.mark.parametrize("background", [False, True])
    def test_source_path_install_runs_without_installed_package(
        self, workspace, fake_cli, tmp_path, backend, background
    ):
        # The documented plugins.paths installation changes only the host's
        # import path. A fresh interpreter must not depend on our pytest venv.
        python = tmp_path / "isolated" / "bin" / "python"
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(python.parent.parent)],
            check=True,
        )
        fake_cli(
            "gptme",
            FAKE_CLAUDE.replace("prompt = sys.stdin.read()", "prompt = sys.argv[-1]"),
        )
        fake_cli(
            "tmux",
            "import pathlib, subprocess, sys\n"
            "out = subprocess.run([sys.argv[-1]], capture_output=True, text=True)\n"
            "pathlib.Path('log').write_text(out.stdout + out.stderr)\n"
            "sys.exit(out.returncode)\n",
        )
        (workspace / "plan.md").write_text("1. One\n2. Two\n", encoding="utf-8")
        source = Path(__file__).resolve().parents[1] / "src"
        code = """
import importlib.util, json, sys
assert importlib.util.find_spec('gptme_ralph') is None
sys.path.insert(0, sys.argv[1])
from gptme_ralph.tools.ralph_loop import run_loop
result = run_loop('spec.md', 'plan.md', backend=sys.argv[2],
                  background=sys.argv[3] == 'True', max_iterations=3)
print(json.dumps(result if isinstance(result, str) else result.status))
"""
        env = {
            k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")
        }
        host = subprocess.run(
            [str(python), "-I", "-c", code, str(source), backend, str(background)],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        result = json.loads(host.stdout)
        if background:
            log = (workspace / "log").read_text(encoding="utf-8")
            assert "Background Ralph Loop started" in result, log
            assert log.count("did a step") == 2
            assert "All steps completed!" in log
        else:
            assert result == "completed"
        assert (workspace / "plan.md").read_text(encoding="utf-8") == (
            "1. [x] One\n2. [x] Two\n"
        )

    def test_prompt_shows_the_step_as_it_is_in_the_file(self):
        plan = Plan.from_markdown("1. [x] One\n2. [ ] Two\n")
        prompt = _build_prompt("spec", plan, plan.steps[1], "plan.md")

        assert "1. [x] One\n2. [ ] Two" in prompt
        assert "ORIGINAL: `2. [ ] Two`" in prompt

    def test_text_starting_with_a_number_is_left_alone(self, workspace):
        result = _run(workspace, "1. One\n\n3.14 is the ratio\n")

        assert result.total_steps == 1
        assert "\n3.14 is the ratio" in (workspace / "plan.md").read_text(
            encoding="utf-8"
        )


class TestGeneratedPlan:
    """create_project with a stand-in for the model."""

    def test_claude_plan_is_saved(self, workspace):
        _, plan = create_project(
            "Demo", str(workspace), backend="claude", model="some-model"
        )

        assert "- [ ] First" in Path(plan).read_text(encoding="utf-8")

    def test_numbered_checkboxes_are_a_plan(self, workspace, fake_cli):
        fake_cli("gptme", "open('plan.md', 'w').write('# Plan\\n\\n1. [ ] Mine\\n')")
        _, plan = create_project("Demo", str(workspace), backend="gptme")

        assert "1. [ ] Mine" in Path(plan).read_text(encoding="utf-8")

    @pytest.mark.parametrize("backend", ["gptme", "claude"])
    @pytest.mark.parametrize("heading", ["# Plan\n\n", ""])
    def test_generated_numbered_plan_is_preserved(
        self, workspace, fake_cli, backend, heading
    ):
        generated = heading + "1. Create file\n2. Add tests\n"
        code = (
            f"open('plan.md', 'w').write({generated!r})"
            if backend == "gptme"
            else f"print({generated!r})"
        )
        fake_cli(backend, code)
        _, plan = create_project("Demo", str(workspace), backend=backend)

        assert Path(plan).read_text(encoding="utf-8").strip() == generated.strip()
        # Exercise the documented next call, using the existing step executor.
        fake_cli("claude", FAKE_CLAUDE)
        result = run_loop("spec.md", plan, workspace=str(workspace), backend="claude")
        assert (result.status, result.completed_steps, result.total_steps) == (
            "completed",
            2,
            2,
        )

    def test_generated_context_is_not_truncated(self, workspace, fake_cli):
        generated = "# Demo\n\n## Context\n1. API is REST\n\n## Steps\n1. Build\n"
        fake_cli("claude", f"print({generated!r})")
        _, plan = create_project("Demo", str(workspace), backend="claude")
        assert Path(plan).read_text(encoding="utf-8").strip() == generated.strip()
        fake_cli("claude", FAKE_CLAUDE)
        result = run_loop("spec.md", plan, workspace=str(workspace), backend="claude")
        assert (result.status, result.completed_steps, result.total_steps) == (
            "completed",
            1,
            1,
        )
        assert "1. API is REST" in Path(plan).read_text(encoding="utf-8")

    @pytest.mark.parametrize("backend", ["claude", "gptme-stdout"])
    @pytest.mark.parametrize("fence", ["```text", "~~~~text"])
    @pytest.mark.parametrize("wrapped", [False, True])
    def test_generated_fenced_example_is_preserved(
        self, workspace, fake_cli, backend, fence, wrapped
    ):
        closing = fence.removesuffix("text")
        # Exact reviewer reproduction, plus both fence styles and an outer
        # Markdown wrapper whose nested fence is shorter than its own.
        generated = f"# Demo\n\n{fence}\n1. Example\n{closing}\n\n## Steps\n1. Build\n"
        output = f"`````markdown\n{generated}`````\n" if wrapped else generated
        if backend == "claude":
            fake_cli("claude", f"print({output!r})")
            _, plan = create_project("Demo", str(workspace), backend="claude")
        else:
            # Exercise gptme's stdout compatibility caller as well as Claude.
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            fake_cli("gptme", f"print({output!r})")
            content = _generate_plan_gptme("Generate a plan", None, workspace)
            assert content is not None
            plan = str(workspace / "plan.md")
            Path(plan).write_text(content + "\n", encoding="utf-8")
        assert Path(plan).read_text(encoding="utf-8") == generated
        assert [s.description for s in Plan.from_markdown(generated).steps] == ["Build"]
        # The executor must tick the actual step, never a checkbox in an example.
        fake_cli("claude", FAKE_CLAUDE)
        result = run_loop("spec.md", plan, workspace=str(workspace), backend="claude")
        assert (result.status, result.completed_steps, result.total_steps) == (
            "completed",
            1,
            1,
        )
        assert Path(plan).read_text(encoding="utf-8") == generated.replace(
            "1. Build", "1. [x] Build"
        )

    @pytest.mark.parametrize("backend", ["claude", "gptme-stdout"])
    @pytest.mark.parametrize("fence", ["```markdown", "~~~md"])
    def test_prefaced_fenced_plan_is_saved_and_executed(
        self, workspace, fake_cli, backend, fence
    ):
        generated = "# Implementation Plan\n- [ ] Build\n"
        output = f"Here is the plan:\n{fence}\n{generated}{fence[:3]}\n"
        if backend == "claude":
            fake_cli("claude", f"print({output!r})")
            _, plan = create_project("Demo", str(workspace), backend="claude")
        else:
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            fake_cli("gptme", f"print({output!r})")
            content = _generate_plan_gptme("Generate a plan", None, workspace)
            assert content is not None
            plan = str(workspace / "plan.md")
            Path(plan).write_text(content + "\n", encoding="utf-8")
        assert Path(plan).read_text(encoding="utf-8") == generated
        fake_cli("claude", FAKE_CLAUDE)
        result = run_loop("spec.md", plan, workspace=str(workspace), backend="claude")
        assert (result.status, result.completed_steps, result.total_steps) == (
            "completed",
            1,
            1,
        )
        assert Path(plan).read_text(encoding="utf-8") == generated.replace("[ ]", "[x]")

    @pytest.mark.parametrize("backend", ["claude", "gptme-stdout"])
    @pytest.mark.parametrize("fence", ["```markdown", "~~~md"])
    def test_unclosed_plan_wrapper_is_rejected(
        self, workspace, fake_cli, backend, fence
    ):
        # A missing closing fence can mean truncated output, not a full plan.
        output = f"Here is the plan:\n{fence}\n# Implementation Plan\n- [ ] Partial\n"
        if backend == "claude":
            fake_cli("claude", f"print({output!r})")
            _, plan = create_project("Demo", str(workspace), backend="claude")
            saved = Path(plan).read_text(encoding="utf-8")
            assert "Partial" not in saved
            assert len(Plan.from_markdown(saved).steps) == 5
        else:
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            fake_cli("gptme", f"print({output!r})")
            assert _generate_plan_gptme("Generate a plan", None, workspace) is None

    @pytest.mark.parametrize("backend", ["claude", "gptme", "gptme-stdout"])
    @pytest.mark.parametrize("fence", ["```", "~~~"])
    @pytest.mark.parametrize("trailing_example", [False, True])
    @pytest.mark.parametrize(
        "wrapper_info", ["markdown", "md", "", "Markdown", "MD", " markdown", "\tMD"]
    )
    @pytest.mark.parametrize("inner", ["python\nx", "\n- [ ] Example only"])
    def test_nested_wrapper_with_same_length_fences_is_rejected(
        self, workspace, fake_cli, backend, fence, trailing_example, wrapper_info, inner
    ):
        # The inner closing fence ends the wrapper under CommonMark, which
        # would expose step B alone and drop the title and step A. A later
        # code sample can balance all delimiters without repairing that loss.
        output = (
            f"{fence}{wrapper_info}\n# Plan\n- [ ] A\n"
            f"{fence}{inner}\n{fence}\n- [ ] B\n{fence}\n"
        )
        if trailing_example:
            output += f"\nTo run:\n{fence}bash\nmake\n{fence}\n"
        code = (
            f"open('plan.md', 'w').write({output!r})"
            if backend == "gptme"
            else f"print({output!r})"
        )
        fake_cli(backend.split("-")[0], code)
        if backend != "gptme-stdout":
            _, plan = create_project("Demo", str(workspace), backend=backend)
            saved = Path(plan).read_text(encoding="utf-8")
            assert "- [ ] B" not in saved
            assert "Example only" not in saved
            assert len(Plan.from_markdown(saved).steps) == 5
        else:
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            assert _generate_plan_gptme("Generate a plan", None, workspace) is None

    @pytest.mark.parametrize("backend", ["claude", "gptme", "gptme-stdout"])
    @pytest.mark.parametrize("fence", ["```", "~~~"])
    @pytest.mark.parametrize("marker", ["-", "*", "1.", "1)"])
    def test_compact_checkbox_before_markdown_example_is_preserved(
        self, workspace, fake_cli, backend, fence, marker
    ):
        generated = (
            f"{marker}[ ] Real step\n{fence}markdown\n- [ ] Example only\n{fence}\n"
        )
        code = (
            f"open('plan.md', 'w').write({generated!r})"
            if backend == "gptme"
            else f"print({generated!r})"
        )
        fake_cli(backend.split("-")[0], code)
        if backend == "gptme-stdout":
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            saved = _generate_plan_gptme("Generate a plan", None, workspace)
        else:
            _, plan_path = create_project("Demo", str(workspace), backend=backend)
            saved = Path(plan_path).read_text(encoding="utf-8")
        assert saved is not None
        assert saved.strip() == generated.strip()
        assert [step.description for step in Plan.from_markdown(saved).steps] == [
            "Real step",
        ]

    @pytest.mark.parametrize("backend", ["claude", "gptme", "gptme-stdout"])
    @pytest.mark.parametrize("fence", ["```", "~~~"])
    @pytest.mark.parametrize("wrapper_info", [None, "markdown", "Markdown", "MD", ""])
    def test_complete_plan_with_bare_fenced_example_is_preserved(
        self, workspace, fake_cli, backend, fence, wrapper_info
    ):
        generated = f"# Plan\n- [ ] A\n{fence}\n- [ ] Example only\n{fence}\n- [ ] B\n"
        output = generated
        if wrapper_info is not None:
            outer = fence + fence[0]
            output = f"{outer}{wrapper_info}\n{generated}{outer}\n"
        code = (
            f"open('plan.md', 'w').write({output!r})"
            if backend == "gptme"
            else f"print({output!r})"
        )
        fake_cli(backend.split("-")[0], code)
        if backend == "gptme-stdout":
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            saved = _generate_plan_gptme("Generate a plan", None, workspace)
        else:
            _, plan_path = create_project("Demo", str(workspace), backend=backend)
            saved = Path(plan_path).read_text(encoding="utf-8")
        assert saved is not None
        assert saved.strip() == generated.strip()
        assert [step.description for step in Plan.from_markdown(saved).steps] == [
            "A",
            "B",
        ]

    @pytest.mark.parametrize("backend", ["claude", "gptme", "gptme-stdout"])
    @pytest.mark.parametrize("example", ["```plan.md```", "```python"])
    def test_inline_backticks_in_markdown_example_are_preserved(
        self, workspace, fake_cli, backend, example
    ):
        output = f"# Plan\n- [ ] Build\n```markdown\n{example}\n```"
        code = (
            f"open('plan.md', 'w').write({output!r})"
            if backend == "gptme"
            else f"print({output!r})"
        )
        fake_cli(backend.split("-")[0], code)
        if backend == "gptme-stdout":
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            plan = _generate_plan_gptme("Generate a plan", None, workspace)
        else:
            _, plan_path = create_project("Demo", str(workspace), backend=backend)
            plan = Path(plan_path).read_text(encoding="utf-8")

        assert plan is not None
        assert plan.strip() == output
        assert [step.description for step in Plan.from_markdown(plan).steps] == [
            "Build"
        ]

    @pytest.mark.parametrize("backend", ["claude", "gptme-stdout"])
    @pytest.mark.parametrize(
        "boundary",
        ["Human:", "Assistant:", "User:", "System: Done", "---", "\n\n\n\n"],
    )
    @pytest.mark.parametrize("fence", ["```", "~~~"])
    def test_unclosed_fence_after_plan_boundary_is_ignored(
        self, workspace, fake_cli, backend, boundary, fence
    ):
        generated = "# Implementation Plan\n- [ ] Build"
        output = f"{generated}\n{boundary}\n{fence}python\nx = 1\n"
        fake_cli(backend.split("-")[0], f"print({output!r})")
        if backend == "claude":
            _, plan = create_project("Demo", str(workspace), backend=backend)
            saved = Path(plan).read_text(encoding="utf-8")
        else:
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            saved = _generate_plan_gptme("Generate a plan", None, workspace)
        assert saved is not None
        assert saved.rstrip("\n") == generated

    @pytest.mark.parametrize("backend", ["claude", "gptme", "gptme-stdout"])
    @pytest.mark.parametrize("fence", ["```", "~~~"])
    @pytest.mark.parametrize("closed", [False, True])
    def test_generated_trailing_fence_policy(
        self, workspace, fake_cli, backend, fence, closed
    ):
        generated = "# Implementation Plan\n- [ ] A\n- [ ] B\n"
        output = generated + fence + "\n"
        if closed:
            output += f"1. Example, not a task\n{fence}\n"
        code = (
            f"open('plan.md', 'w').write({output!r})"
            if backend == "gptme"
            else f"print({output!r})"
        )
        fake_cli(backend.split("-")[0], code)
        if backend == "gptme-stdout":
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            saved = _generate_plan_gptme("Generate a plan", None, workspace)
            if not closed:
                assert saved is None
                return
        else:
            _, plan = create_project("Demo", str(workspace), backend=backend)
            saved = Path(plan).read_text(encoding="utf-8")
        assert saved is not None
        if closed:
            assert saved.rstrip("\n") == output.rstrip("\n")
            assert [s.description for s in Plan.from_markdown(saved).steps] == [
                "A",
                "B",
            ]
        else:
            # Intentional conservative fallback: a dangling delimiter cannot
            # distinguish a stray artifact from truncated additional tasks.
            assert "- [ ] A" not in saved
            assert "- [ ] B" not in saved
            assert len(Plan.from_markdown(saved).steps) == 5

    def test_fenced_example_without_actual_steps_uses_fallback(
        self, workspace, fake_cli
    ):
        output = "# Demo\n\n## Notes\n```markdown\n- [ ] Example\n```"
        fake_cli("claude", f"print({output!r})")
        _, plan = create_project("Demo", str(workspace), backend="claude")
        saved = Path(plan).read_text(encoding="utf-8")
        assert "Example" not in saved
        assert len(Plan.from_markdown(saved).steps) == 5

    @pytest.mark.parametrize("backend", ["claude", "gptme-stdout"])
    @pytest.mark.parametrize("fence", ["```markdown", "~~~markdown"])
    def test_separate_fences_are_not_a_whole_answer_wrapper(
        self, workspace, fake_cli, backend, fence
    ):
        closing = fence[:3]
        output = (
            f"Example:\n{fence}\n- [ ] Example\n{closing}\n"
            f"Actual plan:\n{fence}\n- [ ] Build\n{closing}"
        )
        fake_cli(backend.split("-")[0], f"print({output!r})")
        if backend == "claude":
            _, plan = create_project("Demo", str(workspace), backend=backend)
            saved = Path(plan).read_text(encoding="utf-8")
            assert "Example" not in saved
            assert len(Plan.from_markdown(saved).steps) == 5
        else:
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            assert _generate_plan_gptme("Generate a plan", None, workspace) is None

    @pytest.mark.parametrize("backend", ["claude", "gptme", "gptme-stdout"])
    def test_fully_indented_generated_list_is_not_partially_accepted(
        self, workspace, fake_cli, backend
    ):
        output = "  1. Build\n  2. Test\n"
        code = (
            f"open('plan.md', 'w').write({output!r})"
            if backend == "gptme"
            else f"print({output!r})"
        )
        fake_cli(backend.split("-")[0], code)
        if backend == "gptme-stdout":
            from gptme_ralph.tools.ralph_loop import _generate_plan_gptme

            assert _generate_plan_gptme("Generate a plan", None, workspace) is None
        else:
            _, plan = create_project("Demo", str(workspace), backend=backend)
            saved = Path(plan).read_text(encoding="utf-8")
            assert "Build" not in saved
            assert len(Plan.from_markdown(saved).steps) == 5

    def test_identical_regenerated_plan_is_kept(self, workspace, fake_cli):
        generated = "# Plan\n\n- [ ] Add endpoint\n- [ ] Add tests\n"
        (workspace / "plan.md").write_text(generated, encoding="utf-8")
        fake_cli("gptme", f"open('plan.md', 'w').write({generated!r})")
        _, plan = create_project("Demo", str(workspace), backend="gptme")
        assert Path(plan).read_text(encoding="utf-8") == generated

    def test_plan_of_an_earlier_project_is_not_reused(self, workspace, fake_cli):
        fake_cli("gptme", "raise SystemExit(1)")
        (workspace / "plan.md").write_text("- [x] Something else\n")
        _, plan = create_project("Demo", str(workspace), backend="gptme")

        assert "Something else" not in Path(plan).read_text(encoding="utf-8")
        assert "- [ ] Step 1" in Path(plan).read_text(encoding="utf-8")


class TestCreateSpec:
    """Tests for the create_spec function."""

    def test_create_spec_creates_file(self, tmp_path):
        """Test that create_spec creates a spec file."""
        from gptme_ralph.tools.ralph_loop import create_spec

        result = create_spec(
            "Build a REST API",
            output_file="spec.md",
            workspace=str(tmp_path),
        )

        assert "Spec created" in result
        spec_file = tmp_path / "spec.md"
        assert spec_file.exists()

    def test_create_spec_includes_task(self, tmp_path):
        """Test that spec includes the task description."""
        from gptme_ralph.tools.ralph_loop import create_spec

        task = "Implement user authentication with JWT"
        create_spec(task, workspace=str(tmp_path))

        content = (tmp_path / "spec.md").read_text()
        assert task in content
        assert "Requirements" in content


class TestCreateProject:
    """Tests for the create_project function."""

    def test_create_project_creates_both_files(self, tmp_path):
        """Test that create_project creates spec and plan files."""
        from gptme_ralph.tools.ralph_loop import create_project

        # Use use_llm=False to skip LLM call in tests
        spec_path, plan_path = create_project(
            "Build a CLI tool",
            workspace=str(tmp_path),
            use_llm=False,
        )

        assert (tmp_path / "spec.md").exists()
        assert (tmp_path / "plan.md").exists()
        assert "spec.md" in spec_path
        assert "plan.md" in plan_path

    def test_create_project_returns_tuple(self, tmp_path):
        """Test that create_project returns a tuple of paths."""
        from gptme_ralph.tools.ralph_loop import create_project

        result = create_project(
            "Build something",
            workspace=str(tmp_path),
            use_llm=False,
        )

        assert isinstance(result, tuple)
        assert len(result) == 2


class TestExtractPlanFromOutput:
    """Tests for the _extract_plan_from_output helper."""

    def test_extract_simple_plan(self):
        """Test extracting a simple plan."""
        from gptme_ralph.tools.ralph_loop import _extract_plan_from_output

        output = """# Implementation Plan

- [ ] Step 1: Create the file
- [ ] Step 2: Add logic
- [ ] Step 3: Test
"""
        result = _extract_plan_from_output(output)
        assert result is not None
        assert "- [ ] Step 1" in result
        assert "- [ ] Step 3" in result

    def test_extract_plan_with_preamble(self):
        """Test extracting plan when there's text before it."""
        from gptme_ralph.tools.ralph_loop import _extract_plan_from_output

        output = """Here's the plan for your task:

# Implementation Plan

- [ ] Step 1: Create the file
- [ ] Step 2: Add logic
"""
        result = _extract_plan_from_output(output)
        assert result is not None
        assert "# Implementation Plan" in result
        assert "- [ ] Step 1" in result

    @pytest.mark.parametrize("marker", ["-", "*", "1."])
    def test_extract_plan_without_a_heading(self, marker):
        from gptme_ralph.tools.ralph_loop import _extract_plan_from_output

        plan = f"{marker} [ ] Create file\n{marker} [ ] Add tests"
        assert _extract_plan_from_output(f"Here you go:\n\n{plan}") == plan

    def test_extract_plan_returns_none_for_invalid(self):
        """Test that invalid output returns None."""
        from gptme_ralph.tools.ralph_loop import _extract_plan_from_output

        # No checkboxes
        result = _extract_plan_from_output("Just some text without any plan format")
        assert result is None

    def test_extract_plan_handles_completed_checkboxes(self):
        """Test extracting plan with completed items."""
        from gptme_ralph.tools.ralph_loop import _extract_plan_from_output

        output = """# Plan

- [x] Step 1: Done
- [ ] Step 2: Pending
"""
        result = _extract_plan_from_output(output)
        assert result is not None
        assert "- [x] Step 1" in result
