# CloudForge | ローカル監視・事業別AI予算

最後に正常だったことと、今も正常であることは違います。CloudForgeは、観測の鮮度を区別する監視と、事業別の合成AI予算・設定切り戻しを扱う運用基盤のローカル試作です。

**[最初に見る：5〜10分の事業別運用デモ](docs/operator-demo.md)** — 計画のdry-runから明示的な初期化、合成AI予算、読み取り専用UIまで再現できます。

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

前者は公開版の監視・合成AI Gateway回帰テスト（過去の測定168件）と回復・未回復の疎通、後者は隔離した一時DBのバックアップ・復元試験です。これとは別に事業設定のdry-run追加時点で、公開版の回帰試験269件を検証済みです。起動済みの閲覧サーバーで履歴DBが消失・破損し、復元されると HTTP 200 → 503 → 200 となることも回帰テストで確認しています。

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

### 再現可能な単一ファイルパッケージ（Linux、Python標準ライブラリ）

リポジトリのルートで、合成AIリハーサルの実行コードだけをZIP形式のPythonアプリにまとめます。収録するのは固定6モジュールと空のパッケージ初期化2ファイル、起動用ファイルの計9ファイルです。設定、予算台帳、内部文書、環境変数を収録しません。

```bash
repo="$(pwd -P)"
work="$(mktemp -d)"
python3 -B -m scripts.build_ai_rehearsal --source-root "$repo" --output "$work/rehearsal.pyz"
python3 -B -m scripts.build_ai_rehearsal --source-root "$repo" --output "$work/rehearsal-copy.pyz"
cmp "$work/rehearsal.pyz" "$work/rehearsal-copy.pyz"

mkdir -m 700 "$work/state" "$work/other"
cp examples/ai-rehearsal.json "$work/profile.json"
(
  cd "$work/other"
  python3 -I -B "$work/rehearsal.pyz" init --profile "$work/profile.json" --state-dir "$work/state"
  python3 -I -B "$work/rehearsal.pyz" run --profile "$work/profile.json" --state-dir "$work/state"
  python3 -I -B "$work/rehearsal.pyz" run --profile "$work/profile.json" --state-dir "$work/state"
)
```

同じソース内容なら出力パスに依存せず同一バイト列になるよう、収録順序・時刻・属性を固定し、圧縮を行いません。ビルドはSHA-256と収録件数を表示し、存在する出力を上書きしません。完全なアーカイブを準備してから同一ディレクトリ内で公開し、失敗時の一時ファイルを除去します。シンボリックリンクや親パスの遡りを拒否するため、信頼できる所有者の実ディレクトリで操作してください（同時に悪意のある所有者が変更する環境を保護するものではありません）。

起動にリポジトリのカレントディレクトリや外部依存を必要としません。構成と私有台帳はパッケージ外で管理し、同じ台帳を開き直すことで再起動後も予算消費・不明結果の保留を引き継ぎます。パッケージ再生成・交換は予算台帳を初期化しません。設定が不正、台帳が欠損または予算不一致の場合は停止し、自動再作成しません。これはローカル合成環境の配布手順であって、署名、実API接続、実料金、CI上での配布、コンテナ展開、本番運用ではありません。

### 設定の昇格・切戻し（合成リハーサル）

既存の同じ私有台帳を利用して設定選択だけを管理できます。明示的な
`init` で台帳を一度だけ作成し、`promote` で有効設定を選びます。
選択済みの環境は `run-managed` で実行します。通常の `run --profile`
は選択ファイルが存在する場合に拒否されます。

```bash
work="$(mktemp -d)"
mkdir -m 700 "$work/state"
(
  umask 077
  printf '%s\n' '{"version":1,"scenario":"success","budget_credits":64,"requests":["fast"]}' > "$work/good.json"
  printf '%s\n' '{"version":1,"scenario":"timeout","budget_credits":64,"requests":["fast"]}' > "$work/bad.json"
)
python3 -B -m apps.api.ai_rehearsal init --profile "$work/good.json" --state-dir "$work/state"
python3 -B -m apps.api.ai_rehearsal promote --profile "$work/good.json" --state-dir "$work/state"
python3 -B -m apps.api.ai_rehearsal run-managed --state-dir "$work/state"
python3 -B -m apps.api.ai_rehearsal promote --profile "$work/bad.json" --state-dir "$work/state"
python3 -B -m apps.api.ai_rehearsal run-managed --state-dir "$work/state"
python3 -B -m apps.api.ai_rehearsal rollback --state-dir "$work/state"
python3 -B -m apps.api.ai_rehearsal run-managed --state-dir "$work/state"
```

