# Project instructions

Read `CLAUDE.md` for this project's conventions, checks and release rules. Use the current provider and independent-review rules in `~/AGENTS.md` for model selection and worker launches. Follow the owner approval requirements for external effects, releases and use of workers.

The pre-edit ownership, lint and completion checks apply in Codex. Before editing, verify the assigned paths against the project ownership table. Review roles are read-only. Run `python -m ruff check <changed-python-file>` after an edit. Before handoff, run `python -m ruff check .`, `python -m mypy src function_app.py --ignore-missing-imports`, and `python -m pytest tests/unit tests/integration -q` from this checkout. Record each result. The legacy teammate hooks do not enforce this in Codex.
