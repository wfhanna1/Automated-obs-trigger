import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock

from project_gate import completion_issue, ownership_issue, python_lint_issue


class OwnershipTests(unittest.TestCase):
    def test_backend_patch_cannot_move_source_into_infrastructure(self):
        patch = (
            "*** Begin Patch\n*** Update File: src/service.py\n"
            "*** Move to: infra/service.py\n*** End Patch"
        )
        issue = ownership_issue(Path.cwd(), Path.cwd(), patch, "backend-engineer")
        self.assertIn("infra/service.py", issue)

    def test_lint_reports_an_edited_python_file_without_touching_deleted_files(self):
        patch = (
            "*** Begin Patch\n*** Update File: function_app.py\n"
            "*** Delete File: deleted-test.py\n*** End Patch"
        )
        run = Mock(return_value=Mock(returncode=1))
        issue = python_lint_issue(Path.cwd(), Path.cwd(), patch, run)
        self.assertIn("Ruff", issue)
        self.assertEqual(run.call_args.args[0][-1], "function_app.py")

    def test_completion_reports_failed_typecheck_after_running_all_checks(self):
        run = Mock(side_effect=[Mock(returncode=0), Mock(returncode=1), Mock(returncode=0)])
        issue = completion_issue(Path.cwd(), run)
        self.assertIn("Mypy", issue)
        self.assertEqual([call.args[0][2] for call in run.call_args_list], ["ruff", "mypy", "pytest"])

    def test_completion_never_selects_the_live_azure_tests(self):
        run = Mock(return_value=Mock(returncode=0))
        completion_issue(Path.cwd(), run)
        self.assertEqual(run.call_args.args[0][-2:], ["-m", "not integration"])


class RegisteredHookTests(unittest.TestCase):
    def test_registered_pre_edit_denies_a_reviewer_write(self):
        root = Path(__file__).resolve().parents[2]
        command = json.loads((root / ".codex/hooks.json").read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        payload = {
            "hook_event_name": "PreToolUse",
            "cwd": str(root),
            "tool_input": {"command": "*** Begin Patch\n*** Add File: src/review.py\n*** End Patch"},
        }
        result = subprocess.run(
            ["bash", "-c", command], cwd=root, env=dict(os.environ, OBS_HOOK_ROLE="code-reviewer"),
            input=json.dumps(payload), text=True, capture_output=True, check=True,
        )
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
