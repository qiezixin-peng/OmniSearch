from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
SHA_REF_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _load_workflow(name: str) -> dict:
    path = WORKFLOWS_DIR / name
    assert path.is_file(), f"Missing workflow file: {path}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _triggers(workflow: dict) -> dict:
    # PyYAML 1.1 parses bare `on:` key as boolean True.
    triggers = workflow.get("on") if "on" in workflow else workflow.get(True)
    assert isinstance(triggers, dict)
    return triggers


def test_ci_workflow_triggers_permissions_timeouts_and_error_reporting() -> None:
    wf = _load_workflow("ci.yml")
    triggers = _triggers(wf)

    assert triggers["push"]["branches"] == ["main", "ai/dev"]
    assert triggers["pull_request"]["branches"] == ["main", "ai/dev"]
    assert "workflow_dispatch" in triggers
    assert wf["permissions"] == {"contents": "read"}

    test_job = wf["jobs"]["test"]
    assert isinstance(test_job["timeout-minutes"], int) and test_job["timeout-minutes"] > 0

    steps = test_job["steps"]
    assert len(steps) >= 5
    for step in steps:
        assert isinstance(step.get("timeout-minutes"), int) and step["timeout-minutes"] > 0
        if "uses" in step:
            assert SHA_REF_RE.match(step["uses"]), f"Action must be SHA-pinned: {step['uses']}"
        if "run" in step:
            assert "::error" in step["run"], f"Step {step.get('name')} must emit ::error on failure"

    commands = "\n".join(step.get("run", "") for step in steps)
    assert 'python -m pip install -e ".[dev]"' in commands
    assert "ruff check src tests" in commands
    assert "pytest -q" in commands


def test_scheduled_health_workflow_guards_external_deps_and_alerts() -> None:
    wf = _load_workflow("scheduled-health.yml")
    triggers = _triggers(wf)

    assert triggers["schedule"] == [{"cron": "0 1 * * 1"}]
    assert "workflow_dispatch" in triggers
    assert wf["permissions"] == {"contents": "read", "issues": "write"}

    health_job = wf["jobs"]["health-check"]
    assert isinstance(health_job["timeout-minutes"], int) and health_job["timeout-minutes"] > 0
    for step in health_job["steps"]:
        assert isinstance(step.get("timeout-minutes"), int) and step["timeout-minutes"] > 0
        if "uses" in step:
            assert SHA_REF_RE.match(step["uses"]), f"Action must be SHA-pinned: {step['uses']}"
        if "run" in step:
            assert "::error" in step["run"]

    health_commands = "\n".join(step.get("run", "") for step in health_job["steps"])
    assert 'run_step "ruff check src tests" ruff check src tests' in health_commands
    assert 'run_step "pytest -q" pytest -q' in health_commands

    report_alert = wf["jobs"]["report-alert"]
    assert report_alert["needs"] == "health-check"
    assert report_alert["permissions"] == {"issues": "write", "contents": "read"}
    assert report_alert["uses"] == (
        "qiezixin-peng/automation-kit/.github/workflows/ops-alert-upsert.yml@main"
    )
    assert report_alert["with"]["alert_key"] == "omnisearch-weekly-health"
    assert "needs.health-check.outputs.status == 'success'" in report_alert["with"]["check_status"]
    assert "github.run_id" in report_alert["with"]["run_url"]

    alert_failure = wf["jobs"]["report-alert-failure"]
    assert alert_failure["needs"] == "report-alert"
    assert "needs.report-alert.result == 'failure'" in alert_failure["if"]
    assert isinstance(alert_failure["timeout-minutes"], int)
    assert alert_failure["timeout-minutes"] > 0
    assert all(
        isinstance(step.get("timeout-minutes"), int) and step["timeout-minutes"] > 0
        for step in alert_failure["steps"]
    )
    assert any("::error" in step.get("run", "") for step in alert_failure["steps"])


def test_issue_triage_workflow_supports_dispatch_and_failure_diagnostics() -> None:
    wf = _load_workflow("issue-triage.yml")
    triggers = _triggers(wf)

    assert triggers["issues"] == {"types": ["opened"]}
    assert "workflow_dispatch" in triggers
    assert "issue_number" in triggers["workflow_dispatch"]["inputs"]
    assert wf["permissions"] == {"issues": "write", "contents": "read"}

    triage_job = wf["jobs"]["triage"]
    assert "github.event_name == 'issues'" in triage_job["if"]
    assert triage_job["uses"] == (
        "qiezixin-peng/automation-kit/.github/workflows/issue-triage.yml@main"
    )
    assert triage_job["with"]["stage"] == "maintenance"
    assert triage_job["with"]["project_url"] == "https://github.com/users/qiezixin-peng/projects/1"
    assert triage_job["secrets"] == "inherit"

    diag_job = wf["jobs"]["triage-failure-diagnostics"]
    assert diag_job["needs"] == "triage"
    assert "needs.triage.result == 'failure'" in diag_job["if"]
    assert isinstance(diag_job["timeout-minutes"], int) and diag_job["timeout-minutes"] > 0
    assert all(
        isinstance(step.get("timeout-minutes"), int) and step["timeout-minutes"] > 0
        for step in diag_job["steps"]
    )
    assert any("::error" in step.get("run", "") for step in diag_job["steps"])

    verify_job = wf["jobs"]["triage-dispatch-verify"]
    assert "github.event_name == 'workflow_dispatch'" in verify_job["if"]
    assert isinstance(verify_job["timeout-minutes"], int) and verify_job["timeout-minutes"] > 0
    verify_step = verify_job["steps"][0]
    assert isinstance(verify_step["timeout-minutes"], int) and verify_step["timeout-minutes"] > 0
    assert SHA_REF_RE.match(verify_step["uses"])
    assert verify_step["with"]["retries"] == 3
    assert "core.error(" in verify_step["with"]["script"]
    assert "core.setFailed(" in verify_step["with"]["script"]


def test_ci_workflow_rca_doc_records_all_failed_runs() -> None:
    rca_path = REPO_ROOT / "docs" / "ci-workflow-failures-rca.md"
    assert rca_path.is_file(), f"Missing RCA document: {rca_path}"
    content = rca_path.read_text(encoding="utf-8")
    for run_id in ("49769684024", "49320121396", "47790733259", "47775520108"):
        assert run_id in content, f"RCA doc must document failed run {run_id}"
    assert "test_ego_interact_keeps_session_and_closes_cleanly" in content
