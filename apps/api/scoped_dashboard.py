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


def _budget_bar(budget: dict) -> str:
    # Inline style is numeric-only, derived from a validated budget. Do not
    # draw a ratio for zero limits, missing data or inconsistent amounts.
    values = [budget[key] for key in CREDITS]
    if (any(type(value) is not int or not 0 <= value <= MAX_BUDGET for value in values)
            or values[0] <= 0 or values[0] != sum(values[1:])):
        return ""
    parts = ("spent", "reserved", "uncertain", "available")
    amounts = "、".join(f"{label} {value}" for label, value in zip(
        ("確定消費", "予約中", "結果不明の保留", "利用可能"), values[1:]))
    segments = "".join(
        f'<span class="segment {part}" style="flex-grow:{value}" aria-hidden="true"></span>'
        for part, value in zip(parts, values[1:]) if value > 0
    )
    return (f'<div class="budget-bar" role="img" aria-label="{_e(amounts)}">'
            f'{segments}</div>')


def _budget_summary(view: dict) -> str:
    state = view["state"]
    if state == "assigned":
        budget = view["budget"]
        available, limit = budget["available_credits"], budget["limit_credits"]
        note = "上限0の割当（割合なし）" if limit == 0 else "架空 credits / 上限"
        return (f'<article class="metric"><h2>利用可能予算</h2>'
                f'<p class="metric-value">{_e(available)} <span>/ {_e(limit)}</span></p>'
                f'<small>{_e(note)}</small>{_budget_bar(budget)}</article>')
    labels = {"unassigned": ("未割当", "この所属への予算割当なし"),
              "unknown": ("不明", "予算の読み取り結果を確認できません")}
    label, note = labels[state]
    return (f'<article class="metric"><h2>利用可能予算</h2>'
            f'<p class="metric-value muted-value">{_e(label)}</p>'
            f'<small>{_e(note)}。ゼロとは異なります。</small></article>')


def _budget_card(view: dict) -> str:
    state = view["state"]
    labels = {"assigned": "割当済み", "unassigned": "未割当", "unknown": "不明"}
    if state == "assigned":
        labels_by_key = {
            "limit_credits": "上限", "spent_credits": "確定消費", "reserved_credits": "予約中",
            "uncertain_credits": "結果不明の保留", "available_credits": "利用可能",
        }
        classes = ("limit", "spent", "reserved", "uncertain", "available")
        values = "".join(
            f'<div class="credit-row {kind}"><dt>{_e(labels_by_key[key])}</dt>'
            f'<dd data-credit="{_e(key)}">{_e(view["budget"][key])}</dd></div>'
            for key, kind in zip(CREDITS, classes)
        )
        zero = ('<p class="subtle">上限0の割当です。割合表示はありません。</p>'
                if view["budget"]["limit_credits"] == 0 else "")
        details = f'<dl class="credits">{values}</dl>{zero}'
    else:
        description = ("この所属には予算が割り当てられていません。" if state == "unassigned"
                       else "予算を読み取れません。台帳を再作成・修復しません。")
        details = (f'<div class="empty-box"><p>{_e(description)}</p>'
                   '<small>利用可能額は確認できません。</small></div>')
    return (f'<section class="card" data-budget-state="{_e(state)}"><h2>合成AI予算</h2>'
            f'<p class="subtle">{_e(labels[state])} ({_e(state)})</p>{details}'
            '<small>架空 credits (fictional_credits)。実料金ではありません。'
            '監視とは別の読み取り時点で、再読み込み時に確認します。</small></section>')


