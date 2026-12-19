# CloudForge | ローカル監視と障害時の履歴

最後に正常だったことと、今も正常であることは違います。CloudForgeのローカルMVPでは、観測時点の履歴と、最後の観測がどれだけ新しいかを分けて表示します。

| 同じHTTP経路での観測 | 履歴 |
|---|---|
| HTTPが正常に応答 | OK |
| 制限時間内に応答しない | DEGRADED |
| HTTPが再び正常に応答 | OK |

最後の観測から30秒以上経過して画面を再読み込みすると、現在欄だけが `UNKNOWN` に変わり、過去の履歴は残ります。単一の観測点からのタイムアウトだけでサービス全体の障害とは判断しません。

**構成:** 合成HTTPサービス → 状態判定 → SQLite履歴 → ローカルの読み取り専用画面。SQLiteを使った理由は、別のDBサービスを起動せずに再現でき、プロセスを止めても履歴を再確認できるからです。

**試す:** Python 3.10以上（SQLiteを含む標準ライブラリ）とBash。実際の検証はLinux／Python 3.12.16。

```bash
demo_dir=$(mktemp -d)
python3 -m apps.api.synthetic_monitor demo "$demo_dir/history.sqlite3" --port 0
```

表示されたループバックURLを同じコンピューターで開きます。Ctrl+Cで停止後、同じSQLiteファイルを指定して `demo` の代わりに `serve` を実行すると、保存した履歴を再表示できます。

```bash
python3 -m unittest discover -s tests -p 'test_observation*.py'
```

**検証範囲:** 合成サービスでの一回のローカル監視。本番データ、常時監視、外部通知、Windows Agentは含みません。実装・テストにはAI支援を利用しています。FastAPIとPostgreSQLを用いた準備確認の障害試験は、本MVPとは別の検証です。
