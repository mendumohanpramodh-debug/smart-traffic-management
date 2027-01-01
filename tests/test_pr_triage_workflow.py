from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "pr-triage.yml"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CODEOWNERS_PATH = REPO_ROOT / ".github" / "CODEOWNERS"
PR_TEMPLATE_PATH = REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"
ISSUE_TEMPLATE_DIR = REPO_ROOT / ".github" / "ISSUE_TEMPLATE"
BRANCH_PROTECTION_SCRIPT = REPO_ROOT / "scripts" / "enable_branch_protection.sh"


def _extract_triage_logic() -> str:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    match = re.search(
        r"// --- BEGIN TRIAGE LOGIC ---(.*?)// --- END TRIAGE LOGIC ---",
        text,
        flags=re.DOTALL,
    )
    assert match is not None, "triage logic markers not found in pr-triage.yml"
    # Dedent the embedded YAML block scalar cleanly.
    lines = match.group(1).splitlines()
    non_empty = [line for line in lines if line.strip()]
    indent = min(len(line) - len(line.lstrip(" ")) for line in non_empty)
    return "\n".join(line[indent:] if len(line) >= indent else "" for line in lines)


def _run_triage_js(expr: str) -> object:
    logic = _extract_triage_logic()
    harness = f"""
{logic}
const result = ({expr});
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", harness],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_governance_files_exist_and_are_well_formed():
    assert CODEOWNERS_PATH.is_file()
    codeowners = CODEOWNERS_PATH.read_text(encoding="utf-8")
    assert "* @mendumohanpramodh-debug" in codeowners

    assert PR_TEMPLATE_PATH.is_file()
    pr_template = PR_TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "## Summary" in pr_template
    assert "## Testing Checklist" in pr_template

    for filename in ("bug_report.yml", "feature_request.yml", "config.yml"):
        assert (ISSUE_TEMPLATE_DIR / filename).is_file()

    assert BRANCH_PROTECTION_SCRIPT.is_file()
    proc = subprocess.run(
        ["bash", str(BRANCH_PROTECTION_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["required_status_checks"]["strict"] is True
    assert payload["required_status_checks"]["contexts"] == [
        "test (3.11)",
        "test (3.12)",
        "docker",
    ]
    reviews = payload["required_pull_request_reviews"]
    assert reviews["dismiss_stale_reviews"] is True
    assert reviews["require_code_owner_reviews"] is True
    assert reviews["required_approving_review_count"] == 1


def test_ci_workflow_check_names_unchanged():
    yaml = pytest.importorskip("yaml")
    ci = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert set(ci["jobs"].keys()) == {"test", "docker"}
    assert ci["jobs"]["test"]["strategy"]["matrix"]["python-version"] == ["3.11", "3.12"]


def test_pr_triage_workflow_schema_and_security_guardrails():
    yaml = pytest.importorskip("yaml")
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw)

    # PyYAML 1.1 parses unquoted `on` as boolean True.
    triggers = workflow.get("on") or workflow.get(True)
    assert "pull_request" in triggers
    assert "workflow_dispatch" in triggers
    assert "workflow_run" in triggers

    # Guardrail: strictly contents: read and pull-requests: write only.
    assert workflow["permissions"] == {
        "contents": "read",
        "pull-requests": "write",
    }

    # Guardrail: never checkout/execute untrusted fork code and never auto-merge/close PRs.
    assert "actions/checkout" not in raw
    assert "pulls.merge" not in raw
    assert "pulls.update" not in raw
    assert "issues.update" not in raw


def test_triage_classifies_wave_1_standalone_clean_pr():
    res = _run_triage_js(
        """
        classifyPullRequest(
          { draft: false, mergeable: true, mergeable_state: "clean", additions: 25, deletions: 10 },
          ["signal_control/smart_signal.py", "tests/test_signal.py"]
        )
        """
    )
    assert res["waveLabel"] == "wave-1-standalone"
    assert res["ciLabel"] == "ci-clean"
    assert res["conflictLabel"] == "mergeable-clean"
    assert res["sizeLabel"] == "size/s"
    assert res["hotFileLabels"] == []
    assert res["areaLabels"] == ["area/signal-control", "area/tests"]
    assert "wave-1-standalone" in res["labels"]
    assert "ci-clean" in res["labels"]


def test_triage_classifies_wave_2_standalone_unstable_pr():
    res = _run_triage_js(
        """
        classifyPullRequest(
          { draft: false, mergeable: true, mergeable_state: "unstable", additions: 4, deletions: 2 },
          ["core/config.py"]
        )
        """
    )
    assert res["waveLabel"] == "wave-2-retest"
    assert res["ciLabel"] == "ci-unstable"
    assert res["conflictLabel"] == "mergeable-clean"
    assert res["sizeLabel"] == "size/xs"
    assert res["hotFileLabels"] == []
    assert res["areaLabels"] == ["area/core"]


def test_triage_classifies_wave_3_hot_file_overlap_pr():
    res = _run_triage_js(
        """
        classifyPullRequest(
          { draft: false, mergeable: true, mergeable_state: "clean", additions: 120, deletions: 40 },
          ["dashboard/app.py", "tests/test_api.py", "dashboard/static/css/style.css"]
        )
        """
    )
    assert res["waveLabel"] == "wave-3-serialized"
    assert res["ciLabel"] == "ci-clean"
    assert res["conflictLabel"] == "mergeable-clean"
    assert res["sizeLabel"] == "size/m"
    assert res["hotFileLabels"] == [
        "hot-file-overlap",
        "hot-file/dashboard-app",
        "hot-file/dashboard-css",
        "hot-file/test-api",
    ]
    assert res["areaLabels"] == ["area/dashboard", "area/tests"]


def test_triage_classifies_wave_3_conflicting_dirty_pr():
    res = _run_triage_js(
        """
        classifyPullRequest(
          { draft: false, mergeable: false, mergeable_state: "dirty", additions: 300, deletions: 50 },
          ["detection/detector.py"]
        )
        """
    )
    assert res["waveLabel"] == "wave-3-serialized"
    assert res["conflictLabel"] == "conflict-dirty"
    assert res["sizeLabel"] == "size/l"
    assert res["hotFileLabels"] == []
    assert res["areaLabels"] == ["area/detection"]


def test_triage_classifies_draft_pr_without_wave_label():
    res = _run_triage_js(
        """
        classifyPullRequest(
          { draft: true, mergeable: true, mergeable_state: "clean", additions: 600, deletions: 20 },
          ["docs/API.md", "tests/test_dashboard_accessibility.py"]
        )
        """
    )
    assert res["waveLabel"] == "status-draft"
    assert res["sizeLabel"] == "size/xl"
    assert "hot-file-overlap" in res["hotFileLabels"]
    assert "hot-file/test-dashboard-a11y" in res["hotFileLabels"]
    assert not any(label.startswith("wave-") for label in res["labels"])


def test_triage_label_diff_preserves_unmanaged_manual_labels():
    diff = _run_triage_js(
        """
        computeLabelDiff(
          ["bug", "do-not-merge", "wave-2-retest", "ci-unstable", "size/s"],
          ["wave-1-standalone", "ci-clean", "mergeable-clean", "size/s"]
        )
        """
    )
    assert diff["toAdd"] == ["ci-clean", "mergeable-clean", "wave-1-standalone"]
    assert diff["toRemove"] == ["ci-unstable", "wave-2-retest"]
