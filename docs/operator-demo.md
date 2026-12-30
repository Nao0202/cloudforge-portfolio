# CloudForge | 事業別運用デモ（ローカル・合成）

**5〜10分の説明用デモ。** 新規事業の設定検証から監視、架空AI予算、設定切り戻し、読み取り専用の画面確認まで、既存機能だけで再現します。実際の事業や料金のデータは使いません。

```text
1つのJSON → dry-run（検証のみ）
                  ↓ 所有者が明示的に作成
   合成HTTP監視 → SQLite履歴 ──────────┐
   事業別予算 → 所属別台帳 ← Aの設定選択 ├→ CLI / HTML / JSON
              （予約・確定・不確実）    ┘    （読み取り専用）
```

## 1. 新規の隔離領域で計画を検証

Linux、Bash、Python 3.10以上（標準ライブラリ）を使用。リポジトリ直下から新しいBashを開き、以下を順に実行してください。UIの閲覧には同じ端末のブラウザを使います。ファイルはすべて新規の合成用一時ディレクトリに置き、既存の事業・DB・設定は指定しません。

```bash
bash
set -eu
set -o noclobber
umask 077
work="$(mktemp -d)"
printf 'Synthetic workspace: %s\n' "$work"

cat > "$work/plan.json" <<'JSON'
{
  "version": 1,
  "manifest": {
    "version": 1,
    "services": [
      {"project_id":"project-a","environment_id":"dev","local_service_id":"http","fixture":"primary"},
      {"project_id":"project-b","environment_id":"dev","local_service_id":"http","fixture":"reference"},
      {"project_id":"project-c","environment_id":"staging","local_service_id":"http","fixture":"reference"}
    ]
  },
  "allocations": [
    {"project_id":"project-a","environment_id":"dev","cap":32},
    {"project_id":"project-b","environment_id":"dev","cap":48}
  ],
  "selection":{"project_id":"project-a","environment_id":"dev","scenario":"success","requests":["fast"]}
}
JSON

python3 -B -m apps.api.scoped_onboarding_plan --config "$work/plan.json" > "$work/validated.json"
python3 -B -m json.tool "$work/validated.json"
```

まず `state: validated`、`apply_allowed: false`、Bの割当48、Aの選択プロファイルの上限32、Cに割当がないことを確認。上限は計画の割当から導出されます。dry-runはDB作成や実行をしません。ハッシュは正規化した設定の一致確認用で、署名や適用許可ではありません。

以下で、検証結果のマニフェストと選択プロファイルだけを明示的に新規ファイルへ取り出します。この例の固定された割当・所属・条件とハッシュを再確認します。実行・初期化は行いません。

```bash
python3 -B - "$work" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

work = Path(sys.argv[1])
data = json.loads((work / "validated.json").read_text(encoding="utf-8"))
selection = data["selection"]
profile = selection["profile"]
allocations = [
    {"project_id":"project-a","environment_id":"dev","cap":32},
    {"project_id":"project-b","environment_id":"dev","cap":48},
]
manifest = json.loads((work / "plan.json").read_text(encoding="utf-8"))["manifest"]

def digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()

if not (
    data["synthetic"] is True and data["unit"] == "fictional_credits"
    and data["state"] == "validated" and data["apply_allowed"] is False
    and data["manifest"] == manifest and data["manifest_sha256"] == digest(manifest)
    and data["allocations"] == allocations
    and (selection["project_id"], selection["environment_id"]) == ("project-a", "dev")
    and profile == {"version":1,"scenario":"success","budget_credits":32,"requests":["fast"]}
    and selection["profile_sha256"] == digest(profile)
):
    raise SystemExit("Unexpected synthetic plan; stop")

for name, value in (("manifest.json", manifest), ("success.json", profile),
                    ("timeout.json", {**profile, "scenario":"timeout"})):
    with (work / name).open("x", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=True)
        output.write("\n")
PY
```

## 2. 合成環境を明示的に初期化