同じアクションを単一ファイルパッケージの入口でも利用できます。
昇格元の設定は所有者のみアクセス可能な通常ファイルに置きます。
私有選択ファイルは正規化設定・SHA-256・台帳の識別子・固定予算と
デバイス/ inode を照合します。昇格・切戻しは設定の選択だけを同一
ディレクトリで原子的に置換し、予算台帳には書き戻しません。
切戻し後も確定消費、結果不明の保留、未確定予約は残ります。
破損・選択欠損・台帳置換・上限不一致時には実行を停止し、台帳を
再作成しないで原因を確認します。以前の設定がない場合も切戻しません。
同じ設定の再昇格は拒否され、切戻しは有効と直前の設定を交換します。

信頼できる単一のローカル運用者による直列操作が前提です。複数運用者の
同時変更、悪意ある同一所有者による両ファイルの置換、古いバックアップの
復元、電源喪失時の耐久性、電子署名、実プロバイダ接続は対象外です。
台帳と選択を削除して再初期化することは切戻しではありません。

### 複数の合成事業：監視履歴の論理分離（P2 初期機能）

`run-scoped` は新規の v2 SQLite 履歴だけを作成します。固定の合成登録は
`project-a / dev / http` → `primary` と `project-b / dev / http` → `reference`。
局所サービス名は同じでも、観測・障害の全体 ID は別です。

```bash
state="$(mktemp -d)"
python3 -B -m apps.api.synthetic_monitor run-scoped "$state/history.sqlite3"
python3 -B -m apps.api.synthetic_monitor scope-status "$state/history.sqlite3" --project project-a --environment dev
python3 -B -m apps.api.synthetic_monitor scope-status "$state/history.sqlite3" --project project-b --environment dev
```

既定の回復シナリオでは A が OK → タイムアウト（DEGRADED）→ OK、B は常に OK。
A の障害・回復履歴は B に出ません。`--scenario persistent-timeout` を指定した別の新規 DB では
A の障害が未回復のまま残ります。観測から30秒以上経過した時の現在状態は UNKNOWN で、
障害履歴が回復扱いになるわけではありません。`deliver-local` は合成の異常通知をローカル受信記録に保存し、
同じ受信を繰り返しません。既存 DB への `run-scoped` 再実行、未登録 project/environment、v0/v1 履歴への
`scope-status`、欠損・不整合・改変された固定登録は拒否します。既存 v0/v1 は移行せず通常の `status` 等で読めます。

合成復元の確認は `scripts.check_history_restore` の `read_backup_snapshot`、`copy_history`、
`verify_restored` を使います。元 DB は読み取り専用で退避先と復元先は必ず新規ファイル。
復元後の `scope-status` で対象・履歴・未回復障害、`deliver-local` で受信記録の再送抑止を確認します。
現在状態は時刻依存なので、復元前後の JSON 全体一致ではなく、永続の観測時刻・履歴と registry/receipt を照合します。
不正な所属情報がある場合は元のデータに手を加えず安全側に停止し、再作成・上書きで直しません。

この機能は単一の信頼済みローカル利用者向けの読み取り論理分離で、ログイン認証・テナント間の認可や真正性保護ではありません。
通常の `status` は全体表示で、観測の sequence は DB 全体で付与されるため事業別履歴で飛ぶことがあります。
共通 collector、Agent、process、job、resource はこの監視の scope に帰属させません。合成AI予算の別台帳は後述します。
DB 所有者が登録表ごと消去して旧形式に偽装する操作、DDL・行データ全体の改ざんを検出する署名や認可は対象外です。
この v2 固定登録の機能を、次節の v3 構成ファイル登録、事業別 Web UI、合成AI予算へ拡張します。実サービス接続・課金は対象外です。
今回のデモは固定ループバックだけです。

### 構成ファイルから合成事業を登録（v3）

固定 v2 履歴は変更せず、`run-manifest` は版付き JSON を検証して新しい v3 履歴だけを作成します。
`project_id.environment_id.local_service_id` が全体で一意な対象 ID です。
`fixture` は固定の `primary`（シナリオに従う合成ルート）または `reference`（常に成功する合成ルート）だけ。
実 URL・ホスト・接続文字列・資格情報を構成に渡せません。

