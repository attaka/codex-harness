# Codex Harness の設計

## アプリと CLI

Codex アプリはチームの指示や結果確認を担当し、`skills/codex-harness/SKILL.md` はローカル CLI に作業を渡す。スキルは現在の会話のモデルを変更できない。モデルと推論強度は、ハーネスが実装・レビュー用に起動する `codex exec` ごとに選ぶ。別のエージェントからも、シェル、対象リポジトリ、Codex CLI の認証にアクセスできれば同じコマンドを呼べる。アプリがローカルで動作し、スキルと CLI のパスが見えることが前提。

`~/.agents/skills/codex-harness` に [同梱のスキル](../skills/codex-harness/SKILL.md) を置く。リポジトリ内のスキルディレクトリに対するシンボリックリンクでもよい。アプリの新しいローカルチャットで `$codex-harness` を指定する。初回は `validate` で、その環境の CLI が使えるモデルと設定を確認する。[Codex アプリのスキル](https://learn.chatgpt.com/docs/build-skills)

```sh
h="$HOME/codex-harness"
"$h/codex-harness" validate --repo "$repo" --profile "$h/configs/profiles/adaptive.json"
"$h/codex-harness" run --repo "$repo" --profile "$h/configs/profiles/adaptive.json" \
  --no-commit --task-file "$task" --acceptance-file "$acceptance" --test-cmd "$test_cmd"
"$h/codex-harness" audit --repo "$repo" --profile "$h/configs/profiles/adaptive.json" \
  --task-file "$audit_task" --out "$new_output_dir"
```

## 実行とモデル切替

`run` は対象から分離した Git worktree で実装し、指定テストとモデルレビューで検証する。適応型プロファイルの実装は GPT-6.2 Sol / low、同モデル / medium、GPT-6.2 Astra / medium の順。レビューは GPT-6.2 Sol / medium、再試行時は GPT-6.2 Astra / high。受入条件を満たしたらそこで止まる。モデルが変わる実装試行は新規 CLI セッションを使う。既存セッションの再利用はプロファイルで無効にもできる。実装・レビューのモデルと推論強度はそれぞれ `--model`、`--effort`、`--review-model`、`--review-effort` で上書きできる。上書きした項目は当該フェーズの全段階に適用する。

適応型プロファイルは実装を最大3回、レート制限による自動再試行を0回、テスト・レビューを含む時間予算を2,400秒、ログに報告されたトークンの予算を500,000とする。これらは停止判定用で、請求額や実行途中の厳密な上限を示すものではない。

適応型プロファイルおよび `--no-commit` は、ゲート通過後の変更を worktree に残す。`resume` は保存済みのモデル選択と公開停止条件を維持する。従来の既定プロファイルはコミット動作を維持する。`audit` は read-only サンドボックスの CLI を独立起動し、レビュー用の所見を出す。結果は指定先の `audit-summary.json`、`codex-audit.jsonl`、`codex-audit.stderr`。対象リポジトリを完全に読み取り専用にする場合、出力先はリポジトリ外に置く。

## 利用量、金額、サブスクリプション枠

`accounting` は Python がローカル JSONL を走査し、集計 JSON を返す。Codex の `~/.codex/sessions/` と `~/.codex/archived_sessions/` から対象ファイルを入力する。ログ本文のモデルへの送信は不要。

```sh
"$h/codex-harness" accounting "$rollout" \
  --since '2026-12-18T00:00:00+09:00' --until '2026-12-19T00:00:00+09:00' \
  --rates "$rate_sheet" --usd-jpy "$jpy_per_usd"
```

| 出力 | 根拠 |
| --- | --- |
| トークン | `token_count` または `token_usage_record`。セッションID・モデル・推論強度で集計する。累積から差分を作り、同じ累積値の再通知を除く。キャッシュ済み入力は入力の内数、推論は出力の内数。 |
| 5時間・週間枠 | `rate_limits` の観測時刻・使用率・リセット時刻。枠IDと枠の長さごとに、同一リセット期間内の観測差を percentage points で表示する。値の低下やリセットをまたぐ増分は取得不能。共有アカウントの値なので並行処理も含み得る。 |
| 換算クレジット・APIドル・円 | モデルとUTC日付に合致する単価に、非キャッシュ入力・キャッシュ済み入力・出力をそれぞれ掛ける。円は指定の為替レートで換算。単価表でカバーできた観測分と未換算件数を表示する。 |
| 購入額の証跡 | `--receipt` にユーザー管理の購入額を入力できる。セッション別の実請求額やサブスク枠の円価はローカルログから特定できない。 |
| 集計範囲 | 開始を含み、終了を含まない。ログ行番号とパスを返し、欠損の可能性を示す。Instant＋MCP のモデル側の使用量は、その実行系の独立した利用記録が必要。 |

単価表は `rates` 配列を持つ JSON。各行に `model`、`effective_from`、`source` を入れる。`effective_until` は省略可で、指定した日は対象外。換算する単位に対応する `codex_credits_per_million` または `api_usd_per_million` に `input`、`cached_input`、`output` の単価を入れる。クレジットと API で出典・適用期間が異なる場合は別行にする。長いコンテキスト、速度、契約に応じて適用できる単価を選ぶ。実際の購入証跡は `amount`、`currency`、`source` と任意の `credits` を含む別の JSON とする。[Codex クレジットの料金表](https://learn.chatgpt.com/docs/pricing#token-rates) · [API 料金表](https://developers.openai.com/api/docs/pricing)

モデル切替による削減を測るには、同じベースコミット、タスク、受入条件、テストでプロファイルを比較する。`compare` はハーネスの run summary、`compare-sessions` は Codex セッションを比較する。成功率、成功1件当たりの入力・出力・換算値、再試行の追加分を一緒に見る。共有利用枠を比較する場合は並行利用とリセット時刻も記録する。既存の run summary のクレジット指標は実行時の内部推定値で、料金表に基づく見積もりには `accounting` を使う。