所有者が確認した割当値を次のコマンドへ明示します。Aは初回成功後タイムアウトする監視、B/Cは成功する監視です。Aの未回復記録が残ります。各初期化は一度だけ。エラー時は先へ進まず、既存領域を削除・初期化し直しません。

```bash
python3 -B -m apps.api.synthetic_monitor run-manifest "$work/monitor.sqlite" --manifest "$work/manifest.json" --scenario persistent-timeout
python3 -B -m apps.api.scope_budget_registry init "$work/monitor.sqlite" "$work/budget" --allocation project-a:dev:32 --allocation project-b:dev:48

scoped() {
  action="$1"; shift
  python3 -B -m apps.api.scoped_ai_rehearsal "$action" --monitor-db "$work/monitor.sqlite" --budget-root "$work/budget" --state-dir "$work/selection-a" --project project-a --environment dev "$@"
}
scoped init --profile "$work/success.json"
```

## 3. AI利用の成功・失敗・切り戻しを確認

```bash
scoped run-managed
scoped promote --profile "$work/timeout.json"
scoped run-managed
scoped rollback
scoped run-managed
```

出力の `decisions`、`synthetic_upstream_calls`、`budget_after` を比較します。

| Aの操作 | 応答 | 上流呼び出し | 確定消費 | 結果不明の保留 | 利用可能 |
|---|---:|---:|---:|---:|---:|
| 成功シナリオの実行 | 200 | 1 | 16 | 0 | 16 |
| タイムアウト設定に昇格して実行 | 504 | 1 | 16 | 16 | 0 |
| 設定切り戻し後の実行 | 429 | 0 | 16 | 16 | 0 |

すべて架空クレジット。上限32、予約中はこの完了時点では0です。切り戻しで復元するのは設定だけであり、消費や結果不明の予約は戻しません。結果不明の要求は自動再送せず、予算不足は上流を呼ぶ前に拒否します。CLI終了0は合成契約の実行成功を表し、200/504/429は合成要求の結果です。

## 4. 事業ごとの状態と予算を比較

```bash
python3 -B -m apps.api.synthetic_monitor scope-status "$work/monitor.sqlite" --project project-a --environment dev --budget-root "$work/budget"
python3 -B -m apps.api.synthetic_monitor scope-status "$work/monitor.sqlite" --project project-b --environment dev --budget-root "$work/budget"
python3 -B -m apps.api.synthetic_monitor scope-status "$work/monitor.sqlite" --project project-c --environment staging --budget-root "$work/budget"
```

| 所属 | 予算状態 | 上限 | 確定消費 | 結果不明の保留 | 利用可能 | 未回復記録 |
|---|---|---:|---:|---:|---:|---:|
| A/dev | assigned | 32 | 16 | 16 | 0 | 1 |
| B/dev | assigned | 48 | 0 | 0 | 48 | 0 |
| C/staging | unassigned | — | — | — | — | 0 |

予算の5項目は `ai_budget.budget`（割当済みの予約中は0）です。Cは割当なしで `budget: null`。未割当をゼロとは解釈しません。同じ局所サービス名 `http` でも、各画面は選択所属の記録だけを返します。監視の判定は最後の観測から30秒以上になるとUNKNOWNになります。観測は有限回で終了しているため、操作の途中でも期限切れになります。Aの未回復記録はUNKNOWNになっても消えません。現在停止中という意味ではありません。

予算を読み取れないケースは、元台帳を壊さず、この新規領域内の存在しない予算パスで確認できます。

```bash
python3 -B -m apps.api.synthetic_monitor scope-status "$work/monitor.sqlite" --project project-a --environment dev --budget-root "$work/absent-budget"
test ! -e "$work/absent-budget"
```

監視が正常に読める限りこのCLIは終了0、予算だけ `state: unknown, budget: null`。存在しない台帳を作成しません。

## 5. 読み取り専用UIを見る

