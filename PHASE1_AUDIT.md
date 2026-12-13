# Codex汎用ハーネス Phase 1 独立監査 / Phase 2 修正記録

- 対象: `/Users/ataka/codex-harness`
- 実施日: 2026-12-13
- 方法: ソース/設定/テスト/SKILL の静的読解、スタブ Codex による動的再現、既存 38 テストの維持と新規 4 テスト追加
- 検証区分: スタブ検証（このセッション）、静的（コード/ログ）、実 Codex E2E（scratch で 1 回、gate-order プロファイル）
- テスト: `python3 -m unittest discover -s tests` → **42/42 OK**（既存 38 項目を維持し、4 項目を追加）

## 指摘一覧

### P0-1: レビュー中の成果物変更が承認・コミットに混入しうる

- 観点: テスト/レビュー/コミット対象の同一性、レビュー結果の誤受理
- 旧実装: レビュー後に `sig_after_perf`（回帰/性能の前署名）と比較する経路に依存。回帰/性能が未設定・失敗・別ステージの場合は、レビュー中に増えた変更を「レビュー済み」として扱える隙があった。
- 再現: レビューが `tampered.txt` を書いて approve、`tests.cmd` が `test ! -e tampered.txt` のプロファイル。旧フローでは再レビュー/テスト再実行なしで進む可能性。
- 修正: `run_review` の前に `sig_before_review` を取得し、レビュー後に `sig_after_review` を取得して比較。変更時は高速テストを再実行し、通過すれば同一 attempt で再レビュー、失敗なら `tests_failed`/コミットなし（`codex-harness:1752`, `1777-1818`）。
- 検証: `tests/test_harness.py:471` `test_artifact_change_after_review_reruns_tests_and_blocks_commit` → 42/42 に含まれる。
- 状態: 修正済み（スタブ検証）

### P0-2: 回帰/性能が独立レビューより前に実行されていた

- 観点: 品質ゲートの段階化（Phase 3）、レビュー承認後の全体回帰
- 旧実装: execute ループで `run_regression`/`run_perf` をレビュー前に実行し、レビュー承認後に追加の全体回帰を保証していなかった。レビュー承認後のゲート順序が仕様と逆。
- 再現: `regression_cmd=false` / `review=approve`。旧フローはレビュー前に回帰を走らせ、承認後の再実行を保証しない。
- 修正: レビュー approve 後に回帰/性能を実行。回帰/性能の失敗はフィードバックして実装修正→再レビュー。成功時のみ `success`/PR へ（`codex-harness:1820-1888`）。
- 検証: `tests/test_harness.py:384` `test_regression_runs_after_review_approval`（イベント順で review.finished approve < regression.command.started）、`tests/test_harness.py:416` `test_regression_failure_after_review_triggers_rereview`（2回レビュー後に `regression_failed`/コミットなし）。
- 状態: 修正済み（スタブ検証）

### P1-1: レビュー後の成果物変更で高速テストを再実行していなかった

- 観点: レビュー後に変更が発生した場合の品質ゲート無効化と再検証
- 旧実装: 再レビューは行うが、変更後の成果物で `tests.cmd` を再実行しない経路があった。
- 再現: `approve_tamper` でレビュー後に `tampered.txt` 追加、テストが `tampered.txt` の存在で失敗するプロファイル。旧フローはテスト再実行なしで再レビュー/コミットに進みうる。
- 修正: レビュー後の差分検出時に `run_tests` を再実行。失敗なら `tests_failed`/コミットなし、通過なら再レビュー（`codex-harness:1784-1818`）。
- 検証: `tests/test_harness.py:471`、および `tests/test_harness.py:450` `test_artifact_change_after_review_is_rereviewed_and_committed`（変更がテストを通る場合は再レビュー後にコミット、tree hash 一致）。
- 状態: 修正済み（スタブ検証）

### P1-2: resume の worktree ブランチ不一致の回帰テストがない

- 観点: resume 時の状態整合性
- 旧実装: `validate_resume` は worktree のブランチ/共通 git dir/base 祖先/HEAD を検証していたが、回帰テストがなかった。
- 再現: 保存済み run の worktree ブランチを `mismatched-branch` に変更して `resume` → `resume_context_mismatch` で停止すべき。
- 修正: テスト追加（`tests/test_harness.py:876`）。実装は既存の `validate_resume`（`codex-harness:905-1027`）で、exit 4 と run.json の reason/details を確認。
- 状態: テスト追加済み（スタブ検証）

### P2-1: worktree 外部書き込みは commit/diff から除外されるが、sandbox 保証ではない

