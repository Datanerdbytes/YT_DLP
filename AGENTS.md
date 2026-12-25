# Repository Workflow

## Git and Pull Requests
- Never commit or push directly to `main`.
- Create a feature branch for every change (`feat/<slug>`, `fix/<slug>`, `chore/<slug>`, `docs/<slug>`).
- Push the branch and open a pull request with `gh pr create` instead of pushing to `main`.
- Keep changes scoped to the task; use Conventional Commits.

## Environment and Checks
- Use `.venv/bin/python` for running tests and scripts (`run.sh` manages `.venv`).
- Before opening a PR, run:
  - `ruff check .`
  - `shellcheck run.sh` (when touching shell scripts)
  - `.venv/bin/python scripts/check_inline_js.py` (when touching `web_downloader.py`)
  - `.venv/bin/python -m unittest test_web_downloader.py`
