# Project instructions

Read `CLAUDE.md` for this project's conventions, checks and release rules. Use the current provider and independent-review rules in `~/AGENTS.md` for model selection and worker launches. Follow the owner approval requirements for external effects, releases and use of workers.

The pre-edit ownership, lint and completion checks apply in Codex. Before editing, verify the assigned paths against the project ownership table. Review roles are read-only.

The Codex hook candidate in `.codex/hooks.json` requires owner trust. Launch assigned workers with their approved `OBS_HOOK_ROLE` and the project Python environment on `PATH`. The pre-edit hook checks paths for structured patches, including moves. The post-edit hook checks edited Python files with Ruff. Shell commands and tools outside that matcher still require the same ownership rules and permissions.

On a changed branch, the Stop and SubagentStop hooks run `python -m ruff check .`, `python -m mypy src function_app.py --ignore-missing-imports`, and `python -m pytest tests/unit tests/integration -q -m "not integration"`. These commands cover local and mocked integration tests. Live Azure tests require separate approval. Run the checks manually when the hook has not been trusted, and record each result at handoff. CI still runs its own checks. Run `python3 -m unittest discover -s .codex/hooks` to test the candidate without trusting it.
