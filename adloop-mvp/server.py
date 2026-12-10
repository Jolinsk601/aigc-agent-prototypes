"""本地服务：python3 server.py，然后打开 http://localhost:8792"""
import json
import os
import re
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import analytics
import creative
import importer
import strategy
from common import (CFG, CHANNEL_RATIOS, DIMS, LANGS, MARKETS, RATIOS, ROOT, SAMPLES, TAXONOMY, all_assets, db,
                     init_db, llm_available)

WEB = os.path.join(ROOT, "web")


def assets_view():
    conn = db()
    try:
        a = all_assets(conn)
        spend = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
            "SELECT asset_id, SUM(spend), SUM(impressions), SUM(clicks) FROM ad_perf WHERE asset_id IS NOT NULL "
            "GROUP BY asset_id")}
        thumbs = {r[0]: creative._url(r[1], r[2]) for r in conn.execute(
            "SELECT asset_id, path, updated_at FROM creative_files")}
        for r in conn.execute("SELECT base_asset_id, scene_path, updated_at FROM creative_layers"):
            thumbs[r[0]] = creative._url(r[1], r[2])
        hist = {}
        for r in conn.execute("SELECT * FROM asset_tag_versions ORDER BY version"):
            hist.setdefault(r["asset_id"], []).append(dict(r))
    finally:
        conn.close()
    out = []
    for aid, x in a.items():
        s = spend.get(aid)
        x["spend"] = s[0] if s else 0
        x["ctr"] = s[2] / s[1] if s and s[1] else None
        x["tag_history"] = hist.get(aid, [])
        x["thumb"] = thumbs.get(aid)
        out.append(x)
    return sorted(out, key=lambda x: x["asset_id"], reverse=True)


def import_logs():
    conn = db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM import_logs ORDER BY created_at DESC")]
    conn.close()
    for r in rows:
        r["mapping"] = json.loads(r["mapping"])
        r["problems"] = json.loads(r["problems"])
    return rows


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
                name = os.path.basename(p)
                path = os.path.join(SAMPLES, name)
                if not os.path.isfile(path):
                    return self._send(404, {"error": "没有这个文件"})
                with open(path, "rb") as f:
                    return self._send(200, f.read(), "text/csv; charset=utf-8")
            if p.startswith("/creatives/"):
                parts = p[len("/creatives/"):].split("/")
                if len(parts) != 2 or not re.match(r"^MKT_\d{8}_\d{4}$", parts[0]) or \
                        not re.match(r"^[\w-]+\.(png|jpg)$", parts[1]):
                    return self._send(404, {"error": "没有这个文件"})
                path = os.path.join(creative.OUT, parts[0], parts[1])
                if not os.path.isfile(path):
                    return self._send(404, {"error": "没有这个文件"})
                with open(path, "rb") as f:
                    return self._send(200, f.read(), "image/png" if path.endswith(".png") else "image/jpeg")
            if p == "/api/jobs":
                conn = db()
                rows = [dict(r) for r in conn.execute(
                    "SELECT job_id, suggestion_id, status, created_at FROM creative_jobs ORDER BY created_at DESC")]
                conn.close()
                return self._send(200, rows)
            m = re.match(r"^/api/jobs/(JOB_\w+)$", p)
            if m:
                return self._send(200, creative.job_view(m.group(1)))
            if p == "/api/creatives":
                conn = db()
                bases = [r[0] for r in conn.execute(
                    "SELECT base_asset_id FROM creative_layers ORDER BY updated_at DESC, base_asset_id LIMIT 12")]
                st = [r[0] for r in conn.execute("SELECT asset_id FROM assets WHERE status='出图中' AND base_asset_id IS NULL")]
                conn.close()
                jobs = [dict(j, gallery=None) for j in creative.JOBS.values() if j.get("status") == "出图中"]
                return self._send(200, {"gallery": creative.gallery(sorted(set(bases) | set(st), reverse=True)),
                                        "running": [{k: j.get(k) for k in ("job_id", "done", "total", "layers_done",
                                                                           "layers_total")} for j in jobs]})
            if p == "/api/meta":
                return self._send(200, {"taxonomy": TAXONOMY, "dims": DIMS, "ratios": RATIOS, "langs": LANGS,
                                        "markets": MARKETS, "channels": list(strategy.sim.CHANNEL),
                                        "channel_ratios": CHANNEL_RATIOS,
                                        "samples": sorted(os.listdir(SAMPLES)) if os.path.isdir(SAMPLES) else [],
                                        "llm": llm_available(), "cfg": {k: CFG[k] for k in
                                                                         ("thresholds", "fatigue", "combo",
                                                                          "cost_per_image_usd")}})
            if p == "/api/dashboard":
                return self._send(200, analytics.dashboard(int(q.get("days", 7)), q.get("market") or None,
                                                           q.get("channel") or None))
            if p == "/api/imports":
                return self._send(200, import_logs())
            if p == "/api/suggestions":
                return self._send(200, strategy.list_suggestions())
            if p == "/api/assets":
                return self._send(200, assets_view())
            if p == "/api/kpis":
                return self._send(200, strategy.kpis())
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
                return self._send(200, {"rows": importer.link_unmatched(b["ad_name"], b["channel"], b["asset_id"])})
            if p == "/api/scan":
                return self._send(200, strategy.scan())
            m = re.match(r"^/api/suggestions/([\w-]+)/(adopt|ignore)$", p)
            if m:
                b = self._json()
                return self._send(200, strategy.decide(m.group(1), m.group(2), b.get("reason")))
            if p == "/api/workshop":
                return self._send(200, strategy.workshop_submit(self._json()))
            m = re.match(r"^/api/assets/([\w]+)/tags$", p)
            if m:
                b = self._json()
                return self._send(200, {"version": strategy.edit_tags(m.group(1), b.get("tags", {}),
                                                                       b.get("reason"))})
            if p == "/api/review":
                b = self._json()
                return self._send(200, creative.review(b.get("asset_ids") or [], bool(b.get("approve")), b.get("note")))
            if p == "/api/regen":
                b = self._json()
                return self._send(200, {"job_id": creative.regenerate(b["base_id"], b.get("hint"))})
            if p == "/api/simulate":
                return self._send(200, strategy.simulate_v2())
            return self._send(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa
            traceback.print_exc()
            return self._send(500, {"error": str(e)})


if __name__ == "__main__":
    init_db()
    creative.recover_on_start()
    port = int(os.environ.get("PORT", CFG["port"]))
    print("打开 http://localhost:%d" % port)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
