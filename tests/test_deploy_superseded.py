"""A deploy restarts the desk, so a run stands down when a newer push will deploy its commit.

`scripts/superseded.py` decides it from the paths changed on main since the run's commit,
against the workflow's own `paths-ignore`: a newer code path started a run that builds
main's head, while a newer ignored path started none and this run must deploy.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
sys.path.insert(0, str(ROOT / "scripts"))

import superseded  # noqa: E402


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def test_the_script_reads_the_same_ignore_list_github_does():
    """Read as text on the runner; a parse that drifted from the YAML would deploy on paths
    GitHub ignores, or stand down for a push that started no run."""
    want = _workflow()[True]["push"]["paths-ignore"]
    assert superseded.ignored_patterns(WORKFLOW.read_text()) == want
    assert "tests/**" in want


@pytest.mark.parametrize(
    ("paths", "code"),
    [
        (["docs/deployment.md", "tests/test_x.py", "ui/src/app.ts"], False),
        ([".claude/skills/a/SKILL.md", "AGENTS.md", "till_infinity/x/README.md"], False),
        ([], False),
        (["till_infinity/strategies/mm/grid_mm.py"], True),
        (["docs/a.md", "uv.lock"], True),
        (["pyproject.toml"], True),
        (["scripts/deploy.sh"], True),
        (["Dockerfile"], True),
    ],
    ids=["docs-tests-ui", "markdown", "nothing", "code", "mixed", "deps", "deploy", "image"],
)
def test_only_a_newer_code_change_supersedes_a_deploy(paths, code):
    """Ignored paths since this commit started no run, so it must deploy; anything else did,
    and that run carries this commit. `**/*.md` matches at any depth, as on GitHub."""
    patterns = superseded.ignored_patterns(WORKFLOW.read_text())
    assert superseded.runs_code(paths, patterns) is code


def test_the_script_prints_its_verdict_for_the_workflow():
    """The workflow reads one word from stdout; a code path and, as the control, a docs path."""
    run = [sys.executable, str(ROOT / "scripts" / "superseded.py")]
    code = subprocess.run(
        run, input="till_infinity/a.py\n", capture_output=True, text=True, check=True
    )
    docs = subprocess.run(run, input="docs/a.md\n", capture_output=True, text=True, check=True)
    assert (code.stdout.strip(), docs.stdout.strip()) == ("true", "false")


def test_the_deploy_waits_for_settle_and_runs_unless_superseded():
    """Without the `if` every run deploys; without `needs` the verdict is read before it is
    made. The concurrency never cancels a run in progress: a half-finished deploy stays."""
    jobs = _workflow()["jobs"]
    assert jobs["settle"]["needs"] == "manifest"
    assert jobs["deploy"]["needs"] == "settle"
    assert jobs["deploy"]["if"] == "needs.settle.outputs.superseded != 'true'"
    assert _workflow()["concurrency"] == {"group": "deploy", "cancel-in-progress": False}
