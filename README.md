# CloudForge | ローカル監視と障害履歴

最後に正常だったことと、今も正常であることは違います。CloudForgeは、サービスの観測結果と観測の鮮度を区別する運用基盤のローカル試作です。

## できること

- 2つの合成HTTP経路を定期的に観測し、結果・観測日時をSQLiteへ保存。
- 正常（OK）、タイムアウト（DEGRADED）、未観測・期限切れ（UNKNOWN）を区別。
- 遅れて届いた過去の観測を履歴に残しても、最新状態を巻き戻さない。
- 応答が戻らない場合は、観測が古くなっても未回復の障害記録を保持。
- CLI、読み取り専用HTMLとJSONで同じ現在状態を確認。再起動後も履歴を参照できる。
- 合成履歴のバックアップを復元し、整合性と未回復記録を確認。履歴の消失・破損時はHTTP 503を返し、古い正常状態を返さない。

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

## 再現確認

```bash
python3 -B -m scripts.verify_monitoring_mvp
python3 -B -m scripts.check_history_restore
```

前者は監視の回帰テスト59件と回復・未回復の疎通、後者は隔離した一時DBのバックアップ・復元試験です。起動済みの閲覧サーバーで履歴DBが消失・破損し、復元されると HTTP 200 → 503 → 200 となることも回帰テストで確認しています。

## 検証範囲

監視は固定ループバック上の合成サービスのみ。通知の判定・再送実験はテスト内の模擬受信先であり、外部通知や常時稼働を提供するものではありません。Windows Agent、認証付き遠隔監視、本番バックアップ、SLAの実測は未実装または未検証です。別途行ったPostgreSQL停止・復旧試験はこのローカル監視デモに含まれません。

実装・テストにはAI支援を利用しています。
