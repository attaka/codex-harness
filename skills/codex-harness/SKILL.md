---
name: codex-harness
description: Use the local Codex harness to run explicitly requested gated implementation, read-only audits, per-phase model selection, or Codex token, credit, currency and subscription-quota analysis. Use when the user asks to use codex-harness, route a coding task through it, or account for its usage.
---

# Codex Harness

Use the shell to invoke the local executable at `~/codex-harness/codex-harness`. Set `repo` to the repository the user requested. Resolve ambiguity before invoking a write-capable run. Keep task prompts and acceptance criteria short and refer to files by path.

- Model preflight only. Run `~/codex-harness/codex-harness validate --profile ~/codex-harness/configs/profiles/adaptive.json --repo "$repo"`. The current app conversation keeps its model.
- Gated implementation. Use `run --profile ~/codex-harness/configs/profiles/adaptive.json --repo "$repo" --no-commit --task-file "$task" --acceptance-file "$acceptance" --test-cmd "$test_cmd"`. Supply the repository's actual test command. Report the worktree path from the summary so the user can inspect the result.
- Read-only audit. Use `audit --profile ~/codex-harness/configs/profiles/adaptive.json --repo "$repo" --out "$new_output_dir" --task-file "$task"`. Use audit when repository editing is outside scope. Inspect `audit-summary.json` and the final answer in `codex-audit.jsonl`.
- Usage accounting. Use `accounting "$rollout_jsonl"` and add `--rates "$rates"` and `--usd-jpy "$fx"` when dated rates and an exchange-rate assumption are available. Treat the 5-hour and weekly changes as shared account observations. Read summarized results and quote relevant evidence paths. Keep entire rollout logs out of the app context.

Use `--model`, `--effort`, `--review-model` and `--review-effort` on implementation or validation only when the user requests overrides. Use `--model` and `--effort` for an audit. On unavailable models, missing permissions, or a budget stop, report the reason instead of launching another agent automatically. Use the run summary's machine status to determine success. The same CLI is available to other agents with shell access. For details see `~/codex-harness/docs/HARNESS_DESIGN.md`.