```bash
state="$(mktemp -d)"
python3 -B -m apps.api.synthetic_monitor run-manifest "$state/two.sqlite3" --manifest examples/project-manifest.json
python3 -B -m apps.api.synthetic_monitor scope-status "$state/two.sqlite3" --project project-a --environment dev
python3 -B -m apps.api.synthetic_monitor run-manifest "$state/three.sqlite3" --manifest examples/project-manifest-three.json
python3 -B -m apps.api.synthetic_monitor scope-status "$state/three.sqlite3" --project project-c --environment staging
```

3事業の例は同じ `http` という局所サービス名を異なる所属で利用します。
JSONの版・必須キー・文字種・重複・件数（1〜8）・入力サイズ（16 KiB）・通常ファイルを検証します。
登録時の正規化構成と SHA-256、対象・所属を同じ DB に保存し、読み取り・書き込み・復元確認で照合します。
元の構成ファイルを後から変更しても、既存 DB の所属は変わりません。既存 DB を再作成・上書きしません。
旧 v0/v1/v2 の読み取りと既存 CLI は維持し、自動移行しません。
`scope-status` は指定された事業・環境だけを返し、通常の `status` や履歴表示は単一ローカル所有者向けの全体参照です。

`--scenario persistent-timeout` で未回復障害を記録する別の新規 DB を作れます。
`deliver-local` の合成受信記録と所属・観測をバックアップ/復元で照合し、
復元後の現在状態は観測鮮度によって変わることに留意します。
不整合は安全側に停止し、欠落した登録を推測しません。

これは固定ループバックを構成で割り当てる合成オンボードです。複数サービスが同じ fixture を共有する場合、
独立した実ホストの動作を証明したことにはなりません。DB とダイジェストを同時に改変できる特権所有者からの
真正性保護、マルチテナント認可、実端末接続は対象外です。事業別 Web UI と合成AI予算の表示は後述の別機能です。


### 事業別 Web UI（ローカル合成・読み取り専用）

```bash
state="$(mktemp -d)"
python3 -B -m apps.api.synthetic_monitor run-manifest "$state/history.sqlite3" --manifest examples/project-manifest-three.json
python3 -B -m apps.api.synthetic_monitor serve-scope "$state/history.sqlite3" --project project-a --environment dev --port 0
```

起動時に表示される正確な `http://127.0.0.1:<port>/` を開くと、選択した事業・環境の現在状態・未回復障害・履歴・通知イベントを確認できます。
履歴・イベントは詳細を展開して確認でき、`/status.json` は同じ所属の `scope-status` と共通の読み取り結果です。
観測が古い場合は UNKNOWN と表示します。別の所属へ切り替える場合は Ctrl-C で停止し、別の project/environment を指定して起動します。
URL のパラメータによる所属変更や、異なる Host（localhost も含む）は拒否します。
v2/v3 の登録済み所属のみ対応し、DB の整合性エラー時は詳細を返さず 503 とします。
通常の所有者向け全体表示は別 CLI のまま維持します。

固定ループバックの単一所有者向けデモです。本番マルチテナント認可、DB 所有者による改ざんへの真正性保護、実サービス接続は提供しません。
履歴の連番には他所属の記録による欠番があり得ます。共通 collector・Agent・モデル別利用量は事業別集計に含めません。合成AI予算の読み取り専用表示は下記の opt-in 機能です。
実 HTTP と CLI の整合性を確認していますが、実ブラウザによる視覚確認は未実施です。


### 事業向け合成AI予算台帳の所属固定（基礎）

`SQLiteBudget` に新規の v2 所属付き台帳を追加しています。
事業ID、環境ID、初期化時に定めた合成レジストリIDを台帳内に固定し、再開時に期待する台帳ID・上限・所属を照合します。
既存の v1 台帳には後付けで所属を設定しません。v2 を v1 として誤って読み込まないよう、独立した SQLite バージョン識別子も照合します。

v2 の `snapshot_readonly()` は読み取り専用接続で集計します。確定・保留・不確実な架空クレジットを別々に保持し、
欠落した台帳や異なる所属を自動修復・作成・ゼロ扱いしません。
この機能は専用台帳の内部APIであり、事業登録との一対一の対応・事業別の画面表示は後述します。複数台帳の全体集計は対象外です。
実サービスの認可、実料金、実AI接続、台帳全体を意図的に改変する特権所有者への真正性保護は提供しません。
信頼された単一所有者のローカルディレクトリの通常運用・事故対策を想定しており、元台帳を複製した新しいファイルの再開時検知は外部レジストリの照合が必要です。
既存のリハーサル・プロファイル切り戻しは v1 のままです。


