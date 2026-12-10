"""礼物运营策略线本地服务：python3 server.py，然后打开 http://localhost:8794

只读礼物日报，只输出礼物运营建议，只回填礼物生产 Agent（gift-agent-mvp）。和投放线（adloop-mvp）互不读取数据。
"""
import json
import os
import re
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import analytics
import importer
import strategy
from common import CFG, MARKETS, ROOT, SAMPLES, TAXONOMY, TIERS, all_gifts, db, init_db, llm_available, tier_range

WEB = os.path.join(ROOT, "web")


def gifts_view():
    conn = db()
    try:
        g = all_gifts(conn, include_sim=True)
    finally:
        conn.close()
    return sorted(g.values(), key=lambda x: x["gift_id"], reverse=True)


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        p = u.path
        try:
            if p == "/":
                with open(os.path.join(WEB, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if p.startswith("/samples/"):
                name = os.path.basename(urllib.parse.unquote(p))
                path = os.path.join(SAMPLES, name)
                if not os.path.isfile(path):
                    return self._send(404, {"error": "没有这个文件"})
                with open(path, "rb") as f:
                    return self._send(200, f.read(), "text/csv; charset=utf-8")
            if p == "/api/meta":
                return self._send(200, {"taxonomy": TAXONOMY, "tiers": [{"name": t, "range": tier_range(t)} for t in TIERS],
                                        "markets": MARKETS, "llm": llm_available(),
                                        "gift_agent_url": CFG["gift_agent_url"],
                                        "samples": sorted(os.listdir(SAMPLES)) if os.path.isdir(SAMPLES) else [],
                                        "cfg": {k: CFG[k] for k in ("thresholds", "rules", "new_product_days",
                                                                     "effect_window", "holidays")}})
            if p == "/api/dashboard":
                return self._send(200, analytics.dashboard(int(q.get("days", 14)), q.get("market") or None))
            if p == "/api/imports":
                return self._send(200, importer.import_logs())
            if p == "/api/gifts":
                return self._send(200, gifts_view())
            if p == "/api/suggestions":
                return self._send(200, strategy.list_suggestions())
            if p == "/api/kpis":
                return self._send(200, strategy.kpis())
            m = re.match(r"^/api/agent_task/([\w-]+)$", p)
            if m:
                return self._send(200, strategy.agent_task(m.group(1)))
            return self._send(404, {"error": "not found"})
        except Exception as e:  # noqa
            traceback.print_exc()
            return self._send(500, {"error": str(e)})

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        try:
            if p == "/api/import":
                body = self._json()
                if body.get("sample"):
                    name = os.path.basename(body["sample"])
                    with open(os.path.join(SAMPLES, name), "rb") as f:
                        raw = f.read()
                else:
                    name, raw = body.get("file_name", "upload.csv"), body.get("content", "").encode("utf-8")
                return self._send(200, importer.run_import(name, raw))
            if p == "/api/import/link":
                b = self._json()
                return self._send(200, {"rows": importer.link_unmatched(b["raw_id"], b["gift_id"])})
            if p == "/api/scan":
                return self._send(200, strategy.scan())
            m = re.match(r"^/api/suggestions/([\w-]+)/(adopt|ignore|submit)$", p)
            if m:
                b = self._json()
                if m.group(2) == "submit":
                    return self._send(200, strategy.submit(m.group(1), b.get("request"), b.get("params")))
                return self._send(200, strategy.decide(m.group(1), m.group(2), b.get("reason")))
            if p == "/api/simulate":
                return self._send(200, strategy.simulate_after_launch())
            return self._send(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa
            traceback.print_exc()
            return self._send(500, {"error": str(e)})


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", CFG["port"]))
    print("打开 http://localhost:%d （礼物生产 Agent：%s）" % (port, CFG["gift_agent_url"]))
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
