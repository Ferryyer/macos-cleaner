# AGENTS.md

## Overview

`macos-cleaner` is a zero-dependency Python 3.9+ standard-library toolkit (`scripts/*.py`) and Agent Skill (`SKILL.md` + `references/*.md`) for read-only macOS disk auditing, APFS copy-on-write (`clonefile`) physical-release accounting, and mechanically gated cleanup planning (`scripts/check_gate_plan.py`).

## Verification Commands

- **Run unit & gate-checker probe tests (`unittest`)**: `python3 -m unittest discover -s tests -v`
- **Run test suite with `pytest`**: `uv run --with pytest pytest -v`
- **Validate Agent Skill discovery**: `npx skills add . --list`

## Hard Invariants (Never Violate)

- **Observation before mutation**: Never delete files, stop services, run `prune`-family commands (`docker * prune`, `uv cache prune`, `npm cache clean`), or create state files during Phase 1 read-only diagnosis.
- **Mechanical Phase 2 gate**: Every proposed cleanup plan must pass `scripts/check_gate_plan.py --table <gate-table.md> --plan <plan.md>` with verbatim governing-rule quotes against `SKILL.md` and `references/*.md` (never edit verbatim rules in `SKILL.md` or `references/` without running the full probe test suite).
- **APFS physical-release honesty**: Never equate nominal `du` totals on APFS clones (`cp -c`), hard links, local snapshots, or sparse VM images with guaranteed `df` physical space release.
- **Privacy**: Never commit machine-specific paths, hostnames, credentials, or user scan outputs.
