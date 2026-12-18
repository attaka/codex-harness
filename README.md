# codex-harness

Codex CLI を使った汎用のコーディングタスクハーネス。実装・テスト・独立レビュー・再試行・PR 作成（draft のみ）をひとつの流れで実行し、Codex の自己申告ではなく機械的検証で合否を決める。

```
task + acceptance criteria
        |
        v
worktree (base SHA から作成) --> codex exec --json (impl, new session)
        |
        +--> tests.cmd --> regression/perf (optional)
        |          | fail
        |          v
        |       feedback -> next attempt (max_attempts)
        v
independent review (new session, read-only, output schema)
        | reject -> feedback -> next attempt
        | approve -> commit -> push (no force) -> gh pr create --draft
```

## ファイル

```
codex-harness                     # 実行スクリプト（Python 3.9+, stdlib only）
configs/default.json              # 汎用デフォルト
configs/profiles/rust-tsume.json  # rust-tsume 固有の repo/base/test/PR 設定
tests/stub_codex.py               # 異常系再現用の fake codex
tests/test_harness.py             # 15 テスト（unittest）
SKILL.md                          # Hermes/skills 向けの使い方
```

## 要件

- Codex CLI 0.172+、ChatGPT ログイン（`codex login status`）
- Git、PR 作成時のみ `gh`（GitHub 認証）
- Python 3.9+（追加パッケージ不要）

API キー認証では既定で実行しない（`auth.allow_api_billing_explicit` を明示 true にした場合のみ許可）。自動ログインや API 課金への自動切替はしない。

## 使い方

```bash
cd /Users/ataka/codex-harness

./codex-harness doctor --profile configs/profiles/rust-tsume.json
./codex-harness validate --profile configs/profiles/rust-tsume.json

./codex-harness run \
  --profile configs/profiles/rust-tsume.json \
  --task-file /path/to/task.md \
  --acceptance-file /path/to/acceptance.md \
  --task-id my-task \
  --out /path/to/run-dir          # 省略時は runs_root/<timestamp>-<uuid>

# Issue 取得（gh issue view --json title,body）
./codex-harness run --profile <profile> --issue 123 --task-id my-task

./codex-harness resume --run-dir /path/to/run-dir --message "追加の修正"
./codex-harness report --run-dir /path/to/run-dir
./codex-harness list
```

`run` は worktree を作り、実装 → テスト → レビュー →（必要なら修正/再レビュー）→ 回帰/perf → commit → push → draft PR の順で進める。`--no-pr` で PR だけ止められる。`--dry-run` は preflight（auth/カタログ/モデル解決/base branch）だけ実行する。

終了コード:

| code | 意味 |
|---:|---|
| 0 | 成功（PR 作成成功または PR 無効） |
| 2 | ゲート失敗（テスト失敗、レビュー拒否、レビュー不正、差分なし、タイムアウト、commit/regression/perf 失敗） |
| 3 | キャンセル（SIGINT/SIGTERM） |
| 4 | 事前検証/認証/モデル設定/内部に近い設定エラー |
| 5 | 試行・時間・トークン予算の超過（レート制限の再試行枯渇を含む） |
| 6 | コードは成功だが PR 作成/プッシュに失敗 |

## 設定の要点

プロファイルは `configs/default.json` にマージされる。主なキー:

- `repo`, `runs_root`, `codex_bin`
- `auth.require_chatgpt` / `auth.allow_api_billing_explicit`
- `model.preferred`（null ならカタログから自動選択）/ `require_visible` / `require_api_support`
- `run.max_attempts`, `attempt_timeout_seconds`, `max_total_seconds`, `max_total_tokens`, `review_retries`
- `git.base_branch`, `branch_prefix`, `commit_message`（`{task_slug}`, `{run_id}`）
- `tests.cmd`（list または bash -lc 用の string）, `timeout_seconds`, `optional`, `regression_cmd`, `perf_cmd`, `perf_blocks`
- `review.enabled`, `review.model`, `timeout_seconds`, `require_approve`, `blocking_severities`
- `pr.enabled`, `draft`, `title`, `body_extra`

モデルは `codex debug models` のカタログから、`visibility=list` かつ `supported_in_api=true` かつ description に coding を含む候補を選び、context_window → priority → slug で決める。ID のハードコードはない。`model.preferred` を渡してもカタログ検証を行う。

## 再開と並列

