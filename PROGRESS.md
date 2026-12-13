# Codex Harness / rust-tsume Phase 6 progress

Updated: 2026-12-13 (JST)

## Status
- Phase 1/2: complete. 42/42 harness tests pass; real scratch E2E passed (review → regression → commit).
- Harness git: initialized; baseline commit `2b353ad5730b6edac8efc04b996792aa68bbd8d3` includes source, tests, configs, SKILL/README, audit, baseline, and this progress file. `.gitignore` excludes logs/runs/cache/credentials.
- Baseline verification after commit: 42/42 OK (45.642s), py_compile OK, working tree clean.
- P0/P1 check: artifact identity, cumulative budget, and stop-control P0/P1 items are fixed/verified by the suite; no P0/P1 blocker found. P2 residuals documented in `PHASE1_AUDIT.md`.
- Phase 6 issue selected: **#219** (`[Bug] 成・不成だけが違う二つの1手詰を余詰と分類する（T18）`). Not assigned, no open PR/head branch found; reproduction commit `3f343c5a015601eeaf29fe5442740134a56a079b`. Prefer low-impact check/evaluation bug; no proof-contract change expected.
- Harness run: pending/see below.
- Phase 6 run started: harness background session `proc_05a7ae6bb085`, log `/Users/ataka/.hermes/cache/scratch/phase6/run219.log`, profile `/Users/ataka/.hermes/cache/scratch/phase6/profile-issue219.json`, task/acceptance in the same directory. Model resolved by the harness: `gpt-6.2-sol` (current settings; no change).
- #219 result: **no longer reproduces at base `17ade61`**; `--check` returned `CompleteWithNotes`, `defects: none`, only `4c1c`. Codex stopped per the no-reproduction instruction; no diff/commit/PR. Next issue: **#209** (bench_one PV witness vs redundant line presentation), unassigned, no open PR/head branch found.
- #209 run started: harness background session `proc_336a0e744a44`, log `/Users/ataka/.hermes/cache/scratch/phase6/run209.log`, profile `/Users/ataka/.hermes/cache/scratch/phase6/profile-issue209.json`, task/acceptance in the same directory. Model resolved by the harness: `gpt-6.2-sol` (current settings; no change).
- #209 first run (`20261213T101122Z-b95a0647`): reproduced the 11-move witness as bare `PV`; Codex stopped for a spec decision because the glossary defines PV as filtered and the issue's "redundant as PV" proposal conflicted. No diff/commit/PR. Hermes decision: keep glossary definitions; add explicit `WITNESS_PV` / `REDUNDANT_PV` and `PRESENTATION_PV` only if defined (else undetermined); no silent substitution. Rerun started as session `proc_1bf67e8ee810`, log `run209-r2.log`.

## Active run
- Run dir: (fill from harness output)
- Branch/worktree: (fill)
- Base SHA: (fill)
- Codex thread: (fill)
- Commit/PR: (fill)

## Decisions / constraints
- Model/provider/reasoning: current settings unchanged; no ID hardcoding, autofallback, API billing switch.
- No merge, force push, main push, sandbox bypass, budget relaxation, test deletion/relaxation.
- Draft PR only; do not merge.
- If proof/contract regression, Unknown misclassification, or completeness regression appears: stop that fix and report; do not change definitions to pass tests.
- If verification material is missing: report unverified, not success.
- If model unavailable: record and stop that model-dependent step; continue unaffected work.

## Resume procedure
1. Read this file and the latest run `run.json` (structured), not raw logs.
2. Check `git status`, harness run status, and whether the run is resumable.
3. Continue only from the recorded phase/thread/worktree; do not repeat completed verification.
4. Update this file after each checkpoint (status, decisions, remaining, paths).

## Remaining
- Phase 6: implement #219, fast gates, independent review, regression/full gates, Draft PR.
- Phase 4: token analysis/optimization + before/after.
- Phase 5: remaining anomaly tests (parallel contention, PR interruption, base race, real prompt-injection red-team).
- Phase 3 residual: profile separation/fix-loop coverage if it affects Phase 6 QA.
- Phase 7: full SKILL rewrite.
