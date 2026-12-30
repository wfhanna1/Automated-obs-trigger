"""Codex checks for OBS edit ownership and local handoff."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys


PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Delete File|Update File|Move to): (.+)$", re.M)
SHARED = ("config/servers.example.yaml", "schedules/")
OWNED = {
    "backend-engineer": ("function_app.py", "src/") + SHARED,
    "platform-engineer": ("infra/", ".github/", "host.json", "requirements.txt") + SHARED,
    "qa-engineer": ("tests/",),
    "security-reviewer": (),
    "code-reviewer": (),
    "tech-lead": ("docs/", ".codex/"),
}
CHECKS = (
    ("Ruff", ("ruff", "check", ".")),
    ("Mypy", ("mypy", "src", "function_app.py", "--ignore-missing-imports")),
    ("pytest", ("pytest", "tests/unit", "tests/integration", "-q", "-m", "not integration")),
)
COMPLETION_EVENTS = {"Stop", "SubagentStop"}
EVENTS = {"PreToolUse", "PostToolUse"} | COMPLETION_EVENTS


def blocked(event, reason, continued=False):
    if event == "PreToolUse":
        return {"hookSpecificOutput": {
            "hookEventName": event, "permissionDecision": "deny", "permissionDecisionReason": reason,
        }}
    if event in COMPLETION_EVENTS and continued:
        return {"continue": False, "stopReason": reason, "systemMessage": reason}
    return {"decision": "block", "reason": reason}


def patch_paths(root, cwd, command):
    paths = []
    for filename in PATCH_PATH.findall(command):
        paths.append((cwd / filename).resolve().relative_to(root).as_posix())
    return paths


def ownership_issue(root, cwd, command, role):
    if not role:
        return "OBS_HOOK_ROLE is required. Use the role approved for this worker."
    rules = OWNED.get(role)
    if rules is None:
        return "Unknown OBS hook role. Use the role approved for this worker."
    try:
        paths = patch_paths(root, cwd, command)
    except ValueError:
        return "The patch targets a path outside this checkout."
    if not paths:
        return "The hook could not identify a file path in this patch."
    for path in paths:
        if not any(path.startswith(rule) if rule.endswith("/") else path == rule for rule in rules):
            return f"The {role} role does not own {path}."
    return None


def python_lint_issue(root, cwd, command, run=subprocess.run):
    try:
        paths = patch_paths(root, cwd, command)
    except ValueError:
        return "The hook could not verify the patch paths in this checkout."
    if not paths:
        return "The hook could not identify a file path in this patch."
    files = sorted({path for path in paths if path.endswith(".py") and (root / path).is_file()})
    if not files:
        return None
    result = run(
        [sys.executable, "-m", "ruff", "check", "--", *files],
        cwd=root, capture_output=True, timeout=15,
    )
    if result.returncode:
        return "Ruff could not check all edited Python files. Run the project Ruff check and inspect its output."
    return None


def completion_issue(root, run=subprocess.run):
    failed = []
    for label, arguments in CHECKS:
        try:
            result = run([sys.executable, "-m", *arguments], cwd=root, capture_output=True, timeout=40)
            if result.returncode:
                failed.append(label)
        except (OSError, subprocess.TimeoutExpired):
            failed.append(label)
    if failed:
        return f"OBS handoff checks need attention: {', '.join(failed)}. Run them in the project environment."
    return None


def has_local_changes(root):
    status = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=normal"], cwd=root,
    )
    if status:
        return True
    for ref in ("origin/main", "main"):
        result = subprocess.run(["git", "diff", "--name-only", f"{ref}...HEAD"], cwd=root, capture_output=True)
        if result.returncode == 0:
            return bool(result.stdout)
    raise RuntimeError("Verify the OBS branch baseline and run project handoff checks.")


def evaluate(event, payload, root, role):
    if not isinstance(payload, dict) or payload.get("hook_event_name") != event:
        raise ValueError("Unexpected OBS hook event.")
    location = payload.get("cwd")
    if not isinstance(location, str) or not Path(location).is_absolute():
        raise ValueError("OBS hook requires an absolute working directory.")
    cwd = Path(location).resolve(strict=True)
    cwd.relative_to(root)
    if not cwd.is_dir():
        raise ValueError("OBS hook working directory is not a directory.")
    if event in {"PreToolUse", "PostToolUse"}:
        tool_input = payload.get("tool_input")
        if payload.get("tool_name") != "apply_patch" or not isinstance(tool_input, dict):
            raise ValueError("Expected an apply_patch request.")
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("Expected a patch command.")
    if event == "PreToolUse":
        issue = ownership_issue(root, cwd, command, role)
        if issue:
            return blocked(event, issue)
    if event == "PostToolUse":
        issue = python_lint_issue(root, cwd, command)
        if issue:
            return blocked(event, issue)
    if event in COMPLETION_EVENTS:
        continued = payload.get("stop_hook_active", False)
        if not isinstance(continued, bool):
            raise ValueError("Invalid OBS completion status.")
        if has_local_changes(root):
            issue = completion_issue(root)
            if issue:
                return blocked(event, issue, continued)
    return None


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in EVENTS:
        sys.exit("Invalid OBS hook registration.")
    event = sys.argv[1]
    root = Path(__file__).resolve().parents[2]
    payload = None
    try:
        payload = json.load(sys.stdin)
        if Path(sys.prefix).resolve() != (root / ".venv").resolve():
            raise ValueError("OBS hook must run in this checkout's .venv.")
        result = evaluate(event, payload, root, os.environ.get("OBS_HOOK_ROLE"))
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        continued = isinstance(payload, dict) and payload.get("stop_hook_active") is True
        result = blocked(
            event, "OBS could not verify this hook request. Check the request and project environment.", continued,
        )
    if result:
        print(json.dumps(result))
