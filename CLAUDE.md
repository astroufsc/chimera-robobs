1. Package management:
    - ONLY use `uv`, NEVER use `pip` directly

2. Code style:
    - use `ruff` for formatting and linting according to the pre-commit configuration

3. Project structure:
    - this project follows the cookiecutter template from https://github.com/astroufsc/chimera-template and should maintain compatibility with future updates to that template. Use `cruft` to manage template updates.

4. Compatibility surfaces:
    - the algorithm ids/names stored in `blockpar.sched_algorithm` (0 HIG, 1 STD, 2 TIMED, 3 RECURRENT, 4 TIMESEQUENCE, 5 SKYFLAT) and the canonical snake_case input dialect (`scheduling_algorithm: recurrent`, `pre_actions`/`post_actions`, `slot_len`) must never change
    - legacy-dialect files are converted once with `scripts/migrate_legacy_config.py` (kept self-contained on purpose); see `docs/robobs-port-notes.md` and `docs/plans/deep-refactor.md`
    - keep the SPDX two-line header on every `.py` file
