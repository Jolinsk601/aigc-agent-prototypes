"""AIGC 营销中台外壳。

三个模块仍然各自运行。这里只做统一入口，并只读汇总礼物和营销素材。
不新建数据库，也不改两条策略线的数据。

启动：python3 server.py
默认 http://127.0.0.1:8796
"""
import json
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(ROOT, "web")

PORT = int(os.environ.get("PORTAL_PORT") or os.environ.get("PORT") or 8796)
GIFT_AGENT_URL = os.environ.get("GIFT_AGENT_URL", "http://127.0.0.1:8795").rstrip("/")
GIFTOPS_URL = os.environ.get("GIFTOPS_URL", "http://127.0.0.1:8794").rstrip("/")
ADLOOP_URL = os.environ.get("ADLOOP_URL", "http://127.0.0.1:8797").rstrip("/")
# 页面里嵌入的地址（浏览器去打开的）。临时公网链接时改成隧道地址；不设就用上面的本机地址。
PUBLIC_GIFT_AGENT_URL = os.environ.get("PUBLIC_GIFT_AGENT_URL", GIFT_AGENT_URL).rstrip("/")
PUBLIC_GIFTOPS_URL = os.environ.get("PUBLIC_GIFTOPS_URL", GIFTOPS_URL).rstrip("/")
PUBLIC_ADLOOP_URL = os.environ.get("PUBLIC_ADLOOP_URL", ADLOOP_URL).rstrip("/")

MARKETS = {"SHOW": "秀场直播", "VOICE": "语聊房"}
MARKET_ALIAS = {"SHOW": "SHOW", "VOICE": "VOICE", "秀场直播": "SHOW", "语聊房": "VOICE"}
WAIT = {
    "pick": "待选稿",
    "review": "待复审",
    "schedule": "待确认上架时间",
    "budget": "待确认费用",
}
TASK_STATUS = {
    "running": "进行中",
    "scheduled": "已定时，等待上架",
    "done": "已上架（模拟）",
    "failed": "失败",
    "interrupted": "已中断",
}


def fetch_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def post_json(url, payload, timeout=30):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"content-type": "application/json; charset=utf-8", "accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            msg = json.loads(raw).get("error") or raw
        except Exception:
            msg = raw or str(exc.reason)
        raise ValueError(msg or "生成服务拒绝了这次提需")


