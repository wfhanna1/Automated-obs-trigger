import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
import venv

from project_gate import completion_issue, ownership_issue, python_lint_issue


class OwnershipTests(unittest.TestCase):
    def test_unassigned_worker_cannot_edit_source(self):
        command = "*** Begin Patch\n*** Add File: src/review.py\n*** End Patch"
        self.assertIn("OBS_HOOK_ROLE", ownership_issue(Path.cwd(), Path.cwd(), command, None))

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
    def invoke(self, event, data):
        root = Path(__file__).resolve().parents[2]
        definition = json.loads((root / ".codex/hooks.json").read_text())
        command = definition["hooks"][event][0]["hooks"][0]["command"]
        return subprocess.run(
            ["bash", "-c", command], cwd=root, env=dict(os.environ, OBS_HOOK_ROLE="code-reviewer"),
            input=data, text=True, capture_output=True, check=True,
        )

    def test_invalid_json_in_registered_pre_edit_denies_the_patch(self):
        result = self.invoke("PreToolUse", "invalid JSON")
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_registered_stop_rejects_the_wrong_payload_event(self):
        result = self.invoke("Stop", '{"hook_event_name":"Unrelated"}')
        self.assertEqual(json.loads(result.stdout)["decision"], "block")

    def test_post_edit_blocks_when_no_patch_path_can_be_verified(self):
        root = Path(__file__).resolve().parents[2]
        result = self.invoke("PostToolUse", json.dumps({
            "hook_event_name": "PostToolUse", "cwd": str(root), "tool_name": "apply_patch",
            "tool_input": {"command": "not a patch"},
        }))
        self.assertEqual(json.loads(result.stdout)["decision"], "block")

    def test_registered_pre_edit_denies_a_reviewer_write(self):
        root = Path(__file__).resolve().parents[2]
        payload = {
            "hook_event_name": "PreToolUse",
            "cwd": str(root),
            "tool_name": "apply_patch",
            "tool_input": {"command": "*** Begin Patch\n*** Add File: src/review.py\n*** End Patch"},
        }
        result = self.invoke("PreToolUse", json.dumps(payload))
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


class InterpreterTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "repo"
        self.root.mkdir()
        source = Path(__file__).resolve().parents[2]
        shutil.copytree(source / ".codex", self.root / ".codex", ignore=shutil.ignore_patterns("__pycache__"))
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        tools = Path(temporary.name) / "bin"
        tools.mkdir()
        ambient = tools / "python3"
        ambient.write_text("#!/bin/sh\nexit 97\n")
        ambient.chmod(0o700)
        self.log = Path(temporary.name) / "commands"
        self.env = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", OBS_CHECK_LOG=str(self.log))
        self.interpreter = self.root / ".venv/bin/python"

    def install_fixture_checks(self, failing=None):
        venv.EnvBuilder(with_pip=False).create(self.root / ".venv")
        purelib = subprocess.check_output(
            [str(self.interpreter), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
        ).strip()
        for name in ("ruff", "mypy", "pytest"):
            (Path(purelib) / f"{name}.py").write_text(
                "import os, sys\n"
                "with open(os.environ['OBS_CHECK_LOG'], 'a') as log:\n"
                "    log.write(__spec__.name + '\\t' + sys.executable + '\\n')\n"
                f"raise SystemExit({int(name == failing)})\n"
            )

    def invoke(self, event, payload):
        definition = json.loads((self.root / ".codex/hooks.json").read_text())
        command = definition["hooks"][event][0]["hooks"][0]["command"]
        return subprocess.run(
            ["/bin/sh", "-c", command], cwd=self.root, env=self.env,
            input=payload, text=True, capture_output=True,
        )

    def test_registered_stop_uses_project_python_even_with_broken_ambient_python(self):
        self.install_fixture_checks()
        result = self.invoke("Stop", json.dumps({"hook_event_name": "Stop", "cwd": str(self.root)}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            self.log.read_text().splitlines(),
            [f"{name}\t{self.interpreter}" for name in ("ruff", "mypy", "pytest")],
        )

    def test_an_ambient_executable_at_the_project_path_is_invalid(self):
        self.interpreter.parent.mkdir(parents=True)
        self.interpreter.symlink_to(Path(sys.executable).resolve())
        self.env["OBS_HOOK_ROLE"] = "backend-engineer"
        result = self.invoke("PreToolUse", json.dumps({
            "hook_event_name": "PreToolUse", "cwd": str(self.root), "tool_name": "apply_patch",
            "tool_input": {"command": "*** Begin Patch\n*** Add File: src/example.py\n*** End Patch"},
        }))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_post_edit_blocks_when_ruff_is_missing(self):
        venv.EnvBuilder(with_pip=False).create(self.root / ".venv")
        (self.root / "function_app.py").write_text("example = 1\n")
        result = self.invoke("PostToolUse", json.dumps({
            "hook_event_name": "PostToolUse", "cwd": str(self.root), "tool_name": "apply_patch",
            "tool_input": {"command": "*** Begin Patch\n*** Update File: function_app.py\n*** End Patch"},
        }))
        self.assertEqual(result.returncode, 0, result.stderr)
        reply = json.loads(result.stdout)
        self.assertEqual(reply["decision"], "block")
        self.assertIn("Ruff", reply["reason"])

    def test_completion_rechecks_a_failed_gate_after_a_continuation(self):
        self.install_fixture_checks(failing="mypy")
        for event in ("Stop", "SubagentStop"):
            with self.subTest(event=event):
                result = self.invoke(event, json.dumps({
                    "hook_event_name": event, "cwd": str(self.root), "stop_hook_active": True,
                }))
                self.assertEqual(result.returncode, 0, result.stderr)
                reply = json.loads(result.stdout)
                self.assertIs(reply["continue"], False)
                self.assertIn("Mypy", reply["stopReason"])
        self.assertEqual(len(self.log.read_text().splitlines()), 6)