### 事業別の合成AI予算登録と読み取り専用表示（CLI）

```bash
state="$(mktemp -d)"
python3 -B -m apps.api.synthetic_monitor run-manifest "$state/monitor.sqlite" --manifest examples/project-manifest-three.json
python3 -B -m apps.api.scope_budget_registry init "$state/monitor.sqlite" "$state/budget-root"   --allocation project-a:dev:64 --allocation project-b:dev:32
python3 -B -m apps.api.scope_budget_registry status "$state/monitor.sqlite" "$state/budget-root" --project project-a --environment dev
python3 -B -m apps.api.scope_budget_registry status "$state/monitor.sqlite" "$state/budget-root" --project project-c --environment staging
```

明示的割当で v2/v3 合成監視登録の事業・環境ごとに新規の予算台帳を作成します。
同じ事業・環境に複数サービスがあっても台帳は一つです。
監視登録の指紋とファイルID、所属、台帳ID、上限を照合し、コピーや欠損、重複登録、置換、未完成状態を検知した場合は安全側に停止します。
既存rootや既存台帳を再利用・自動修復・上書きしません。観測履歴の正常な追記は登録の指紋を変更しません。

`status` は指定所属について割当済み `assigned`、未割当 `unassigned`、不明 `unknown` を区別します。
割当済みだけ架空クレジット5項目（上限・確定・保留・不確実・利用可能）を返し、他の所属の値や内部台帳ID、ファイルパスは返しません。
未割当は正常終了、不明は終了コード1、不正なCLI引数は2です。別所属の登録が不整合な場合も全体を安全側に停止します。
初期化中断で残ったrootを再利用しないでください。新しい明示rootを別に作成する必要があります。

信頼できる単一ローカル所有者の合成運用に限定します。複数root横断の予算管理、古いバックアップへの巻き戻しや所有者による完全改変耐性、実サービス認可・実課金は対象外です。設定昇格・切り戻しと Web UI への接続は後述します。

既存の予算rootを削除して初期化し直さないでください。全体を消去して再作成する操作は外部の信頼基準なしでは検出できません。複数台帳にまたがる同時刻の原子的な集計ではなく、他の処理が更新していない状態で直列に参照してください。


### 事業別予算を維持する設定昇格・切り戻し（ローカル合成）

既に登録済みの合成監視と予算台帳に対し、事業・環境を指定して独立した設定選択ディレクトリを初期化します。
予算の再初期化は行いません。設定には許可済みの合成シナリオ・モデル・架空上限だけを指定します。

```bash
state="$(mktemp -d)"
python3 -B -m apps.api.synthetic_monitor run-manifest "$state/monitor.sqlite" --manifest examples/project-manifest-three.json
python3 -B -m apps.api.scope_budget_registry init "$state/monitor.sqlite" "$state/budget-root" --allocation project-a:dev:32 --allocation project-b:dev:32
printf '%s\n' '{"version":1,"scenario":"success","budget_credits":32,"requests":["fast"]}' > "$state/success.json"
printf '%s\n' '{"version":1,"scenario":"timeout","budget_credits":32,"requests":["fast"]}' > "$state/timeout.json"
scoped() {
  action="$1"; shift
  python3 -B -m apps.api.scoped_ai_rehearsal "$action" --monitor-db "$state/monitor.sqlite" --budget-root "$state/budget-root" --state-dir "$state/selection-a" --project project-a --environment dev "$@"
}
scoped init --profile "$state/success.json"
scoped run-managed
scoped promote --profile "$state/timeout.json"
scoped run-managed
scoped rollback
scoped run-managed
python3 -B -m apps.api.scope_budget_registry status "$state/monitor.sqlite" "$state/budget-root" --project project-b --environment dev
```

成功で16クレジットが確定し、タイムアウトで16が不確定として保留されます。
設定の切り戻しをしても予算を返金せず、次の要求は上流呼び出し0件の予算拒否となります。
別事業の台帳は変化しません。CLI出力は合成モデルの判断結果、設定ハッシュと架空予算5項目だけを返し、内部台帳IDやパスを出しません。