def clean(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def market_name(code):
    return MARKETS.get(code, code or "—")


def gift_status(row):
    if row.get("delisted_at"):
        return "已下架"
    if row.get("listed_at"):
        return "在架"
    return "未上架"


def task_status(row):
    if row.get("status") == "waiting":
        return WAIT.get(row.get("waiting_for"), "等待人工")
    return TASK_STATUS.get(row.get("status"), row.get("status") or "—")


def thumb_url(raw):
    if not isinstance(raw, str) or not raw.startswith("/creatives/"):
        return None
    return ADLOOP_URL + raw


def gift_item(row):
    markets = row.get("markets") or []
    if isinstance(markets, str):
        markets = [x for x in markets.split(",") if x]
    sid = clean(row.get("suggestion_id"))
    return {
        "id": row.get("gift_id"),
        "kind": "礼物",
        "name": row.get("name") or "未命名礼物",
        "market": "、".join(market_name(m) for m in markets) or "—",
        "markets": markets,
        "status": gift_status(row),
        "suggestion_id": sid,
        "thumb": None,
    }


def asset_item(row):
    tags = row.get("tags") if isinstance(row.get("tags"), dict) else {}
    name = tags.get("subject") or clean(row.get("copy_text")) or "营销素材"
    market = row.get("market") or ""
    return {
        "id": row.get("asset_id"),
        "kind": "营销",
        "name": name,
        "market": market_name(market) if market else "—",
        "markets": [market] if market else [],
        "status": row.get("status") or "—",
        "suggestion_id": clean(row.get("suggestion_id")),
        "thumb": thumb_url(row.get("thumb")),
    }


def keep(item, kind, market, status):
    if kind and item["kind"] != kind:
        return False
    if status and item["status"] != status:
        return False
    if market:
        code = MARKET_ALIAS.get(market, market)
        if code not in (item.get("markets") or []):
            return False
    return True


def library(kind, market, status):
    items, warnings, totals = [], [], {"礼物": None, "营销": None}
    try:
        gifts = fetch_json(GIFTOPS_URL + "/api/gifts")
        gift_items = [gift_item(r) for r in gifts if isinstance(r, dict) and r.get("gift_id")]
        totals["礼物"] = len(gift_items)
        items.extend(gift_items)
    except Exception as exc:  # noqa
        warnings.append("礼物线没连上（%s）" % GIFTOPS_URL)
    try:
        assets = fetch_json(ADLOOP_URL + "/api/assets")
        asset_items = [asset_item(r) for r in assets if isinstance(r, dict) and r.get("asset_id")]
        totals["营销"] = len(asset_items)
        items.extend(asset_items)
    except Exception:  # noqa
        warnings.append("营销素材线没连上（%s）。副本默认在 8797，8792 上是旧实例，这里不会去连它。" % ADLOOP_URL)
    items.sort(key=lambda x: x.get("id") or "", reverse=True)
    pool = [x for x in items if keep(x, kind, market, "")]
    matched = [x for x in pool if keep(x, "", "", status)]
    return {
        "items": matched,
        "totals": totals,
        "matched": len(matched),
        "statuses": sorted({x["status"] for x in pool}),
        "warnings": warnings,
        "simulated": True,
    }


def gift_work(row):
    source = row.get("source") if isinstance(row.get("source"), dict) else {}
    sid = clean(source.get("suggestion_id"))
    label = ("来自礼物建议卡 %s" % sid) if sid else "直接提需"
    title = row.get("gift_name") or row.get("request") or row.get("id")
    return {
        "line": "礼物",
        "id": row.get("id"),
        "label": label,
        "suggestion_id": sid,
        "card_type": source.get("type") or "",
        "title": title,
        "status": task_status(row),
        "at": row.get("updated_at") or row.get("created_at") or "",
    }


def marketing_work(row):
    sid = clean(row.get("suggestion_id"))
    label = ("来自营销建议卡 %s" % sid) if sid else "营销线裂变工坊"
    return {
        "line": "营销",
        "id": row.get("job_id"),
        "label": label,
        "suggestion_id": sid,
        "card_type": "",
        "title": "裂变作业 %s" % (row.get("job_id") or ""),
        "status": row.get("status") or "—",
        "at": row.get("created_at") or "",
    }


def inbox():
    items, warnings = [], []
    try:
        tasks = fetch_json(GIFT_AGENT_URL + "/api/tasks")
        items.extend(gift_work(r) for r in tasks if isinstance(r, dict))
    except Exception:  # noqa
        warnings.append("生成服务没连上（%s）" % GIFT_AGENT_URL)
    try:
        jobs = fetch_json(ADLOOP_URL + "/api/jobs")
        items.extend(marketing_work(r) for r in jobs if isinstance(r, dict))
    except Exception:  # noqa
        warnings.append("营销线的裂变作业列表没连上（%s）" % ADLOOP_URL)
    return {"items": items, "warnings": warnings, "simulated": True}


def health():
    probes = {
        "生成": GIFT_AGENT_URL + "/api/tasks",
        "礼物线": GIFTOPS_URL + "/api/gifts",
        "营销素材线": ADLOOP_URL + "/api/assets",
    }
    out = {}
    for name, url in probes.items():
        try:
            fetch_json(url, timeout=4)
            out[name] = {"ok": True, "url": url.split("/api/")[0]}
        except Exception as exc:  # noqa
            out[name] = {"ok": False, "url": url.split("/api/")[0], "error": type(exc).__name__}
    return out


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(WEB, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if path == "/api/config":
            return self._send(200, {
                "title": "AIGC 营销中台",
                "simulated": True,
                "agent": PUBLIC_GIFT_AGENT_URL,
                "giftops": PUBLIC_GIFTOPS_URL,
                "adloop": PUBLIC_ADLOOP_URL,
                "frames": {
                    "gen": PUBLIC_GIFT_AGENT_URL + "/?embed=1",
                    "gift": PUBLIC_GIFTOPS_URL + "/?embed=1",
                    "mkt": PUBLIC_ADLOOP_URL + "/?embed=1",
                    "workshop": PUBLIC_ADLOOP_URL + "/?embed=1#ws",
                },
            })
        if path == "/api/health":
            return self._send(200, health())
        if path == "/api/library":
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            one = lambda k: (q.get(k) or [""])[0].strip()  # noqa: E731
            return self._send(200, library(one("kind"), one("market"), one("status")))
        if path == "/api/inbox":
            return self._send(200, inbox())
        self._send(404, {"error": "没有这个页面"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        n = int(self.headers.get("content-length") or 0)
        if n > 8000:
            return self._send(400, {"error": "请求太大"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"error": "请求不是 JSON"})
        if path != "/api/studio/task":
            return self._send(404, {"error": "没有这个页面"})
        request = (body.get("request") or "").strip()
        if not request:
            return self._send(400, {"error": "需求不能为空"})
        if len(request) > 2000:
            return self._send(400, {"error": "需求太长"})
        try:
            out = post_json(GIFT_AGENT_URL + "/api/tasks", {"request": request})
        except ValueError as exc:
            return self._send(400, {"error": str(exc)})
        except Exception:
            return self._send(502, {"error": "生成服务没连上"})
        if not isinstance(out, dict) or not out.get("id"):
            return self._send(502, {"error": "生成服务没有返回任务"})
        return self._send(200, {"id": out.get("id")})


def main():
    print("AIGC 营销中台：http://127.0.0.1:%d" % PORT, flush=True)
    print("生成 %s | 礼物线 %s | 营销素材线 %s" % (GIFT_AGENT_URL, GIFTOPS_URL, ADLOOP_URL), flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
