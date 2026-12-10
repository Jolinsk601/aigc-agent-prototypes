"""本地服务：python3 server.py，然后打开 http://localhost:8790"""
import json
import mimetypes
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agent
from common import CFG, FILES, ROOT, gen_models, model_enabled

WEB = os.path.join(ROOT, "web")


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, base, rel):
        path = os.path.realpath(os.path.join(base, rel))
        if not path.startswith(os.path.realpath(base) + os.sep) or not os.path.isfile(path):
            return self._send(404, {"error": "not found"})
        with open(path, "rb") as f:
            self._send(200, f.read(), mimetypes.guess_type(path)[0] or "application/octet-stream")

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._file(WEB, "index.html")
        if p.startswith("/files/"):
            return self._file(FILES, p[len("/files/"):])
        if p == "/api/tasks":
            return self._send(200, agent.list_tasks())
        if p == "/api/gifts":
            return self._send(200, agent.list_gifts())
        if p == "/api/config":
            return self._send(200, {
                "spec": CFG["spec"], "variants": CFG["variants"], "budget": CFG["budget_per_round_yuan"],
                "models": [{"id": m["id"], "label": m["label"], "price_yuan": m["price_yuan"],
                            "strength": m.get("strength"), "enabled": model_enabled(m),
                            "fallback_only": bool(m.get("fallback_only"))} for m in CFG["models"]],
            })
        m = re.match(r"^/api/tasks/([\w-]+)$", p)
        if m:
            try:
                return self._send(200, agent.load(m.group(1)))
            except FileNotFoundError:
                return self._send(404, {"error": "任务不存在"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"error": "请求不是 JSON"})
        p = self.path.split("?")[0]
        try:
            if p == "/api/tasks":
                return self._send(200, {"id": agent.create_task(body.get("request"), body.get("source"))})
            m = re.match(r"^/api/tasks/([\w-]+)/(\w+)$", p)
            if not m:
                return self._send(404, {"error": "not found"})
            tid, action = m.groups()
            if action == "pick":
                agent.pick(tid, int(body["vid"]))
            elif action == "redo":
                fb = (body.get("feedback") or "").strip()
                if not fb:
                    raise ValueError("请写下不满意的地方")
                agent.redo(tid, fb)
            elif action == "review":
                agent.review(tid, bool(body.get("approve")), (body.get("comment") or "").strip())
            elif action == "schedule":
                agent.schedule(tid, body.get("time") or "")
            elif action == "budget":
                agent.approve_budget(tid, bool(body.get("approve")))
            elif action == "resume":
                agent.resume(tid)
            else:
                return self._send(404, {"error": "未知操作"})
            return self._send(200, {"ok": True})
        except (ValueError, KeyError) as e:
            return self._send(400, {"error": str(e)})
        except FileNotFoundError:
            return self._send(404, {"error": "任务不存在"})


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else CFG["port"]
    agent.recover_on_start()
    names = "、".join(m["label"] for m in gen_models()) or "无"
    print("礼物生产 Agent 原型已启动：http://localhost:%d （可用出图模型：%s）" % (port, names), flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


if __name__ == "__main__":
    main()
