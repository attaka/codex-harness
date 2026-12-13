---
name: codex-harness
description: "Use when running gated coding tasks through the Codex CLI: isolated Git worktrees, machine tests, independent review, bounded retries, resume, structured logs, and draft PRs without merge/force push."
---

# codex-harness

Codex CLI を使った汎用の、コーディングタスク実行ハーネス。Codex の自己申告ではなく、終了コード・JSON イベント・差分・テスト・独立レビューで合否を決める。

- 実装: `../codex-harness`（Python 3.9+、標準ライブラリのみ）
- 設定: `configs/default.json`, `configs/profiles/rust-tsume.json`
- テスト: `tests/`（Codex CLI をスタブして異常系含む 42 項目）
- 実測:  scratch リポジトリで real Codex により 1 attempt / 26.9 秒 / review approve / regression はレビュー承認後 / commit 成功（run `20261213T082951Z-33c221d7`, commit `b302baaa`）

既存の Codex Skill（`codex`）が示す `codex exec` / `resume` / sandbox / worktree の使い方は CLI 側に委譲する。ハーネスは実行制御・ゲート・ログ・再開を実装し、CLI や認証を再実装しない。

## 前提

- Codex CLI 0.172+（`codex exec --json` と `codex debug models` が使えること）
- ChatGPT ログイン（`codex login status` が `Logged in using ChatGPT`）。API キーへの自動切り替えはしない
- Git リポジトリ。PR を作る場合のみ `gh` と GitHub 認証
- Python 3.9+（PyYAML などの追加依存なし）

認証モードが API キーで、`auth.allow_api_billing_explicit` が false なら実行しない。明示的に true にした場合も自動ログインはしない。

## クイックスタート

```bash
cd /Users/ataka/codex-harness

# 認証・モデルカタログ・git/gh・プロファイルの確認
./codex-harness doctor --profile configs/profiles/rust-tsume.json

# 実行せずにモデル解決と計画だけ確認
./codex-harness validate --profile configs/profiles/rust-tsume.json

# 1 タスク（worktree 作成 → 実装 → テスト → 独立レビュー → 必要なら修正 → 確定）
./codex-harness run \
  --profile configs/profiles/rust-tsume.json \
  --task-file /path/to/task.md \
  --task-id my-task

# GitHub Issue を取得してタスクにする（gh 認証が必要）
./codex-harness run \
  --profile configs/profiles/rust-tsume.json \
  --issue 123 \
  --task-id my-task

# 中断/失敗した実装セッションを再開（保存済みの thread_id と worktree を再利用）
./codex-harness resume --run-dir /path/to/runs/<run_id> --message "追加の修正"

# 複数タスクを並列実行（jobs は JSON 配列）
./codex-harness batch --profile configs/profiles/rust-tsume.json \
  --jobs jobs.json --parallel 2 --out /path/to/batch

./codex-harness list
./codex-harness report --run-dir /path/to/runs/<run_id>
```

`run` の終了コード: 0=成功, 2=ゲート失敗（テスト/レビュー/差分なし/タイムアウト）, 3=キャンセル, 4=事前検証/認証/モデル設定, 5=試行・時間・トークン予算, 6=PR 作成失敗（コードは成功）, 7=内部エラー。

## パイプラインと品質ゲート

1. **Issue/仕様正本の取得** — `--task-file` または `--task-text`。受入条件は `--acceptance-file` / `--acceptance-text`（任意だが、レビューの判断基準になる）。
2. **タスク分解と受入条件** — ハーネスは分解を自動化しない。タスク側に受入条件を書く。Codex には最小変更を要求し、commit/push/PR を禁止する。
3. **実装委任** — `codex exec --json -m <resolved> -s workspace-write` を worktree で実行。JSONL を保存し、`thread.started` の session id を記録。
4. **機械的テスト** — `tests.cmd` を worktree で実行。終了コードとタイムアウトだけで判定。出力は `tests-attempt-N.log`。
5. **独立レビュー** — 実装とは別の新規 Codex セッションを `read-only` sandbox で実行。実装の会話履歴は渡さず、task/受入条件/テスト結果と staged diff（`git diff --cached <base_sha>`）だけを渡す。`--output-schema` で verdict/findings の JSON を強制。
6. **REJECT 時の修正と再審査** — findings を次の attempt の feedback として渡し、実装は新規セッション（resume 時のみ保存セッションを継続）。最大 `run.max_attempts` 回。
7. **回帰試験・性能評価（レビュー承認後）** — 独立レビューが approve してから `tests.regression_cmd`（ゲート）と `tests.perf_cmd`（既定は非ゲート、`perf_blocks=true` でゲート）を実行。失敗したら実装修正→再レビュー。所要時間と終了コードを記録。
8. **PR 作成と承認待ち** — 成功時に commit し、`git push -u origin <branch>`（force なし）、`gh pr create --draft`。merge はしない。`pr.enabled=false` なら push/PR しない。

