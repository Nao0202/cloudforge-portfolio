"""P6 semantic dashboard checks; standard library DOM and loopback fixtures only.

CSS checks inspect responsive constructs, not pixels or real browser layout.
The selected scope, observations and fictional credits are the contract, not
particular colors, tag names, CSS class names, or the serialized HTML hash.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html.parser import HTMLParser
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from apps.api.ai_budget_store import SQLiteBudget
from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record
from apps.api.scoped_dashboard import open_scoped_dashboard, scoped_dashboard_html

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr"}
CREDITS = ("limit_credits", "spent_credits", "reserved_credits",
           "uncertain_credits", "available_credits")
STAMP = "2026-01-02T03:04:05+00:00"


def clean(text):
    return " ".join(text.split())


class Element:
    def __init__(self, tag, attrs=()):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []

    def walk(self):
        yield self
        for node in self.children:
            if isinstance(node, Element):
                yield from node.walk()

    def find(self, tag=None, attr=None, value=None):
        return [n for n in self.walk() if (tag is None or n.tag == tag) and
                (attr is None or attr in n.attrs and
                 (value is None or n.attrs[attr] == value))]

    def text(self, visible=False):
        if visible and (self.tag in {"head", "style", "script", "template"} or
                        "hidden" in self.attrs):
            return ""
        children = self.children
        if visible and self.tag == "details" and "open" not in self.attrs:
            children = [c for c in children if isinstance(c, Element) and c.tag == "summary"]
        return " ".join(c.text(visible) if isinstance(c, Element) else c for c in children)


class DOM(HTMLParser):
    def __init__(self, page):
        super().__init__(convert_charrefs=True)
        self.root = Element("#document")
        self.stack = [self.root]
        self.feed(page)
        self.close()

    def handle_starttag(self, tag, attrs):
        element = Element(tag, attrs)
        self.stack[-1].children.append(element)
        if tag not in VOID:
            self.stack.append(element)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def credits(*values):
    return dict(zip(CREDITS, values))


def ai_budget(state="assigned", values=(32, 16, 0, 16, 0)):
    return {"synthetic": True, "unit": "fictional_credits", "state": state,
            "budget": credits(*values) if state == "assigned" else None}


def payload(budget=None):
    target = "project-a.dev.api"
    incident = {
        "target": target, "opening_kind": "probe_timeout", "failure_observed_at": STAMP,
        "response_observed_at": None, "observation_gap_seconds": None,
    }
    out = {
        "scope": {"project_id": "project-a", "environment_id": "dev"}, "evaluated_at": STAMP,
        "registry": {}, "targets": [
            {"target": target, "state": "DEGRADED", "reason": "timeout", "last_observed_at": STAMP},
            {"target": "project-a.dev.other", "state": "OK", "reason": "success", "last_observed_at": STAMP},
            {"target": "project-a.dev.unobserved", "state": "UNKNOWN", "reason": "no observations",
             "last_observed_at": None},
        ],
        "incidents": [incident, {**incident, "response_observed_at": "2026-01-02T03:04:06+00:00",
                                "observation_gap_seconds": 1}],
        "events": [{"target": target, "kind": "detail-event-sentinel", "observed_at": STAMP}],
        "history": [{"target": target, "state": "OK", "reason": "detail-history-sentinel", "observed_at": STAMP}],
    }
    if budget is not None:
        out["ai_budget"] = budget
    return out


class ScopedUIVisualContract(unittest.TestCase):
    def dom(self, data):
        # Rendering must not replace or mutate the dashboard data contract.
        before = json.dumps(data, sort_keys=True)
        page = scoped_dashboard_html(data)
        self.assertEqual(json.dumps(data, sort_keys=True), before)
        return DOM(page).root, page

    def assert_safe_local_markup(self, dom):
        for tag in ("script", "iframe", "object", "embed", "form", "input", "base"):
            self.assertFalse(dom.find(tag), tag)
        for node in dom.walk():
            for key, value in node.attrs.items():
                self.assertFalse(key.lower().startswith("on"), key)
                if key in {"src", "srcset", "href", "action", "poster"}:
                    self.assertFalse(re.search(r"(?i)(?:https?:|//|data:|javascript:)", value or ""))
        css = " ".join(x.text() for x in dom.find("style"))
        self.assertNotRegex(css.lower(), r"@import|@font-face|url\s*\(")

    def assert_budget(self, dom, view):
        summaries = [node for node in dom.find("article")
                     if any(clean(h.text()) == "利用可能予算" for h in node.find("h2"))]
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        summary_text = clean(summary.text(True))
        bars = summary.find(attr="role", value="img")
        if view["state"] == "assigned":
            data = view["budget"]
            self.assertRegex(summary_text, rf"(?<!\d){data['available_credits']}\s*/\s*{data['limit_credits']}(?!\d)")
            if data["limit_credits"]:
                self.assertEqual(len(bars), 1)
                accessible = bars[0].attrs.get("aria-label", "")
                for name, key in [("確定消費", "spent_credits"), ("予約中", "reserved_credits"),
                                  ("結果不明の保留", "uncertain_credits"), ("利用可能", "available_credits")]:
                    self.assertRegex(accessible, rf"{name}\s*{data[key]}(?!\d)")
            else:
                self.assertFalse(bars)
                self.assertIn("上限0", summary_text)
                self.assertIn("割合なし", summary_text)
        else:
            self.assertFalse(bars or summary.find("progress") or summary.find("meter"))
            self.assertIn("未割当" if view["state"] == "unassigned" else "不明", summary_text)
            self.assertIn("ゼロとは異なります", summary_text)
            self.assertNotRegex(summary_text, r"\d+\s*/\s*\d+|\d+\s*%")
        cards = dom.find(attr="data-budget-state", value=view["state"])
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertIn("合成AI予算", clean(card.text(True)))
        self.assertIn("架空", clean(card.text(True)))
        self.assertRegex(clean(card.text(True)), r"実料金.{0,12}(?:ありません|ではない|対象外)")
        entries = card.find(attr="data-credit")
        self.assertEqual(len(entries), len(dom.find(attr="data-credit")))
        if view["state"] == "assigned":
            self.assertEqual(len(entries), len(CREDITS))
            self.assertEqual({n.attrs["data-credit"] for n in entries}, set(CREDITS))
            for n in entries:
                number = view["budget"][n.attrs["data-credit"]]
                self.assertRegex(clean(n.text(True)), rf"(?<!\d){number:,}(?!\d)")
            self.assertIn("確定", clean(card.text(True)))
            self.assertIn("結果不明", clean(card.text(True)))
            self.assertIn("利用可能", clean(card.text(True)))
        else:
            self.assertEqual(entries, [])
            self.assertFalse(card.find("meter") or card.find("progress"))
            self.assertRegex(clean(card.text(True)), r"未割当|不明")
            self.assertNotRegex(clean(card.text(True)), r"\b\d+\s*(?:credits?|クレジット|%)")
        for n in card.walk():
            for k, v in n.attrs.items():
                if k in {"style", "value", "max", "aria-valuenow", "aria-valuemax"}:
                    self.assertNotRegex(v or "", r"(?i)(?<![a-z])(?:nan|inf(?:inity)?)(?![a-z])")

    def test_overview_and_current_states_are_explicit_text(self):
        dom, _ = self.dom(payload(ai_budget()))
        first = clean(dom.text(True))
        self.assertIn("project-a", first)
        self.assertIn("dev", first)
        self.assertIn("合成", first)
        self.assertRegex(first, r"読み取り専用|閲覧専用")
        self.assertIn("現在", first)
        self.assertIn("判定", first)
        for t in payload()["targets"]:
            nodes = dom.find(attr="data-target", value=t["target"])
            self.assertEqual(len(nodes), 1)
            content = clean(nodes[0].text(True))
            self.assertIn(t["target"], content)
            self.assertIn(t["state"], content)  # no color-only encoding
            self.assertIn(t["reason"], content)
            self.assertRegex(content, r"最終観測|観測日時|観測時刻")
            if t["last_observed_at"]:
                self.assertIn(t["last_observed_at"], content)
        self.assertRegex(first, r"(?:未回復|応答未確認)[^\d]{0,30}1\s*件?")
        self.assertRegex(first, r"(?:現在.{0,16}停止.{0,16}(?:断定|意味|示)[^。]{0,16}(?:しない|ません|ない)|停止.{0,10}(?:断定|示)[^。]{0,10}(?:しない|ません|ない))")
        self.assertNotIn("detail-history-sentinel", first)
        self.assertNotIn("detail-event-sentinel", first)
        # Unequal counts prevent an accidental "one of each" top summary.
        data = payload(ai_budget())
        data["targets"] += [
            {**data["targets"][1], "target": "project-a.dev.second-ok"},
            {**data["targets"][1], "target": "project-a.dev.third-ok"},
            {**data["targets"][2], "target": "project-a.dev.second-unknown"},
        ]
        dom, _ = self.dom(data)
        overview = [node for node in dom.find("article")
                    if any(clean(h.text()) == "現在の観測" for h in node.find("h2"))]
        self.assertEqual(len(overview), 1)
        visible = clean(overview[0].text(True))
        self.assertRegex(visible, r"6\s*対象")
        for label,count in (("OK",3),("DEGRADED",1),("UNKNOWN",2)):
            self.assertRegex(visible, rf"{label}\s*{count}(?!\d)")

    def test_details_default_closed_and_history_remains_accessible(self):
        dom, _ = self.dom(payload(ai_budget()))
        sections = dom.find("details")
        self.assertGreaterEqual(len(sections), 2)
        for node in sections:
            self.assertNotIn("open", node.attrs)
            summaries = node.find("summary")
            self.assertTrue(summaries and clean(summaries[0].text()))
        folded = " ".join(x.text() for x in sections)
        self.assertIn("detail-history-sentinel", folded)
        self.assertIn("detail-event-sentinel", folded)
        self.assertIn("2026-01-02T03:04:06+00:00", folded)

    def test_assigned_exhaustion_and_independent_available_values(self):
        for v in [(32,16,0,16,0), (48,0,0,0,48), (64,3,16,16,29)]:
            with self.subTest(values=v):
                data = ai_budget(values=v)
                dom, _ = self.dom(payload(data))
                self.assert_budget(dom, data)

    def test_missing_unassigned_zero_and_legacy_no_fabrication(self):
        for state in ("unassigned", "unknown"):
            with self.subTest(state=state):
                data = ai_budget(state)
                dom, _ = self.dom(payload(data))
                self.assert_budget(dom, data)
        data = ai_budget(values=(0,0,0,0,0))
        dom, _ = self.dom(payload(data))
        self.assert_budget(dom, data)
        dom, _ = self.dom(payload())
        self.assertFalse(dom.find(attr="data-credit") or dom.find(attr="data-budget-state"))
        self.assertNotIn("合成AI予算", dom.text())

    def test_escaping_and_no_external_or_write_controls(self):
        data = payload(ai_budget())
        injection = '<script id="injected">x</script>&"\''
        data["scope"]["project_id"] = injection
        data["targets"][0]["target"] = injection
        data["targets"][0]["reason"] = injection
        data["incidents"][0]["opening_kind"] = injection
        data["events"][0]["kind"] = injection
        data["history"][0]["reason"] = injection
        dom, page = self.dom(data)
        self.assertIn(injection, dom.text())
        self.assertFalse(dom.find(attr="id", value="injected"))
        self.assertNotIn(injection, page)
        self.assertIn("&lt;script", page)
        self.assert_safe_local_markup(dom)

    def test_responsive_and_accessibility_static_support_not_pixel_proof(self):
        dom, _ = self.dom(payload(ai_budget()))
        viewport = dom.find("meta", "name", "viewport")
        self.assertEqual(len(viewport), 1)
        self.assertIn("width=device-width", viewport[0].attrs.get("content", "").replace(" ", ""))
        self.assertTrue(dom.find("main") and dom.find("h1"))
        self.assertEqual(dom.find("html")[0].attrs.get("lang"), "ja")
        css = " ".join(x.text() for x in dom.find("style"))
        self.assertRegex(css, r"overflow-x\s*:\s*auto")
        # Fluid sizing and explicit responsive support; browser execution is separate.
        self.assertRegex(css, r"@media\s*[^{}]*\b(?:max-width|min-width)|(?:grid-template-columns\s*:[^;]*?(?:auto-fit|auto-fill|minmax))")
        self.assertRegex(css, r"overflow-wrap\s*:\s*(?:anywhere|break-word)|word-break\s*:\s*break-word")
        self.assertRegex(css, r":focus-visible")
        # Tables scroll within labeled keyboard-focusable regions rather
        # than forcing the whole mobile viewport wider.
        regions = dom.find(attr="role", value="region")
        table_regions = [node for node in regions if node.find("table")]
        self.assertEqual(len(table_regions), len(dom.find("table")))
        for node in table_regions:
            self.assertEqual(node.attrs.get("tabindex"), "0")
            self.assertTrue(node.attrs.get("aria-label"))
        self.assert_safe_local_markup(dom)

    def test_real_loopback_html_json_cli_scope_and_readonly(self):
        with TemporaryDirectory(prefix="cf-p6-ui-") as path:
            root = Path(path)
            db, budget, missing = root/"monitor.sqlite",root/"budget",root/"absent"
            scopes = [("project-a","dev","primary"), ("project-b","dev","reference"),
                      ("project-c","staging","reference")]
            create_history(db, manifest={"version":1,"services":[
                {"project_id":p,"environment_id":e,"local_service_id":"api","fixture":f}
                for p,e,f in scopes]})
            now = datetime.now(timezone.utc)
            for p,e,_ in scopes:
                # Deterministic stale failure A; fresh successes B/C.
                at = now-timedelta(seconds=60) if p=="project-a" else now
                record(db, Report(Outcome.TIMEOUT if p=="project-a" else Outcome.SUCCESS,at,at),
                       target=f"{p}.{e}.api")
            init = subprocess.run([sys.executable,"-B","-m","apps.api.scope_budget_registry",
                "init",str(db),str(budget),"--allocation","project-a:dev:32",
                "--allocation","project-b:dev:48"],capture_output=True,text=True,timeout=15)
            self.assertEqual(init.returncode,0,init.stderr)
            reg=json.loads((budget/"registry.json").read_text())
            binding=next(x for x in reg["bindings"] if x["project_id"]=="project-a")
            ledger=SQLiteBudget(budget/"project-a.dev"/"budget.sqlite",32,
                ownership=("project-a","dev",reg["registry_id"]),expected_identity=binding["identity"])
            ledger.finish(ledger.reserve("fast"),200,{"attempts":1,"duration_ms":1,
                "status":"ok","usage":{"input_tokens":8,"output_tokens":4}})
            ledger.finish(ledger.reserve("fast"),504,{"attempts":1,"duration_ms":1,
                "status":"timeout","usage":None})
            def evidence():
                result = {}
                for item in [root,*sorted(root.rglob("*"))]:
                    st=item.lstat()
                    result[str(item.relative_to(root))]=(st.st_dev,st.st_ino,st.st_mode,
                        st.st_size,st.st_mtime_ns,sha256(item.read_bytes()).hexdigest() if item.is_file() else None)
                return result
            before=evidence()
            for project,env,selected,view in [
                ("project-a","dev",budget,ai_budget()),
                ("project-b","dev",budget,ai_budget(values=(48,0,0,0,48))),
                ("project-c","staging",budget,ai_budget("unassigned")),
                ("project-a","dev",missing,ai_budget("unknown"))]:
                with self.subTest(project=project,state=view["state"]):
                    with open_scoped_dashboard(db,0,project_id=project,environment_id=env,budget_root=selected) as server:
                        thread=Thread(target=server.serve_forever,kwargs={"poll_interval":.05},daemon=True)
                        thread.start()
                        def fetch(path, method="GET", host=None):
                            with closing(HTTPConnection("127.0.0.1",server.server_port,timeout=4)) as conn:
                                conn.request(method,path,headers={"Host":host} if host else {})
                                with conn.getresponse() as response:
                                    return response.status,dict((k.lower(),v) for k,v in response.getheaders()),response.read()
                        try:
                            status,headers,body=fetch("/status.json")
                            self.assertEqual(status,200)
                            result=json.loads(body)
                            self.assertEqual(set(result), {"scope","evaluated_at","registry","targets",
                                "history","events","incidents","ai_budget"})
                            self.assertEqual(result["scope"],{"project_id":project,"environment_id":env})
                            self.assertEqual(result["ai_budget"],view)
                            cli=subprocess.run([sys.executable,"-B","-m","apps.api.synthetic_monitor",
                                "scope-status",str(db),"--project",project,"--environment",env,
                                "--budget-root",str(selected)],capture_output=True,text=True,timeout=10,check=True)
                            raw=json.loads(cli.stdout)
                            for key in ("scope","registry","history","events","incidents","ai_budget"):
                                self.assertEqual(result[key],raw[key])
                            self.assertEqual(len(result["incidents"]),int(project=="project-a"))
                            if project=="project-a":
                                self.assertEqual(result["targets"][0]["state"],"UNKNOWN")
                                self.assertIsNone(result["incidents"][0]["response_observed_at"])
                            status,html_headers,page=fetch("/")
                            self.assertEqual(status,200)
                            for h in (headers,html_headers):
                                self.assertEqual(h["cache-control"],"no-store")
                                self.assertEqual(h["x-content-type-options"],"nosniff")
                                self.assertIn("default-src 'none'",h["content-security-policy"])
                                self.assertIn("frame-ancestors 'none'",h["content-security-policy"])
                            dom=DOM(page.decode()).root
                            self.assert_budget(dom,view)
                            self.assert_safe_local_markup(dom)
                            self.assertIn(project,dom.text(True))
                            hidden={p for p,_,_ in scopes}-{project}
                            for marker in hidden|{str(root),reg["registry_id"],binding["identity"]}:
                                self.assertNotIn(marker.encode(),page)
                                self.assertNotIn(marker.encode(),body)
                            self.assertEqual(fetch("/status.json?scope=project-b")[0],404)
                            self.assertEqual(fetch("/status.json",host="localhost:1234")[0],404)
                            self.assertEqual(fetch("/",method="POST")[0],404)
                        finally:
                            server.shutdown()
                            thread.join(timeout=5)
                            self.assertFalse(thread.is_alive())
            self.assertEqual(evidence(),before)
            self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