```bash
python3 -B -m apps.api.synthetic_monitor serve-scope "$work/monitor.sqlite" --project project-a --environment dev --budget-root "$work/budget" --port 0 || test "$?" -eq 130
```

起動時に表示される正確な `http://127.0.0.1:<port>/` を同じ端末のブラウザで開きます。事業A/dev、合成・読み取り専用の表示、評価時刻（UTC）を最初に確認します。

- **運用サマリー：** 現在の観測対象数とOK/DEGRADED/UNKNOWNの内訳、利用可能な架空予算と上限、応答未確認件数を確認。
- **詳細カード：** 対象ごとの現在判定、理由と最終観測、予算5項目を確認。上限0・未割当・読み取り不明は区別し、未割当や不明を0と見なしません。
- **障害と履歴：** 応答未確認の異常を一覧で確認し、全記録・個別イベント・観測履歴は必要に応じて展開します。応答未確認は現在停止中と断定する表示ではありません。

狭い画面ではカードを1列にし、幅が必要な表は表の中だけ横にスクロールできる構成です。実ブラウザでの表示・操作確認はCLI/HTTP試験とは別です。

同じURLの末尾に `status.json` を付けるとJSONを確認できます。予算、所属、履歴は対応するCLIと共通です。時刻や観測の鮮度は閲覧時点で変わり得ます。

Ctrl+Cで停止してから、別の所属を明示するとB/Cに切り替えられます。URLから所属を切り替えることはできません。

```bash
python3 -B -m apps.api.synthetic_monitor serve-scope "$work/monitor.sqlite" --project project-b --environment dev --budget-root "$work/budget" --port 0 || test "$?" -eq 130
python3 -B -m apps.api.synthetic_monitor serve-scope "$work/monitor.sqlite" --project project-c --environment staging --budget-root "$work/budget" --port 0 || test "$?" -eq 130
```

それぞれのサーバーをCtrl+Cで停止し、最後に `exit` でデモ用Bashを終了します。成果物を残す場合は表示された一時領域でのみ保管してください。再演するときは手順1から別の新規領域を作ります。台帳・設定を消して同じ領域を使い回しません。

### UI設計の参考

見たい状況を先に要約し、必要な詳細だけ展開する考え方を、以下の公式文書から参考にしました。CloudForgeの画面は独自のHTML/CSSで、各サービスの実際の画面・資産を取り込んだものではありません。

- [Grafana: ダッシュボードの構成](https://grafana.com/docs/learning-hub/build-a-dashboard/03-how-a-dashboard-is-built-and-shared/06-dashboard-reference/)
- [Azure Monitor: タイルによる可視化](https://learn.microsoft.com/en-us/azure/azure-monitor/visualize/workbooks-tile-visualizations)
- [Statuspage: コンポーネントによる状態表示](https://support.atlassian.com/statuspage/docs/show-service-status-with-components/)

## 面接で説明するポイント

- **なぜ事前に検証？** 監視登録、予算、設定を別々に手入力して不整合を作らないため。dry-runと明示的な初期化を分けると、検証コマンドだけでは状態を変更できません。
- **なぜ失敗時に再送しない？** 先方が処理したか分からないタイムアウトで再送・返金すると、二重実行や予算超過が起きるから。設定切り戻しと予算台帳の巻き戻しは別です。
- **なぜUNKNOWN？** 最新の観測が取れていないことと正常・停止は別。古い正常を現在の正常として扱わず、未回復履歴は保持します。

このデモはAI支援で実装・検証したローカル合成MVPです。実プロバイダ、実モデル、実料金、遠隔監視、本番認証・マルチテナント認可、実Docker/Kubernetes/IaC、実CI/Prometheus、分散制御、並行する複数所有者の運用、特権所有者の改変・古いバックアップの巻き戻し耐性、電源断時の耐久性は確認していません。外部に公開せず、ポート転送や実資格情報を設定しないでください。HTMLの実ブラウザ表示確認とCLI/HTTP疎通確認は別です。
