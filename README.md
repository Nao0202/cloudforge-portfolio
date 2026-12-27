# CloudForge | ローカル監視と障害履歴

最後に正常だったことと、今も正常であることは違います。CloudForgeは、サービスの観測結果と観測の鮮度を区別する運用基盤のローカル試作です。

## できること

- 2つの合成HTTP経路を定期的に観測し、結果・観測日時をSQLiteへ保存。
- 正常（OK）、タイムアウト・HTTP 503（理由を区別してDEGRADED）、未観測・期限切れ（UNKNOWN）を区別。
- 遅れて届いた過去の観測を履歴に残しても、最新状態を巻き戻さない。
- 応答が戻らない場合は、観測が古くなっても未回復の障害記録を保持。
- CLI、読み取り専用HTMLとJSONで同じ現在状態を確認。再起動後も履歴を参照できる。
- 合成履歴のバックアップを復元し、整合性と未回復記録を確認。履歴の消失・破損時はHTTP 503を返し、古い正常状態を返さない。
- 固定の合成ホスト・サービス登録、監視側の定期報告、別の合成Agent受信状況を区別。
- 固定の子プロセス、ジョブ履歴、CPU・メモリ・ディスクの合成観測を可視化。取得不能や期限切れを正常扱いしない。
- 通知のローカル受信記録を永続化し、再送・再起動・復元で同一イベントを重複記録しない。

```text
合成HTTP（primary / reference）
            ↓
観測・判定 → SQLite履歴
                    ↓
         CLI / HTML / JSON（読み取り専用）
```

## 90秒デモ

Linux/Bash、Python 3.10以上を想定（検証はLinux/Python 3.12.16、標準ライブラリのSQLiteを使用）。リポジトリ直下から実行。

```bash
demo_dir=$(mktemp -d)
python3 -B -m apps.api.synthetic_monitor watch "$demo_dir/recovery.sqlite3" --compare --interval 3 --port 0
```

起動時に表示されたループバックURLを実行した端末で開き、primary が OK → DEGRADED → OK、reference が全て OK になることを確認。Ctrl+C で停止したあと、次を実行すると未回復のケースを別DBで確認できます。

```bash
python3 -B -m apps.api.synthetic_monitor watch "$demo_dir/open.sqlite3" --compare --interval 3 --port 0 --scenario persistent-timeout
```

観測終了後、現在状態は30秒で UNKNOWN に変わりますが、未回復の記録は消えません。観測区間はタイムアウトを観測した時刻と応答を再確認した時刻の差であり、実際の停止時間ではありません。

## 追加の合成シナリオ

```bash
# 別の新規DBに、HTTP応答503→200の回復を再現
python3 -B -m apps.api.synthetic_monitor run "$demo_dir/http503.sqlite3" --compare --scenario http-503-recovery
python3 -B -m apps.api.synthetic_monitor incidents "$demo_dir/http503.sqlite3"

# 固定の合成Agent報告、所有する一時子プロセス、ジョブ・リソース
python3 -B -m apps.api.agent_heartbeat --demo-db "$demo_dir/agent.sqlite3"
python3 -B -m apps.api.synthetic_monitor run "$demo_dir/fixtures.sqlite3" --compare --process-fixture --job-fixture --resource-fixture
python3 -B -m apps.api.synthetic_monitor status "$demo_dir/fixtures.sqlite3" --agent-db "$demo_dir/agent.sqlite3"
```

合成Agentは一時トークンと連番でループバック上の受信・再送を試験するだけで、実機への接続ではありません。ジョブ・リソースのサンプルは実測ではありません。

## 再現確認

```bash
python3 -B -m scripts.verify_monitoring_mvp
python3 -B -m scripts.check_history_restore
```

前者は公開版の監視・合成AI Gateway回帰テスト149件と回復・未回復の疎通、後者は隔離した一時DBのバックアップ・復元試験です。起動済みの閲覧サーバーで履歴DBが消失・破損し、復元されると HTTP 200 → 503 → 200 となることも回帰テストで確認しています。

## 検証範囲

監視は固定ループバック上の合成サービスのみ。外部接続、実在する業務データ、認証情報、実ホスト情報は含めません。通知の受信確認はローカルSQLiteでの合成試験であり、外部通知や常時稼働を提供するものではありません。Windows Agent、認証付き遠隔監視、本番バックアップ、SLAの実測は未実装または未検証です。別途行ったPostgreSQL停止・復旧試験はこのローカル監視デモに含まれません。

## 合成AI Gateway

```bash
python3 -B -m apps.api.ai_gateway --model quality --scenario success
python3 -B -m apps.api.ai_gateway --scenario recover
python3 -B -m apps.api.ai_gateway --scenario rate-limit
python3 -B -m apps.api.ai_gateway --scenario timeout
```

固定ループバックにGatewayと合成上流を一時起動。認証・固定のモデル振り分け・入力制限・200/429/503/504/502の扱いを検証します。合成上流が作業前に拒否したことを明示する場合だけ最大2試行とし、タイムアウトで処理結果が不明なら再試行しません。成功時は架空の利用量、失敗時は利用量不明。CLI終了0は試験の期待結果と一致したことを表します。実モデル推論、実API接続、実データ、課金・外部セキュリティは対象外です。

### 架空予算・利用量の管理

```bash
python3 -B -m apps.api.ai_gateway --model fast --budget 16 --requests 2
python3 -B -m apps.api.ai_gateway --model quality --budget 46 --requests 2 --scenario timeout
```

