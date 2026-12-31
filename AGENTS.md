# Agent Guide (`AGENTS.md`)

Concise guide for coding agents working on `agentic-pipeline`.

## Repository Layout & Boundaries

Keep concerns strictly separated:

- `pipeline/` — Core stdlib-only orchestration CLI (`agentic-pipeline`): SQLite WAL registry, ownership/leases, workflow step gates, Step 4 parallel groups, review packets, verification, usage metering, offline HTML dashboard, and local loopback analytics server (`server.py`, `web_ui.py`). Packaged into `pipeline.zip` by `installer.py`.
- `model-router-cli/` — Standalone routing & auto-compaction advisor CLI (`./model-router-cli/model-router`), distilled model research catalog (`model_catalog.py` from `models-2026-12-31.md`), T3 provider scanner (`route_advisor.py`), private global config & OpenCode custom endpoints (`route_config.py`), and colorized terminal formatter (`routing_format.py`).
  - **Do not mix** model-recommendation or endpoint-management logic into `pipeline/`. The only coupling from `pipeline/` to global routing is the read-only loader (`routing.global_routes()` and `routing.global_compaction()`) reading `~/.config/agentic-pipeline/routing.json`.
- `skill/` — T3 Codex skill docs (`SKILL.md`, `workflow.md`, `roles.md`, `recovery.md`) bundled into releases by `installer.py`.
- `examples/` — Sample `--routes-file` JSON (`routes.device.json`).
- `installer.py` / `install.sh` — Atomic versioned macOS installer, release switcher, rollback guard, and `local.agentic-pipeline.dashboard` LaunchAgent manager.
- `tests/` — Standard-library `unittest` suite.

## Non-Negotiable Invariants

1. **Python 3.11+ stdlib only.** Never add third-party packages. Keep code compatible with `python3 -I -B -S` (the installed launcher runs in isolated mode without `site`).
2. **Keep `installer.MODULES` synchronized with `pipeline/*.py`.** `tests/test_installer.py` asserts that `pipeline.zip` contains every `.py` file under `pipeline/`. Whenever you add, rename, or delete a module in `pipeline/`, update `MODULES` in `installer.py`.
3. **Privacy redaction trap (`pipeline/privacy.py`).** `_SECRET` redacts *any* JSON key containing `token`, `secret`, `password`, `api_key`, `authorization`, `credential`, etc., unless explicitly allowlisted in `_METRICS`.
   - Never introduce new JSON output keys containing the substring `token` (e.g., use `target`, `hard`, `priceCliff`, `compact_target`) unless intentionally allowlisted.
   - Never store API keys or credentials in config files; custom endpoints must reference `{env:VAR_NAME}`.
4. **Private config safety.** `~/.config/agentic-pipeline/routing.json`, `dashboard.json`, and `~/.config/opencode/opencode.json` must be written atomically (`tempfile.mkstemp` + `os.chmod(0o600)` + `os.replace`), refusing symlinks and rejecting files readable by group/others (`mode & 0o077`).
5. **No implicit host calls or T3 mutation.**
   - Never modify `~/.t3/userdata/settings.json` or probe undocumented local host services.
   - `pipeline/cli.py` and `model-router-cli/` must never silently trigger live host calls during unit tests. Keep tests hermetic using tempdirs for `--home`, `--config`, `--t3-settings`, and `--opencode-config`, and unset `T3_ACP_MCP_*` when testing standalone terminal behavior.
6. **Route immutability & reviewer independence.**
   - `new` freezes resolved routes into `routing_v1`; later edits to `routing.json` only affect future tasks.
   - Eval and `--benchmark` tasks lock built-in defaults and reject route overrides.
   - Reviewer fallbacks must never reuse any author (`WRITERS` + `parent`) model, even across providers.
7. **Read-only WAL snapshots & LaunchAgent locking.**
   - `guidance.py` (`next`, `reconcile`, `execution`, `preview-group`) and `server.py` must remain strictly read-only against live SQLite WAL files.
   - `serve` releases the installer's shared home `flock` via `before_serve` so `./install.sh update` and `uninstall` never block on a running dashboard.

## Useful Commands

```bash
# Fast targeted tests
python3 -B -m unittest tests.test_routing_cli tests.test_guidance tests.test_routing

# Full test suite
python3 -B -m unittest discover

# Whitespace & patch hygiene
git diff --check && git diff --cached --check

# Update and smoke-check local installation (also restarts the dashboard LaunchAgent)
./install.sh update && ./install.sh check

# Test standalone model-router CLI outside a T3 agent session
env -u T3_ACP_MCP_NODE ./model-router-cli/model-router scan
./model-router-cli/model-router compact show
```

## Editing Notes

- Keep f-strings compatible with Python 3.11 (avoid backslashes inside `{...}` expressions).
- When updating `model-router-cli/model_catalog.py`, cite facts from `model-router-cli/models-2026-12-31.md` rather than inventing scores or limits.
- When changing `pipeline/` or `skill/`, run `./install.sh update && ./install.sh check` if you are validating against the installed `~/.local/bin/agentic-pipeline` binary.