ゲート: テスト必須（`tests.optional=true` でない場合）、レビュー approve（blocking findings がないこと）、差分が空でないこと。レビュー出力がスキーマ不正なら `review_invalid` で停止し、実装にフィードバックしない（不正レビューで通さない）。レビュー中に成果物が変わった場合は承認済みの変更ではないため、高速テストを再実行し、通ればレビューを再実行する（再レビューでも拒否/変更なら修正ループへ）。回帰/性能はレビュー承認後に実行し、失敗したら再レビュー前に修正する。

## モデルと予算

- モデル ID はハーネスにハードコードしない。`codex debug models` のカタログから、`visibility=list` かつ `supported_in_api=true` かつ description に coding を含む候補を選び、context_window → priority → slug の順で決定する。`model.preferred` を明示した場合はカタログに存在し条件を満たすか検証する（存在しなければ停止）。
- レビューモデルは `review.model`（null なら実装と同じ）。
- 予算: `run.max_attempts`（実装試行）、`attempt_timeout_seconds`、`max_total_seconds`、`max_total_tokens`（null 可）。レート制限はリトライ対象、モデル非対応/認証/sandbox 拒否は非リトライで停止。試行超過は `budget_exhausted`。
- 記録: 入力/キャッシュ/出力/推論トークン、所要時間、attempt 数、session id、差分、テスト/レビュー結果、PR URL を `run.json` と `events.jsonl` に残す。

## 実行制御

- 実装は `--sandbox workspace-write`、レビューは `--sandbox read-only`。sandbox 解除（`danger-full-access` / bypass）は使わない。
- タイムアウトはプロセスグループごと kill。SIGINT/SIGTERM でキャンセルし、ログと `run.json` を残す（終了コード 3）。
- 再開: 最新の **実装** thread_id と同じ worktree で `codex exec resume <thread_id> -m <same model>` を実行。レビュー thread は再開に使わない。残り試行がなければ開始しない。
- 並列: `batch` はジョブごとに別 worktree/別ブランチ/別 run で実行し、`--parallel` で同時数を制限。1 件の失敗は他を止めず、全体は非 0 で終了する。Ctrl-C で全子プロセスを停止。
- ブランチ: `<branch_prefix><task_slug>-<run_id 8 文字>`。base はプロファイルの base branch の SHA に固定。

## ログと成果物

run ディレクトリ（既定 `~/codex-harness/runs/<run_id>`）:

- `events.jsonl` — 構造化イベント（preflight, codex.started/finished, tests/review/regression/perf, commit, pr, run.finished）
- `run.json` — 状態・設定・attempts・usage・thread ids・PR・diff の要約
- `codex-impl-N.jsonl` / `codex-review-N-M.jsonl` — Codex の生 JSONL（stdout）
- `prompts/` — 実際に出したプロンプト（実装/レビュー）
- `tests-attempt-N.log`, `regression-attempt-N.log`, `perf-attempt-N.log` — 命令と出力、終了コード
- `diff.patch` — base に対する staged diff
- `codex-review-*.stderr` — スタブ/障害時の stderr

`report` と `list` で要約を確認できる。生 JSONL はデバッグ用に残し、events にはプロンプト本文を入れない（パスと長さのみ）。

## ハーネス自身のテスト

```bash
cd /Users/ataka/codex-harness
python3 -m unittest discover -s tests -v
```

`tests/stub_codex.py` が `codex` を代替し、成功/モデル非対応/レート制限/タイムアウト/変更なし/テスト失敗/レビュー拒否/レビュー不正/再開/PR/バッチ（直列・並列）を再現する。実 Codex での実測は scratch リポジトリで 1 attempt・26.9 秒・review approve・regression はレビュー承認後・commit 成功（run `20261213T082951Z-33c221d7`, commit `b302baaa`）。rust-tsume のフル `cargo test --release` は長時間（komagomari 監査を含むため）のため、このハーネスの実測には使っていない。プロファイルは `run --dry-run` で配線確認できる。

## 安全規則（ハーネスが守る）

- 無断マージ、force push、sandbox 解除をしない。PR は draft で作成し、承認は人間が行う。
- API 課金へ自動で切り替えない。ChatGPT 認証を要求する（明示 opt-in を除く）。
- 再試行は `max_attempts` と全体予算の範囲内。無限リトライなし。
- レビューは実装コンテキストと分離し、実装担当にレビュー結果だけを返す。
- `pr.enabled=true` でも push は新規ブランチの通常の push のみ。既存 PR があれば再利用する。

## rust-tsume プロファイル

`configs/profiles/rust-tsume.json` は repo/base/test だけをプロジェクト固有に持つ。テストは `cargo test --release`（timeout 5400 秒）、PR は draft 有効。フルテストは長時間なので、反復時は `--test-cmd "cargo test --release --lib"` のように絞る。現在の作業ツリーが dirty でも、ハーネスは base SHA から新しい worktree を作るため既存ブランチを書き換えないが、base が古い場合は fetch/更新を別途行うこと（ハーネスは自動 fetch しない）。