- 観点: worktree 間の隔離、プロセス/成果物の安全性
- 挙動: 実装は workspace-write のため、Codex が worktree 外に書ける。ハーネスの commit/diff は worktree の staged 内容のみなので、外部ファイルはコミットされない（`test_worktree_escape_is_not_committed`）。
- 再現: スタブ `escape` が `../escaped.txt` を作成。コミットファイルは `impl.txt` のみ、`escaped.txt` は worktree 親に存在。
- 残存リスク: これは「コミット対象の隔離」であり、workspace-write のサンドボックス保証ではない。強隔離には harness 外の sandbox/permission policy が必要。ドキュメントに明記。
- 状態: テスト追加済み（スタブ検証）、残存リスクとして明記

### P2-2: プロンプトインジェクションのモデル耐性はハーネスの単独保証ではない

- 観点: プロンプトインジェクション耐性
- 挙動: レビューは別セッション/read-only で、task/diff を含む。ハーネスはレビュー出力を JSON schema で検証し、blocking findings を扱うが、モデルがインジェクションに誘導されて誤承認する可能性はモデル/運用側のリスク。
- 残存: 実モデルでの red-team テストと、信頼できない diff の扱い（レビュー用プロンプトの分離、必要なら差分の要約/サニタイズ）を将来課題とする。現時点のスタブ検証はハーネス側のゲート/JSON 検証のみ。
- 状態: 制約として明記（追加テストは実モデル red-team が必要）

### P3-1: SKILL/README のテスト数とパイプライン順が古い

- 観点: Skill からの適切な利用
- 旧: 18 項目、回帰/性能の位置がレビュー前と読める記述。
- 修正: 42 項目、レビュー承認後の回帰/性能、レビュー後の差分→テスト再実行→再レビューを SKILL.md（リポジトリと `~/.hermes/skills/...`）に反映。
- 検証: テキスト更新（テスト 42/42 と一致）。
- 状態: 修正済み

### P3-2: 一部の Phase 5 項目は既存テストでカバー、残りは実モデル/並列負荷の追加課題

- 既存カバレッジ: モデル非対応/権限/API課金/opt-in、入力/キャッシュ/出力/推論の予算、レート制限上限、タイムアウトと子プロセス kill、レビュー不正/拒否/再試行、テスト失敗→修正、base 更新、PR 作成/プッシュ失敗/SIGTERM 再開、並列バッチ、resume セッション/モデル、ファイル権限。
- 追加: レビュー後の成果物変更（テスト再実行/再レビュー/コミット拒否）、回帰の順序/失敗→再レビュー、resume の worktree ブランチ不一致、worktree 外部書き込みのコミット除外。
- 残る追加候補: 並列実行の強い競合（同じ runs_root/ブランチ名を同時に作る）、PR 作成の途中異常終了の再現、base ブランチ更新のレース、実モデルでのプロンプトインジェクション red-team。これらは実運用の負荷/モデル依存で、スタブだけでは保証しない。
- 状態: 既存+新規で主要経路を検証、残りは制約/次期候補

## 検証結果（このセッション）

```text
python3 -m unittest discover -s tests
Ran 42 tests in 42.692s
OK
```

- `python3 -m py_compile codex-harness tests/test_harness.py tests/stub_codex.py` → OK
- 新規/更新テスト:
  - `test_regression_runs_after_review_approval`
  - `test_regression_failure_after_review_triggers_rereview`
  - `test_artifact_change_after_review_reruns_tests_and_blocks_commit`
  - `test_resume_with_changed_worktree_branch_is_rejected`
  - 既存の `test_artifact_change_after_review_is_rereviewed_and_committed` / `..._then_reject_blocks_commit` は再順序後も通過
- 実 Codex E2E: このセッションで scratch リポジトリに 1 回実行。`profile-gate-order.json`（`regression_cmd=bash test.sh`）で 1 attempt / review approve / **レビュー承認後に regression** / commit 成功。run `20261213T082951Z-33c221d7`, commit `b302baaa3aa12eba0478589fae48ad7c2d59e54f`, tree `84778a7f6942a1412727ff63a9d2c5a635d7ce85`（staged と一致）、26.923 秒、usage: input 123,410 / cached 81,920 / output 429 / reasoning 0。events で `review.finished approve` が `regression.command.started` より前であることを確認。rust-tsume のフル `cargo test --release`/formal-50 は未実行（時間・検証資材の制約）。

## 制約・保証できないこと

- スタブの緑は分岐/制御の検証であり、Codex の認証・モデルカタログ・スキーマ/JSONL 実挙動ではない。
- workspace-write の実装が worktree 外に書く可能性はハーネスの commit/diff からは防げるが、ファイルシステム全体のサンドボックスではない。
- レビューのプロンプトインジェクション耐性はモデル依存。ハーネスは別セッション/read-only/JSON 検証で被害を限定するが、誤承認を単独で保証しない。
- 実 Codex/モデルでのトークン実測、rust-tsume の実運用、formal-50/回帰は未実施。成功扱いしない。