選択ディレクトリは予算rootの外に新設し、監視登録・全割当・選択対象のファイル同一性・台帳の所属/ID/上限・正規化設定のハッシュを照合します。
初期化後に選択や台帳の欠損・置換・他所属への流用、上限変更、余計なファイルがあれば実行を中止し、自動修復や再初期化はしません。
昇格と切り戻しが変更するのは選択ファイルだけです。異常時は原因を調査し、予算rootや選択を削除して再開しないでください。

信頼された単一ローカル所有者による直列操作の合成デモです。実プロバイダ接続、課金、本番認証・認可、複数の同時運用者、分散トランザクション、特権所有者による全体の書換えや旧バックアップの巻き戻し、電源断時の耐久性保証は対象外です。設定変更が成功する前後にクラッシュした場合は、実際の選択と台帳の状態を別途確認します。


### 事業別 Web UI で合成AI予算を確認（読み取り専用、明示指定）

上記の合成監視・予算登録の例と同様に、新しい作業ディレクトリで初期化します。

```bash
state="$(mktemp -d)"
python3 -B -m apps.api.synthetic_monitor run-manifest "$state/monitor.sqlite" --manifest examples/project-manifest-three.json
python3 -B -m apps.api.scope_budget_registry init "$state/monitor.sqlite" "$state/budget-root" --allocation project-a:dev:64 --allocation project-b:dev:32
python3 -B -m apps.api.synthetic_monitor scope-status "$state/monitor.sqlite" --project project-a --environment dev --budget-root "$state/budget-root"
python3 -B -m apps.api.synthetic_monitor scope-status "$state/monitor.sqlite" --project project-c --environment staging --budget-root "$state/budget-root"
python3 -B -m apps.api.synthetic_monitor serve-scope "$state/monitor.sqlite" --project project-a --environment dev --budget-root "$state/budget-root" --port 0
```

起動時の固定ループバック URL を開きます。監視の現在判定の次に追加される予算カードは、選択済みの事業・環境の情報だけを返します。
CLI と `/status.json` の `ai_budget` は同じ契約です。割当済み (`assigned`) は上限・確定消費・予約中・結果不明の保留・利用可能の架空クレジット5項目を表示します。
未割当 (`unassigned`) と不明 (`unknown`) は `budget: null` とし、予算ゼロとして扱いません。
予算の欠損・不整合があっても監視データが正しければ HTTP 200 / CLI 終了コード0で、予算だけ不明とします。監視自体の異常は従来どおり拒否します。
予算台帳・登録の修復は行いません。URL から所属や予算rootを変更できません。

`--budget-root` を指定できるのは `scope-status` と `serve-scope` のみです。指定しない従来の出力には予算情報を追加しません。
予算の読み取りは監視とは別のスナップショットで、取得中に並行更新される複数台帳の原子的な集計ではありません。
信頼できる単一所有者による直列の合成検証であり、実AI接続・実料金、複数事業の全体集計、マルチテナント認可、予算rootの再初期化は行いません。

### 事業別AI予算の復旧診断（合成データ・読み取り専用）

予算の保留や確定消費を、古いコピーの再登録で失わないための診断です。
更新処理を停止した、単一の信頼できるローカル所有者の隔離環境だけで使用します。
この例は新規の合成台帳だけを作ります。既存台帳を削除・初期化しないでください。

```bash
(
set -eu
umask 077
work="$(mktemp -d)"
python3 -B -m apps.api.synthetic_monitor run-manifest "$work/monitor.sqlite" --manifest examples/project-manifest-three.json
python3 -B -m apps.api.scope_budget_registry init "$work/monitor.sqlite" "$work/budget" --allocation project-a:dev:32 --allocation project-b:dev:48
printf '%s\n' '{"version":1,"scenario":"success","budget_credits":32,"requests":["fast"]}' > "$work/profile.json"
python3 -B -m apps.api.scoped_ai_rehearsal init --monitor-db "$work/monitor.sqlite" --budget-root "$work/budget" --state-dir "$work/selection" --project project-a --environment dev --profile "$work/profile.json"
python3 -B -m apps.api.scoped_ai_rehearsal run-managed --monitor-db "$work/monitor.sqlite" --budget-root "$work/budget" --state-dir "$work/selection" --project project-a --environment dev
preflight() {
  action="$1"; shift
  python3 -B -m apps.api.scoped_recovery_preflight "$action" --monitor-db "$work/monitor.sqlite" --budget-root "$work/budget" --state-dir "$work/selection" --project project-a --environment dev "$@"
}
preflight checkpoint > "$work/checkpoint.json"
# この合成例の pin 計算。運用では別の信頼できる保存先へ記録し、検証時に再計算して採用しない。
expected="$(sha256sum "$work/checkpoint.json" | cut -d ' ' -f 1)"
mkdir -m 700 "$work/backup"
cp "$work/monitor.sqlite" "$work/backup/monitor.sqlite"
cp -a "$work/budget" "$work/backup/budget"
cp -a "$work/selection" "$work/backup/selection"
preflight verify-live --checkpoint "$work/checkpoint.json" --expected-sha256 "$expected"
python3 -B -m apps.api.scoped_recovery_preflight verify-backup --backup-root "$work/backup" --project project-a --environment dev --checkpoint "$work/checkpoint.json" --expected-sha256 "$expected"
)
```