架空クレジットで上限を設定し、要求を送信する前に予約します。fastは16、qualityは46クレジット。成功で確定、明確な作業前拒否で解放、タイムアウトや不正応答で結果不明として保留します。予算拒否は上流呼出し0回。認証済みの利用量集約ではモデル別の成功・エラー・予算拒否・試行・確定トークン・経過時間を区別します。4並列で同じ最後の予算を使い切らないことも試験しました。通常CLIは単一プロセスのメモリ版です。実通貨、実モデル課金、分散制御、外部通知は未実施です。

### 再起動しても予算を保護するSQLite台帳

```bash
python3 -B -m unittest discover -s tests -p test_observation_ai_budget_store.py -v
```

一時台帳の明示的な作成と既存台帳の再開を分離。予算確認と予約をSQLiteトランザクションで同時に行い、コミット後のみ上流を呼び出します。異常終了後も未確定の予約は保持し、重複確定を拒否します。台帳の欠損・破損時は上流を呼ばず503。送信後の確定失敗は結果不明とし自動再送しません。別プロセス終了・2台のループバックGateway・4並行要求を隔離試験で確認します。復元による台帳の巻き戻し、分散DB、実料金との照合、実運用の耐久性は未検証です。

### Gatewayの運用メトリクス

```bash
python3 -B -m apps.api.ai_gateway --scenario recover --budget 16 --requests 2
```

認証付き `/v1/metrics` で検証済み要求の開始・処理中・応答決定と上流試行回数、モデル別・固定理由別の成功/失敗、処理時間の累積バケット・合計・最大値を読み取れます。例では回復した1要求（2試行）と予算拒否1要求（0試行）を区別します。予算拒否はサービス評価の分母から除外し、対象ゼロはnull。250ms以下の成功割合は説明用で、実SLOではありません。認証失敗と不正入力は集計外、応答決定と配信成功も区別します。未知の試行回数を0と扱いません。台帳障害でもメトリクスを参照でき、Gatewayの再起動でメトリクスはリセットされます（SQLite予算は別）。実モデル、外部通信、時系列集約、実Prometheusサービス連携は未検証です。

## 今後の計画

ローカルの運用・検証の再現性を土台に、インフラ構築の標準化（IaC/CI）や、AIサービス向けの可用性・利用量・コスト・エラー管理を段階的に検証する予定です。実クラウド・実AI APIへの接続はまだ行っていません。

実装・テストにはAI支援を利用しています。

### Prometheus形式のローカル検証

```bash
python3 -B -m apps.api.ai_gateway --scenario recover --budget 16 --requests 2 --prometheus
```

認証付きのループバック `/metrics` から Prometheus text 0.0.4 形式を取得します。JSONと同一のスナップショットを固定のモデル・失敗理由ラベルへ変換し、リクエストやトークンをラベルに含めません。処理中のみ gauge、上流試行・応答決定・SLIの分子分母は counter、処理時間は秒単位の classic histogram（累積、+Inf=count）です。実際の Prometheus サーバーは起動していません。

将来の時系列連携時のクエリ例（未実行、単一監視対象を想定）：

```promql
(
  sum(rate(cloudforge_ai_gateway_sli_success_total[5m]))
  / sum(rate(cloudforge_ai_gateway_sli_eligible_total[5m]))
)
and
(sum(rate(cloudforge_ai_gateway_sli_eligible_total[5m])) > 0)
```

同じ分母に `sli_success_within_250ms_total` を分子として使えば、成功かつ250ms以内の応答決定率を算出できます（説明用のしきい値で契約SLOではありません）。再起動を考慮し rate を時系列ごとに計算してから集約します。評価対象ゼロやデータ欠損を正常と見なさず、収集失敗は別途 `up` で監視する設計です。実際の長時間スクレイプ、PromQL評価、アラート配信、永続時系列ストレージは未検証です。仕様：[Prometheus exposition formats](https://prometheus.io/docs/instrumenting/exposition_formats/)。

### 宣言的な合成AI環境の再現（Linux、Python標準ライブラリ）

```bash
state="$(mktemp -d)"
python3 -B -m apps.api.ai_rehearsal init --profile examples/ai-rehearsal.json --state-dir "$state"
python3 -B -m apps.api.ai_rehearsal run --profile examples/ai-rehearsal.json --state-dir "$state"
python3 -B -m apps.api.ai_rehearsal run --profile examples/ai-rehearsal.json --state-dir "$state"
```

JSONの構成ファイルで合成シナリオ・架空予算・要求順序を宣言します。構成内容を正規化したSHA-256を結果に記録します（署名や改ざん検知ではありません）。初期化は明示的な一回だけで、通常の起動は必ず既存の台帳を開きます。上記例の初回は200・429・429、上流2試行、消費16 credits。二回目は再起動後も予算が残らず、上流0試行で全件拒否。設定外URL・モデル・重複キー、予算不一致、欠損台帳、アクセス権の緩いディレクトリやシンボリックリンクを拒否します。

これは短時間で完結するローカル合成環境の構成管理で、常駐サービス・Terraform/Ansible・コンテナの実行・本番IaCではありません。台帳を保持したまま明示的にシナリオと要求順序を変えて比較できますが、予算上限は作成時の値に固定されます。所有者と親ディレクトリは信頼し、悪意ある同一ユーザーへの防御やロールバック検出は対象外です。実API、クラウド、料金は発生しません。
