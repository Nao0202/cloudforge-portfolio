"""Loopback-only, read-only dashboard for CloudForge's synthetic monitor."""
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3

from .observation import Outcome, Report, assess
from .observation_history import MAX_AGE, read_history


def dashboard_html(rows: list[dict], *, now: datetime) -> str:
    last = rows[-1] if rows else None
    report = Report(
        Outcome(last["outcome"]), datetime.fromisoformat(last["observed_at"]),
        datetime.fromisoformat(last["received_at"]),
    ) if last else None
    current = assess(report, now=now, max_age=MAX_AGE)
    reasons = {
        "probe_succeeded": "HTTP応答あり",
        "probe_timeout": "制限時間内にHTTP応答なし",
        "stale_report": "最後の観測から30秒以上経過",
        "no_report": "観測記録なし",
    }
    table = "".join(
        "<tr>" + "".join(f"<td>{escape(str(item))}</td>" for item in (
            row["sequence"], row["state"], reasons.get(row["reason"], row["reason"]),
            row["observed_at"],
        )) + "</tr>"
        for row in rows
    )
    state = current.state.value
    reason = escape(reasons.get(current.reason, current.reason))
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>CloudForge | 監視履歴</title>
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
<body><header><h1>CloudForge</h1><p>ローカル検証 / 合成HTTPサービス</p></header>
<main>
<section class="card"><h2>現在の判定</h2>
<p class="state {state}">{state}</p><p>{reason}</p>
<small>ページ表示時に判定。試験は一回のみで、常時監視ではありません。</small></section>
<section class="card"><h2>監視履歴</h2><p>観測時点の判定を記録順に表示します。</p>
<div class="scroll"><table><thead><tr><th scope="col">順番</th><th scope="col">状態</th>
<th scope="col">理由</th><th scope="col">観測時刻（UTC）</th></tr></thead>
<tbody>{table or '<tr><td colspan="4">観測記録なし</td></tr>'}</tbody></table></div></section>
</main></body></html>"""


def serve_dashboard(path: Path, port: int) -> None:
    read_history(path)  # Refuse to start if the history file is missing or invalid.

    class Dashboard(BaseHTTPRequestHandler):
        def do_GET(self):
            expected = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != expected or self.path != "/":
                self.send_error(404)
                return
            try:
                body = dashboard_html(
                    read_history(path), now=datetime.now(timezone.utc)
                ).encode("utf-8")
            except (sqlite3.Error, ValueError):
                self.send_error(503, "History unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", port), Dashboard) as server:
        print(f"CloudForge: http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