`checkpoint` は owner-private の正規化JSON証拠を標準出力へ返します。全割当の合成台帳、監視DB、登録、指定scopeの設定選択について、内容・識別情報・架空予算を照合します。証拠ファイルは外部公開せず、改行込みの SHA-256 を別の信頼できる場所へ保存します。証拠は64KiB、各ファイルは64MiB以下。監視DBを含むファイルは所有者のみがアクセスできる通常ファイルを要求します。バックアップは例の固定構成のみで、リンクや余分なファイル、SQLite sidecar は拒否します。

- `checkpoint_matched`：指定したpinと現存原本が一致。選択scopeの架空予算5項目を表示。
- `backup_integrity_matched`：固定バックアップの内容が指定したpinの証拠と一致。元の実ファイルIDとは異なり得るため、予算表示は `null`。
- `blocked`：欠損、改変、他scope、pin不一致、古い証拠と更新後の原本など。予算表示は `null`、終了コードは非0。

いずれの診断結果も `resume_allowed: false`。原本の欠損後もコピーのバイト一致は調べられますが、台帳の移行・復元・再登録・実行再開はしません。古いpinと古いコピーが一致しても最新性・真正性を保証しません。独立pinの安全な外部保管は運用者の責任です。複数ファイルの原子的スナップショット、並行操作、悪意ある特権所有者、物理障害からの復旧、実クラウド・実料金は検証していません。診断時はファイル内容・mtime・inodeとディレクトリ構成を変更しません（atimeは対象外）。

試験: `python3 -B -m unittest discover -s tests -p test_scoped_recovery_preflight_independent.py -v`。

### 新規合成事業の設定計画（dry-run）

新しい隔離検証環境を作る前に、監視マニフェスト・明示的な予算割当・選択プロファイルを1つのJSONで検証できます。選択した事業の予算上限は割当から導出し、プロファイルに重複記入しません。

```bash
python3 -B -m apps.api.scoped_onboarding_plan --config plan.json
```

入力例（架空の事業とモデルのみ）:

```json
{
  "version": 1,
  "manifest": {
    "version": 1,
    "services": [
      {"project_id":"project-a","environment_id":"dev","local_service_id":"api","fixture":"primary"},
      {"project_id":"project-b","environment_id":"dev","local_service_id":"api","fixture":"reference"}
    ]
  },
  "allocations": [
    {"project_id":"project-a","environment_id":"dev","cap":32}
  ],
  "selection":{"project_id":"project-a","environment_id":"dev","scenario":"success","requests":["fast"]}
}
```

成功時（終了コード0・`state: validated`）は正規化された `manifest` と `allocations`、選択した `selection.profile`、マニフェスト・プロファイルのSHA-256を標準出力に返します。選択は割当済みscopeのみ、未割当scopeは予算ゼロとみなしません。同じscopeの複数サービスにも割当は1件だけです。計画の不整合・不正なJSON・リンク・32KiB超の入力は終了コード1・`state: blocked`、引数誤りは終了コード2です。いずれの結果も `apply_allowed: false` です。

このコマンドは既存のDB・台帳・設定選択を読み書きせず、接続・初期化・実行も行いません。成功は構成の静的な整合だけを示し、実際の構築・適用の安全性や承認を証明しません。出力を参考に、新規の隔離作業ディレクトリで既存の run-manifest、予算登録、設定初期化をそれぞれ明示実行してください。既存rootへの事業追加、上限変更、復元、移行は未対応です。単一の信頼できるローカル所有者による合成デモで、実クラウド・実料金・並行操作・特権所有者の改竄は対象外です。
