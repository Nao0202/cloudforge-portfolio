"""Read-only synthetic per-scope dashboard; not a tenant authorization boundary."""
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3

from .observation_history import incident_events, incident_windows, read_scoped_snapshot
from .observation_status import current_status
from .ai_budget import MAX_BUDGET
from .scope_budget_registry import scoped_budget_status, CREDITS


def _budget_view(path, budget_root, project_id, environment_id) -> dict:
    unknown = {"synthetic": True, "unit": "fictional_credits", "state": "unknown", "budget": None}
    try:
        result = scoped_budget_status(path, budget_root, project_id, environment_id)
        scope = {"project_id": project_id, "environment_id": environment_id}
        if result["synthetic"] is not True or result["unit"] != "fictional_credits" or result["scope"] != scope:
            return unknown
        state, budget = result["state"], result["budget"]
        if state == "unassigned" and budget is None:
            return {**unknown, "state": "unassigned"}
        if state != "assigned" or type(budget) is not dict or set(budget) != set(CREDITS):
            return unknown
        values = {key: budget[key] for key in CREDITS}
        if (any(type(value) is not int or not 0 <= value <= MAX_BUDGET for value in values.values()) or
                values["limit_credits"] != sum(values[key] for key in CREDITS[1:])):
            return unknown
        return {**unknown, "state": "assigned", "budget": values}
    except (OSError, sqlite3.Error, RuntimeError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        # Optional budget read failures never replace a valid monitoring snapshot.
        # Do not serialize the exception or any internal registry metadata.
        return unknown


def scoped_status_payload(path: Path, project_id: str, environment_id: str, *, now=None,
                          budget_root: Path | None = None) -> dict:
    targets, rows, registry = read_scoped_snapshot(path, project_id, environment_id)
    status = current_status(rows, targets=targets, heartbeat=None,
                            now=now if now is not None else datetime.now(timezone.utc))
    events = incident_events(rows)
    payload = {
        "scope": {"project_id": project_id, "environment_id": environment_id},
        "evaluated_at": status["evaluated_at"],
        "registry": registry, "targets": status["targets"], "history": rows,
        "events": events, "incidents": incident_windows(events),
    }
    if budget_root is not None:
        payload["ai_budget"] = _budget_view(path, budget_root, project_id, environment_id)
    return payload


def _e(value) -> str:
    return escape(str(value if value is not None else "—"), quote=True)


def _table_rows(rows, columns, empty: str) -> str:
    return "".join("<tr>" + "".join(f"<td>{_e(row.get(key))}</td>" for key in columns) + "</tr>"
                   for row in rows) or f'<tr><td colspan="{len(columns)}">{_e(empty)}</td></tr>'


def _budget_card(view: dict) -> str:
    state = view["state"]
    labels = {"assigned": "割当済み", "unassigned": "未割当", "unknown": "不明"}
    if state == "assigned":
        labels_by_key = {
            "limit_credits": "上限", "spent_credits": "確定消費", "reserved_credits": "予約中",
            "uncertain_credits": "結果不明の保留", "available_credits": "利用可能",
        }
        values = "".join(f'<dt>{_e(labels_by_key[key])}</dt>'
                         f'<dd data-credit="{_e(key)}">{_e(view["budget"][key])}</dd>'
                         for key in CREDITS)
        details = f"<dl>{values}</dl>"
    else:
        details = "<p>利用可能額は確認できません。</p>"
    return (f'\n<section class="card" data-budget-state="{_e(state)}"><h2>合成AI予算</h2>'
            f'<p>{_e(labels[state])} ({_e(state)})</p>{details}'
            '<small>架空 credits (fictional_credits)。実料金ではありません。'
            '監視とは別の読み取り時点で、再読み込み時に確認します。</small></section>')


def scoped_dashboard_html(payload: dict) -> str:
    scope = payload["scope"]
    cards = "".join(
        f'<article data-target="{_e(item["target"])}"><h3>{_e(item["target"])}</h3>'
        f'<p class="state {_e(item["state"])}">{_e(item["state"])}</p>'
        f'<p>{_e(item["reason"])}</p><small>最終観測: {_e(item["last_observed_at"])}</small></article>'
        for item in payload["targets"]
    )
    incidents = payload["incidents"]
    unresolved = [item for item in incidents if item["response_observed_at"] is None]
    incident_columns = ("target", "opening_kind", "failure_observed_at", "response_observed_at", "observation_gap_seconds")
    event_columns = ("target", "kind", "observed_at")
    history_columns = ("target", "state", "reason", "observed_at")
    budget_card = _budget_card(payload["ai_budget"]) if "ai_budget" in payload else ""
    incident_header = "<tr><th>対象</th><th>異常種類</th><th>異常観測</th><th>HTTP 200 再確認</th><th>観測時刻差(秒)</th></tr>"
    return f'''<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CloudForge | 事業別監視</title><style>
:root {{ color-scheme: dark; font-family: system-ui,sans-serif; background: #0e1827; color: #eef5ff }}
body {{ margin: auto; padding: clamp(1rem,4vw,3rem); max-width: 52rem }}
header, section {{ margin-bottom: 1.5rem }}
.card, article {{ background: #17263b; border: 1px solid #405572; border-radius: .75rem; padding: 1rem }}
h1,h2,h3,p {{ margin-top: 0; overflow-wrap: anywhere }} article {{ margin-top: .75rem }}
.state {{ font-size: 1.75rem; font-weight: bold; margin-bottom: .5rem }}
.OK {{ color: #90edbd }} .DEGRADED {{ color: #ffd38a }} .UNKNOWN {{ color: #b5cadf }} .DOWN {{ color: #ffa3a3 }}
.scroll {{ overflow-x: auto }} table {{ width:100%; border-collapse:collapse }}
th,td {{ text-align:left; padding:.6rem; border-bottom:1px solid #405572; white-space:nowrap }}
small {{ color: #b5cadf }} summary {{ cursor:pointer; padding:.5rem 0 }}
</style></head><body><header><h1>CloudForge | 事業別監視</h1>
<p>事業: <strong>{_e(scope["project_id"])}</strong> / 環境: <strong>{_e(scope["environment_id"])}</strong></p>
<p><small>固定scopeの合成試験 / 評価時刻: {_e(payload["evaluated_at"])} UTC</small></p>
<small>オーナー向けの論理的な絞り込みです。アクセス認可や実サービス監視ではありません。</small></header>
<main><section class="card"><h2>現在の判定</h2>{cards}<small>観測記録は再読み込み時に評価します。</small></section>{budget_card}
<section class="card"><h2>応答未確認の異常: {len(unresolved)} 件</h2>
<div class="scroll"><table><thead>{incident_header}</thead><tbody>{_table_rows(unresolved, incident_columns, "未確認の異常記録なし")}</tbody></table></div>
<p><small>未確認は異常後のHTTP 200観測がないことを示し、現在の停止を断定しません。</small></p>
<details><summary>異常と回復の全記録 ({len(incidents)})</summary><div class="scroll"><table><thead>{incident_header}</thead><tbody>{_table_rows(incidents, incident_columns, "異常記録なし")}</tbody></table></div></details>
<small>観測時刻差は実際の障害継続時間ではありません。</small></section>
<section class="card"><details><summary>個別イベント ({len(payload["events"])})</summary><div class="scroll"><table><thead><tr><th>対象</th><th>種類</th><th>観測時刻</th></tr></thead><tbody>{_table_rows(payload["events"], event_columns, "イベントなし")}</tbody></table></div></details>
<details><summary>観測履歴 ({len(payload["history"])})</summary><div class="scroll"><table><thead><tr><th>対象</th><th>状態</th><th>理由</th><th>観測時刻</th></tr></thead><tbody>{_table_rows(payload["history"], history_columns, "観測記録なし")}</tbody></table></div></details>
</section></main></body></html>'''


def open_scoped_dashboard(path: Path, port: int, *, project_id: str, environment_id: str,
                          budget_root: Path | None = None) -> ThreadingHTTPServer:
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    path = path.absolute()
    budget_root = budget_root.absolute() if budget_root is not None else None
    scoped_status_payload(path, project_id, environment_id, budget_root=budget_root)  # Validate before binding.

    class ScopedDashboard(BaseHTTPRequestHandler):
        server_version = "CloudForge"
        sys_version = ""

        def log_message(self, *args):
            pass

        def _respond(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def send_error(self, code, message=None, explain=None):
            # No untrusted path, request syntax, or Host reflection in errors.
            self._respond(404, b"Not found", "text/plain; charset=utf-8")

        def do_GET(self):
            expected = f"127.0.0.1:{self.server.server_port}"
            request = self.requestline.split()
            if (len(request) != 3 or request[1] not in ("/", "/status.json")
                    or self.path != request[1] or self.headers.defects
                    or self.headers.get_all("Host") != [expected]):
                self.send_error(404)
                return
            is_json = self.path == "/status.json"
            try:
                payload = scoped_status_payload(path, project_id, environment_id, budget_root=budget_root)
                if is_json:
                    body = json.dumps(payload).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                else:
                    body = scoped_dashboard_html(payload).encode("utf-8")
                    content_type = "text/html; charset=utf-8"
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError):
                if is_json:
                    self._respond(503, b'{"error":"history_unavailable"}', "application/json; charset=utf-8")
                else:
                    self._respond(503, "監視履歴を読み込めません。".encode("utf-8"), "text/plain; charset=utf-8")
                return
            self._respond(200, body, content_type)

    return ThreadingHTTPServer(("127.0.0.1", port), ScopedDashboard)
