# CLAUDE.md

Project instructions for Claude Code. **Read `AGENTS.md` first** - it has the full
context, architecture, control model, config schema, and handoff notes.

Quick facts:
- Python project. venv at `.venv` (`bleak`, `dbus-fast`, `PySide6`; `pytest` for tests).
- Run tests: `./.venv/bin/python -m pytest tests/`
- The daemon and GUI share `~/.config/watercooler/curve.json`. The daemon owns the single
  BLE connection; the GUI only edits the JSON, never touches Bluetooth.
- Live config/telemetry live under `~/.config/watercooler/` (curve.json, telemetry.csv,
  override), not in the repo.
- `install.sh` is persistent bash - keep it passing `shellcheck` and `shfmt` (see the
  global CLAUDE.md rule).
- Worktrees live at `~/Projects/watercooler/<tree>`; this checkout is
  `~/Projects/watercooler/watercooler`.