- `resume` は run.json の最新 **実装** thread_id と worktree を再利用し、`codex exec resume <thread_id> -m <same model>` で継続する。レビュー thread は使わない。残り試行がなければエラー。
- `batch --jobs jobs.json --parallel N` はジョブごとに別 worktree/ブランチ/run を作る。jobs は `[{"id":"a","task":"..."}, {"id":"b","task_file":"..."}]`。1 件失敗でも他は完了し、全体は非 0。Ctrl-C で全子プロセスを停止する。
- タイムアウトはプロセスグループごと kill。キャンセル時は `run.json` の status が `cancelled` になる。

## 品質ゲート

1. テスト: `tests.cmd` の終了コード 0 かつタイムアウトなし（`optional=true` なら skip）。
2. 差分: base に対する staged diff が空でないこと。
3. レビュー: 別セッション・read-only・`--output-schema` 付き。`verdict=approve` かつ `blocking_severities` の findings がないこと。スキーマ不正は `review_invalid` で停止（実装にフィードバックしない）。
4. 回帰/perf: `regression_cmd` はゲート、`perf_cmd` は既定で非ゲート（`perf_blocks=true` でゲート）。
5. PR: draft のみ。merge/force push/sandbox 解除はコード上にない。

## テストと実測

```bash
python3 -m unittest discover -s tests -v
```

18 テストが成功（成功、モデル非対応、レート制限の再試行/枯渇、タイムアウト、差分なし、テスト失敗からの修正、レビュー拒否からの修正、レビュー不正の再試行、再開（thread/model 再利用）、API キー認証の拒否、Issue 取得、タスクファイル、PR 作成（draft、merge/force なし）、PR プッシュ失敗時に PR を作らない、バッチ直列/並列、dry-run での非実行）。Codex はスタブで再現し、トークンを使わない。

実 Codex でのスモーク（scratch リポジトリ、`gpt-6.1-sol`、1 attempt）:

- 所要 37.1 秒、usage 入力 187,364（キャッシュ 124,160）/ 出力 612 / 推論 57
- テスト pass、独立レビュー approve（0 findings）、commit `b1918f1`、diff は `calc.py` の 2 行
- PR は `pr.enabled=false` のため skipped
- run: `runs/20261213T071016Z-16a8bc65`

実測 1 回目はレビュースキーマの `required` 不足（`file` 未要求）で `review_invalid` になった。スキーマを全フィールド required に修正し、再実行で成功している。

rust-tsume のフル `cargo test --release` は komagomari 監査テストを含み長時間のため、このハーネスの実測には使っていない。`run --dry-run` でプロファイルの配線（repo/base/モデル/予算）を確認できる。PR はスタブで検証済みで、実 GitHub への PR 作成は行っていない。

## rust-tsume

`configs/profiles/rust-tsume.json`:

- repo: `/Users/ataka/rust-tsume/rust-tsume`, base: `main`
- test: `cargo test --release`（timeout 5400 秒）
- max attempts 3, total 10800 秒
- review 有効、PR draft 有効

フルテストは長時間なので、反復は `--test-cmd "cargo test --release --lib"` などで絞る。ハーネスは自動 fetch しないため、base が古い場合は事前に `git fetch` する。現在の作業ツリーが dirty でも、base SHA から新しい worktree を作るので既存ブランチは変更しない（base に未コミット変更は含まれない）。

## トラブルシューティング

- `model_not_in_catalog` / `model_not_usable`: `codex debug models` でカタログを確認。`model.preferred` を外すか、存在する slug を明示。
- `auth_chatgpt_required`: `codex login` で ChatGPT ログイン。API キーは既定で使わない。
- `review_invalid`: レビュー出力がスキーマに合っていない。`codex-review-*.jsonl` と `prompts/review-*.txt` を確認。スキーマは全フィールド required なので、reviewer に file/suggestion も埋めさせる。
- `tests_missing`: `tests.cmd` が空。`tests.optional=true` で明示的にスキップするか、テストを設定。
- `no_attempts_left`: 再開ではなく新しい run（新しいブランチ/worktree）で開始。

## 制約

- 自動 fetch/tag/リリースはしない。base はローカルに存在する必要がある。
- バッチの並列はテスト済みだが、大量の同時 Codex 実行時のレート制限はプロファイル側の `max_attempts`/リトライで吸収する前提。
- 実 GitHub への PR 作成と rust-tsume フルテストは未実測（スタブと dry-run で確認）。
- run ディレクトリにはタスク本文・diff・ログが残る。共有/バックアップ対象に含める場合は権限に注意。不要になった worktree/run は手動で削除する（`git worktree remove <path>`、run ディレクトリは rm）。

## Codex アプリ、モデル切替、利用量集計

[ハーネスの設計と使い方](docs/HARNESS_DESIGN.md) に、アプリ用スキル、適応型プロファイル、読み取り専用監査、トークン・金額・サブスクリプション枠の集計手順を掲載しています。
