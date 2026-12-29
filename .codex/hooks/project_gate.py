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


def patch_paths(root, cwd, command):
    paths = []
    for filename in PATCH_PATH.findall(command):
        paths.append((cwd / filename).resolve().relative_to(root).as_posix())
    return paths


def ownership_issue(root, cwd, command, role):
    if not role:
        return None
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
        return "Verify lint manually for the patch paths outside this checkout."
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


def evaluate(payload, root, role):
    event = payload.get("hook_event_name")
    cwd = Path(payload.get("cwd", root)).resolve()
    command = (payload.get("tool_input") or {}).get("command") or ""
    if event == "PreToolUse":
        issue = ownership_issue(root, cwd, command, role)
        if issue:
            return {"hookSpecificOutput": {
                "hookEventName": event, "permissionDecision": "deny", "permissionDecisionReason": issue,
            }}
    if event == "PostToolUse":
        issue = python_lint_issue(root, cwd, command)
        if issue:
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": issue}}
    if event in {"Stop", "SubagentStop"} and not payload.get("stop_hook_active"):
        if has_local_changes(root):
            issue = completion_issue(root)
            if issue:
                return {"decision": "block", "reason": issue}
    return None


if __name__ == "__main__":
    try:
        result = evaluate(
            json.load(sys.stdin), Path(__file__).resolve().parents[2], os.environ.get("OBS_HOOK_ROLE"),
        )
        if result:
            print(json.dumps(result))
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
        print(json.dumps({"systemMessage": str(error)}))