def scoped_dashboard_html(payload: dict) -> str:
    scope = payload["scope"]
    targets = payload["targets"]
    state_counts = tuple((state, sum(item["state"] == state for item in targets))
                         for state in ("OK", "DEGRADED", "UNKNOWN"))
    state_summary = "".join(
        f'<li><span class="status-label {state}">{state}</span> <strong>{count}</strong></li>'
        for state, count in state_counts
    )
    reasons = {
        "probe_succeeded": "応答を確認",
        "probe_timeout": "タイムアウトを観測",
        "probe_http_503": "HTTP 503 を観測",
        "no_report": "未観測",
        "stale_report": "観測期限切れ",
        "invalid_timestamp": "観測時刻が不正",
        "invalid_timestamp_order": "観測時刻の順序が不正",
        "unsupported_outcome": "観測結果を判定できない",
    }
    cards = "".join(
        f'<article data-target="{_e(item["target"])}"><h3>{_e(item["target"])}</h3>'
        f'<p class="state {_e(item["state"])}">{_e(item["state"])}</p>'
        f'<p class="reason">{_e(reasons.get(item["reason"], item["reason"]))}</p>'
        f'<small>{_e(item["reason"])}</small>'
        f'<p class="last-observed"><small>最終観測: {_e(item["last_observed_at"])}</small></p></article>'
        for item in targets
    ) or '<p class="empty-box">観測対象なし</p>'
    incidents = payload["incidents"]
    unresolved = [item for item in incidents if item["response_observed_at"] is None]
    incident_columns = ("target", "opening_kind", "failure_observed_at", "response_observed_at", "observation_gap_seconds")
    event_columns = ("target", "kind", "observed_at")
    history_columns = ("target", "state", "reason", "observed_at")
    budget = payload.get("ai_budget")
    budget_summary = _budget_summary(budget) if budget is not None else ""
    budget_card = _budget_card(budget) if budget is not None else ""
    overview = "overview has-budget" if budget is not None else "overview"
    body_layout = "detail-grid has-budget" if budget is not None else "detail-grid"
    incident_header = "<tr><th>対象</th><th>異常種類</th><th>異常観測</th><th>HTTP 200 再確認</th><th>観測時刻差(秒)</th></tr>"
    return f'''<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CloudForge | 事業別監視</title><style>
:root {{ color-scheme: light; font-family: system-ui,"Hiragino Sans","Yu Gothic",Meiryo,sans-serif; background:#f3f6fa; color:#152940; line-height:1.55 }}
*, *::before, *::after {{ box-sizing:border-box }}
body {{ margin:0; min-width:0 }}
.wrap {{ width:100%; max-width:76rem; margin-inline:auto; padding:0 clamp(1rem,3vw,2.5rem); min-width:0 }}
header {{ background:#142b45; color:#f9fbff; border-bottom:4px solid #3478ad; padding:1.4rem 0 1.6rem }}
.brand {{ font-size:1.12rem; font-weight:800; letter-spacing:.03em; margin-bottom:.55rem }}
h1,h2,h3,p,dl {{ margin:0 }}
h1,h2,h3,p,small,dd,dt {{ overflow-wrap:anywhere }}
h1 {{ font-size:clamp(1.35rem,3vw,1.9rem); line-height:1.25; margin-bottom:.8rem }}
h2 {{ font-size:1rem; font-weight:750; margin-bottom:.7rem }}
h3 {{ font-size:.95rem; line-height:1.45; margin-bottom:.55rem }}
header .scope {{ display:flex; flex-wrap:wrap; gap:.35rem 1.5rem; align-items:baseline; margin-bottom:.7rem }}
header .scope strong {{ font-weight:700 }}
header small {{ display:block; color:#dce8f5; font-size:.8rem }}
header .badge {{ display:inline-block; padding:.18rem .6rem; margin-bottom:.6rem; font-size:.76rem; font-weight:700; border:1px solid #a5c0dc; border-radius:1rem; color:#ecf5ff }}
main {{ padding-block:1.25rem 2rem!important }}
.section-heading {{ font-size:1.05rem; margin:.1rem 0 .65rem }}
.overview,.detail-grid {{ display:grid; gap:.85rem; min-width:0; margin-bottom:1rem }}
.overview {{ grid-template-columns:repeat(2,minmax(0,1fr)) }}
.overview.has-budget {{ grid-template-columns:repeat(3,minmax(0,1fr)) }}
.detail-grid {{ grid-template-columns:minmax(0,1fr) }}
.detail-grid.has-budget {{ grid-template-columns:minmax(0,1.22fr) minmax(0,1fr) }}
.card,.metric {{ background:#fff; border:1px solid #d4dee9; border-radius:.75rem; padding:clamp(.85rem,2vw,1.25rem); min-width:0; box-shadow:0 2px 6px #182f4c0a }}
.metric h2 {{ color:#43566e; font-size:.88rem }}
.metric-value {{ font-size:clamp(1.7rem,4vw,2.35rem); line-height:1.2; font-weight:800; letter-spacing:-.025em; margin:.2rem 0 .35rem; font-variant-numeric:tabular-nums }}
.metric-value span {{ font-size:.88rem; color:#51657b; font-weight:600; letter-spacing:0 }}
.muted-value {{ font-size:1.6rem }}
small,.subtle {{ color:#51657b; font-size:.8rem; line-height:1.5 }}
.subtle {{ margin-bottom:.6rem }}
.metric small {{ display:block }}
.state-list {{ list-style:none; margin:.7rem 0 0; padding:0; display:flex; flex-wrap:wrap; gap:.3rem .7rem; font-size:.8rem }}
.state-list li {{ display:flex; align-items:center; gap:.25rem }}
.status-label,.state {{ display:inline-block; font-weight:800; white-space:normal; border:1px solid currentColor; padding:.08rem .42rem; border-radius:.3rem; line-height:1.45 }}
.OK {{ color:#19633e; background:#e8f7ee }}
.DEGRADED {{ color:#805000; background:#fff2d3 }}
.UNKNOWN {{ color:#475569; background:#f0f3f8 }}
.DOWN {{ color:#a32d2d; background:#fff0f0 }}
article[data-target] {{ border:1px solid #e0e7ef; border-radius:.55rem; padding:.8rem; margin:.65rem 0; min-width:0; background:#fafcfe }}
.state {{ font-size:.83rem; margin-bottom:.5rem }}
.reason {{ font-size:.9rem; font-weight:600 }}
.last-observed {{ margin-top:.45rem }}
.budget-bar {{ display:flex; gap:0; border:1px solid #cbd6e2; border-radius:.25rem; overflow:hidden; height:.6rem; margin-top:.75rem; min-width:0; background:#f0f3f7 }}
.segment {{ flex-basis:0; min-width:0 }}
.segment.spent,.credit-row.spent dt::before {{ background:#2e659f }}
.segment.reserved,.credit-row.reserved dt::before {{ background:#6256a7 }}
.segment.uncertain,.credit-row.uncertain dt::before {{ background:#da922a }}
.segment.available,.credit-row.available dt::before {{ background:#abdfbe }}
.credits {{ margin:.5rem 0 .8rem; font-size:.88rem }}
.credit-row {{ display:flex; justify-content:space-between; align-items:baseline; gap:.8rem; padding:.5rem 0; border-top:1px solid #e0e7ef; min-width:0 }}
.credit-row dt {{ min-width:0 }}
.credit-row:not(.limit) dt::before {{ content:""; display:inline-block; width:.65rem; height:.65rem; border-radius:.15rem; margin-right:.45rem; border:1px solid #8293a5 }}
.credit-row dd {{ font-weight:750; font-variant-numeric:tabular-nums; margin:0; text-align:right }}
.empty-box {{ background:#f4f7fa; color:#43566e; border-radius:.45rem; padding:.75rem; font-size:.88rem; margin:.6rem 0 }}
.incidents,.history-card {{ margin-bottom:1rem }}
.scroll {{ width:100%; min-width:0; max-width:100%; overflow-x:auto; border:1px solid #e0e7ef; border-radius:.45rem; margin:.6rem 0 .75rem }}
table {{ min-width:38rem; width:100%; border-collapse:collapse; font-size:.83rem; color:#20354b }}
th,td {{ text-align:left; padding:.6rem; border-bottom:1px solid #e0e7ef; white-space:nowrap }}
th {{ background:#eef3f8; font-weight:750 }}
tr:last-child td {{ border-bottom:none }}
details {{ border-top:1px solid #dfe7ef; margin-top:.6rem; min-width:0 }}
summary {{ cursor:pointer; padding:.75rem .15rem; font-size:.9rem; font-weight:650 }}
:focus-visible {{ outline:3px solid #1469a3; outline-offset:3px }}
@media(max-width:48rem) {{
  .overview,.overview.has-budget,.detail-grid.has-budget {{ grid-template-columns:minmax(0,1fr) }}
  header {{ padding:1.1rem 0 1.25rem }}
  .metric h2 {{ margin-bottom:.25rem }}
}}
</style></head><body><header><div class="wrap"><p class="brand">CloudForge</p><h1>事業別監視</h1>
<span class="badge">ローカル合成 / 読み取り専用</span>
<div class="scope"><p>事業: <strong>{_e(scope["project_id"])}</strong></p><p>環境: <strong>{_e(scope["environment_id"])}</strong></p></div>
<small>固定scopeの合成試験 / 評価時刻: {_e(payload["evaluated_at"])} UTC</small>
<small>オーナー向けの論理的な絞り込みです。アクセス認可や実サービス監視ではありません。</small></div></header>
<main class="wrap"><h2 class="section-heading">運用サマリー</h2><div class="{overview}">
<article class="metric"><h2>現在の観測</h2><p class="metric-value">{len(targets)} <span>対象</span></p>
<ul class="state-list">{state_summary}</ul><small>判定は観測の鮮度に基づきます。</small></article>
{budget_summary}
<article class="metric"><h2>応答未確認の異常</h2><p class="metric-value">{len(unresolved)} <span>件</span></p>
<small>異常後の応答未確認。現在停止を断定しません。</small></article>
</div>
<div class="{body_layout}"><section class="card"><h2>現在の判定</h2>{cards}<small>観測記録は再読み込み時に評価します。</small></section>{budget_card}</div>
<section class="card incidents"><h2>応答未確認の異常: {len(unresolved)} 件</h2>
<div class="scroll" role="region" aria-label="応答未確認の異常一覧" tabindex="0"><table><thead>{incident_header}</thead><tbody>{_table_rows(unresolved, incident_columns, "未確認の異常記録なし")}</tbody></table></div>
<p><small>未確認は異常後のHTTP 200観測がないことを示し、現在の停止を断定しません。</small></p>
<details><summary>異常と回復の全記録 ({len(incidents)})</summary><div class="scroll" role="region" aria-label="異常と回復の全記録" tabindex="0"><table><thead>{incident_header}</thead><tbody>{_table_rows(incidents, incident_columns, "異常記録なし")}</tbody></table></div></details>
<small>観測時刻差は実際の障害継続時間ではありません。</small></section>
<section class="card history-card"><h2>履歴とイベント</h2><details><summary>個別イベント ({len(payload["events"])})</summary><div class="scroll" role="region" aria-label="個別イベント" tabindex="0"><table><thead><tr><th>対象</th><th>種類</th><th>観測時刻</th></tr></thead><tbody>{_table_rows(payload["events"], event_columns, "イベントなし")}</tbody></table></div></details>
<details><summary>観測履歴 ({len(payload["history"])})</summary><div class="scroll" role="region" aria-label="観測履歴" tabindex="0"><table><thead><tr><th>対象</th><th>状態</th><th>理由</th><th>観測時刻</th></tr></thead><tbody>{_table_rows(payload["history"], history_columns, "観測記録なし")}</tbody></table></div></details>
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
