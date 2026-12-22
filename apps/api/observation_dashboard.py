"""Loopback-only, read-only dashboard for CloudForge's synthetic monitor."""
from collections.abc import Callable
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3

from .observation_history import PRIMARY_TARGET, incident_events, incident_windows, read_monitor_snapshot
from .observation_status import current_status


def dashboard_html(
    rows: list[dict], *, now: datetime, run_status: str | None = None,
    targets: tuple[str, ...] | list[str] = (PRIMARY_TARGET,), heartbeat: datetime | None = None
) -> str:
    status_view = current_status(rows, targets=targets, heartbeat=heartbeat, now=now)
    pulse = status_view["collector"]
    pulse_state = pulse["state"]
    pulse_label = {
        "missing": "定期報告なし",
        "invalid": "定期報告の時刻を確認できません",
        "stale": "定期報告が30秒以上ありません",
        "fresh": "直近30秒以内に定期報告あり",
    }[pulse_state]
    pulse_time = (
        f'<p><time>{escape(pulse["last_reported_at"])}</time></p>'
        if pulse["last_reported_at"] is not None else ""
    )
    reasons = {
        "probe_succeeded": "HTTP応答あり",
        "probe_timeout": "制限時間内にHTTP応答なし",
        "stale_report": "最後の観測から30秒以上経過",
        "no_report": "観測記録なし",
    }
    current_cards = []
    for service in status_view["targets"]:
        state = service["state"]
        reason = escape(reasons.get(service["reason"], service["reason"]))
        label = escape(service["target"], quote=True)
        current_cards.append(
            f'<article data-target="{label}"><h3>{label}</h3>'
            f'<p class="state {state}">{state}</p><p>{reason}</p></article>'
        )
    cards = "".join(current_cards)
    table = "".join(
        "<tr>" + "".join(f"<td>{escape(str(item))}</td>" for item in (
            row["sequence"], row.get("target", PRIMARY_TARGET), row["state"],
            reasons.get(row["reason"], row["reason"]),
            row["observed_at"],
        )) + "</tr>"
        for row in rows
    )
    events = incident_events(rows)
    summaries = []
    for window in incident_windows(events):
        gap = window["observation_gap_seconds"]
        values = (
            window["incident_id"], window["target"], window["timeout_observed_at"],
            window["response_observed_at"] or "応答再確認なし",
            f"{gap:.3f} 秒" if gap is not None else "—",
        )
        summaries.append("<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in values) + "</tr>")
    summary_table = "".join(summaries) or '<tr><td colspan="5">タイムアウト記録なし</td></tr>'
    event_labels = {"probe_timeout": "応答タイムアウト", "probe_recovered": "HTTP応答を再確認"}
    event_list = "".join(
        f'<li data-event="{event["kind"]}">#{event["event_id"]} '
        f'{escape(event["target"])} / {event_labels[event["kind"]]} / '
        f'<time>{escape(event["observed_at"])}</time></li>'
        for event in events
    )
    refresh = '<meta http-equiv="refresh" content="2">' if run_status else ""
    status = (
        '<p><small>試験の進行: ' + escape(run_status) + ' / 2秒ごとに更新</small></p>'
        if run_status else ""
    )
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
{refresh}<title>CloudForge | 監視履歴</title>
<style>
:root {{ color-scheme: dark; font-family: system-ui,sans-serif; background: #0e1827; color: #eef5ff }}
body {{ margin: auto; padding: clamp(1rem, 4vw, 3rem); max-width: 52rem }}
header, section {{ margin-bottom: 1.5rem }}
.card {{ background: #17263b; border: 1px solid #405572; border-radius: .75rem; padding: 1rem }}
h1, h2, p {{ margin-top: 0 }} p:last-child {{ margin-bottom: 0 }}
.state {{ font-size: 1.75rem; font-weight: bold }}
.OK {{ color: #90edbd }} .DEGRADED {{ color: #ffd38a }} .UNKNOWN {{ color: #b5cadf }}
.scroll {{ overflow-x: auto }} table {{ width: 100%; border-collapse: collapse }}
th, td {{ text-align: left; padding: .6rem; border-bottom: 1px solid #405572; white-space: nowrap }}
small {{ color: #b5cadf }}
</style></head>
<body><header><h1>CloudForge</h1><p>ローカル検証 / 合成HTTPサービス</p>{status}</header>
<main>
<section class="card" data-heartbeat="{pulse_state}"><h2>監視側の定期報告</h2>
<p>{pulse_label}</p>{pulse_time}
<small>報告がない場合、監視プロセス停止と通信断は区別できません。</small></section>
<section class="card"><h2>現在の判定</h2>
{cards}
<small>ページ表示時に判定。有限回の試験結果で、常時監視ではありません。</small></section>
<section class="card"><h2>タイムアウトと回復の記録</h2>
<p>合成試験の観測履歴から再構成した記録です。外部への通知は行いません。</p>
<div class="scroll"><table><thead><tr><th scope="col">ID</th><th scope="col">対象</th>
<th scope="col">初回タイムアウト（UTC）</th><th scope="col">応答再確認（UTC）</th>
<th scope="col">観測時刻の差</th></tr></thead><tbody>{summary_table}</tbody></table></div>
<p><small>観測時刻の差は、障害が継続した実時間を示しません。</small></p>
<details><summary>個別イベント</summary><ul>{event_list or '<li>記録なし</li>'}</ul></details></section>
<section class="card"><h2>監視履歴</h2><p>観測時点の判定を記録順に表示します。</p>
<div class="scroll"><table><thead><tr><th scope="col">順番</th><th scope="col">対象</th><th scope="col">状態</th>
<th scope="col">理由</th><th scope="col">観測時刻（UTC）</th></tr></thead>
<tbody>{table or '<tr><td colspan="5">観測記録なし</td></tr>'}</tbody></table></div></section>
</main></body></html>"""


def open_dashboard(
    path: Path, port: int, *, run_status: Callable[[], str] | None = None
) -> ThreadingHTTPServer:
    read_monitor_snapshot(path)  # Refuse to start if the history file is missing or invalid.

    class Dashboard(BaseHTTPRequestHandler):
        def do_GET(self):
            expected = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != expected or self.path not in ("/", "/status.json"):
                self.send_error(404)
                return
            status = 200
            try:
                targets, rows, heartbeat = read_monitor_snapshot(path)
                now = datetime.now(timezone.utc)
                if self.path == "/status.json":
                    payload = current_status(rows, targets=targets, heartbeat=heartbeat, now=now)
                    body = json.dumps(payload).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                else:
                    body = dashboard_html(
                        rows, targets=targets, heartbeat=heartbeat, now=now,
                        run_status=run_status() if run_status else None,
                    ).encode("utf-8")
                    content_type = "text/html; charset=utf-8"
            except (sqlite3.Error, ValueError):
                # Never return stale success data or expose the DB path on a read failure.
                status = 503
                if self.path == "/status.json":
                    body = json.dumps({"error": "history_unavailable"}).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                else:
                    body = "監視履歴を読み込めません。復元後に再読み込みしてください。".encode("utf-8")
                    content_type = "text/plain; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer(("127.0.0.1", port), Dashboard)


def show_dashboard(server: ThreadingHTTPServer) -> None:
    print(f"CloudForge: http://127.0.0.1:{server.server_port}/", flush=True)
    try:
        server.serve_forever(poll_interval=0.05)
    except KeyboardInterrupt:
        pass


def serve_dashboard(path: Path, port: int) -> None:
    with open_dashboard(path, port) as server:
        show_dashboard(server)
