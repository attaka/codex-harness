# Harness baseline

- Date: 2026-12-13
- Scope: `/Users/ataka/codex-harness` generic harness (not rust-tsume project code)
- Test command: `python3 -m unittest discover -s tests`
- Result: **42/42 OK** (42.986s at last run)
- Compile check: `python3 -m py_compile codex-harness tests/test_harness.py tests/stub_codex.py` → OK
- Real Codex E2E: scratch run `20261213T082951Z-33c221d7`, 1 attempt, 26.923s, review approve → regression after review → commit `b302baaa3aa12eba0478589fae48ad7c2d59e54f`, tree `84778a7f6942a1412727ff63a9d2c5a635d7ce85` equal to staged tree.
- Safety/config: ChatGPT auth required; API billing auto-switch disabled; no model ID hardcoding/autofallback; workspace-write isolation is commit/diff isolation only, not a filesystem sandbox guarantee.
- P0/P1 check: artifact identity, cumulative budget, and stop-control P0/P1 items from `PHASE1_AUDIT.md` are fixed/verified by the 42-test suite. P2 residual risks are documented there (worktree external writes are not filesystem-sandboxed; prompt-injection model resistance is model-dependent).
- This commit is the baseline for Phase 6. Do not rewrite history; use new commits/new branches.