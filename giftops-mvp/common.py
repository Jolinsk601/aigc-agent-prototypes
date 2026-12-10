"""配置、数据库、礼物标签词表和大模型调用。

礼物策略线是单独的一条线：只读礼物数据，不读任何投放 / 广告数据，也不和 adloop-mvp 共用数据库。
"""
import datetime as dt
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
SAMPLES = os.path.join(ROOT, "samples")
os.makedirs(DATA, exist_ok=True)
DB_PATH = os.path.join(DATA, "giftops.db")

with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as _f:
    CFG = json.load(_f)
_local = os.path.join(ROOT, "config.local.json")
if os.path.exists(_local):
    with open(_local, encoding="utf-8") as _f:
        _loc = json.load(_f)
    CFG["llm"].update(_loc.get("llm", {}))
    for _k in ("gift_agent_url",):
        if _k in _loc:
            CFG[_k] = _loc[_k]
if os.environ.get("GIFT_AGENT_URL"):
    CFG["gift_agent_url"] = os.environ["GIFT_AGENT_URL"]

# ---------- 礼物标签固定词表（PRD 模块一 3.） ----------
TAXONOMY = {
    "theme": {"label": "题材", "values": ["豪车座驾", "国风仙侠", "心动告白", "节日限定", "赛博机甲", "舞台应援", "城市地标"]},
    "style": {"label": "风格", "values": ["Q 版卡通", "写实奢华", "新中式", "国潮", "梦幻星光"]},
    "scene": {"label": "适用场景", "values": ["打招呼", "告白", "PK 助力", "生日", "节日", "进场炫耀"]},
    "fx_level": {"label": "特效等级", "values": ["静态", "小动效", "全屏特效"]},
}
RANK_DIMS = list(TAXONOMY.keys())          # 进标签排行的维度；价位档是分组维度，不进排行
TIERS = [t["name"] for t in CFG["price_tiers"]]
# 列名仍叫 market，取值是业务场景。SHOW 秀场直播，VOICE 语聊房。
MARKETS = {"SHOW": "秀场直播", "VOICE": "语聊房"}
MARKET_ALIAS = {"SHOW": "SHOW", "VOICE": "VOICE", "秀场直播": "SHOW", "语聊房": "VOICE"}
GIFT_ID_RE = re.compile(r"GIFT_\d{8}_\d{4}")


def price_tier(price):
    """价位档按钻石价自动划分，不手填。"""
    for t in CFG["price_tiers"]:
        if t["max"] is None or price <= t["max"]:
            return t["name"]
    return TIERS[-1]


def tier_range(name):
    lo = 1
    for t in CFG["price_tiers"]:
        if t["name"] == name:
            return "%s–%s 钻" % (lo, t["max"]) if t["max"] else "≥ %s 钻" % lo
        lo = (t["max"] or 0) + 1
    return ""


def valid_tags(tags):
    return all(tags.get(d) in TAXONOMY[d]["values"] for d in RANK_DIMS)


# ---------- 数据库 ----------
_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS gifts(
  gift_id TEXT PRIMARY KEY, name TEXT, price_diamonds INTEGER, markets TEXT, holiday TEXT,
  parent_asset_id TEXT, suggestion_id TEXT, source TEXT, is_sim INTEGER DEFAULT 0,
  listed_at TEXT, delisted_at TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS gift_tag_versions(
  gift_id TEXT, version INTEGER, tags TEXT, changed_by TEXT, reason TEXT, created_at TEXT,
  PRIMARY KEY(gift_id, version));
CREATE TABLE IF NOT EXISTS gift_daily(
  date TEXT, raw_id TEXT, market TEXT, gift_id TEXT, panel_uv INTEGER, senders INTEGER, send_count INTEGER,
  diamonds INTEGER, repeat_senders_7d INTEGER, panel_slot TEXT, is_event INTEGER, flag TEXT, import_id TEXT,
  PRIMARY KEY(date, raw_id, market));
CREATE TABLE IF NOT EXISTS import_logs(
  import_id TEXT PRIMARY KEY, file_name TEXT, rows_total INTEGER, rows_ok INTEGER, rows_bad INTEGER,
  rows_flagged INTEGER, rows_unmatched INTEGER, diamonds_total INTEGER, diamonds_matched INTEGER,
  mapping TEXT, problems TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS suggestions(
  suggestion_id TEXT PRIMARY KEY, dedupe_key TEXT, type TEXT, gift_id TEXT, market TEXT, actionable INTEGER,
  status TEXT, facts TEXT, prefill TEXT, title TEXT, summary TEXT, reasons TEXT, request TEXT, writer TEXT,
  ignore_reason TEXT, final_request TEXT, final_params TEXT, task_id TEXT, as_of TEXT, created_at TEXT,
  decided_at TEXT);
"""


def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _lock:
        c = db()
        c.executescript(SCHEMA)
        c.commit()
        c.close()


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def all_gifts(conn, include_sim=False):
    """礼物 + 最新版本标签 + 自动价位档。"""
    rows = conn.execute("SELECT * FROM gifts ORDER BY gift_id").fetchall()
    tv = {}
    for r in conn.execute("SELECT gift_id, version, tags FROM gift_tag_versions ORDER BY version"):
        tv[r["gift_id"]] = (json.loads(r["tags"]), r["version"])
    out = {}
    for r in rows:
        g = dict(r)
        if g["is_sim"] and not include_sim:
            continue
        g["markets"] = json.loads(g["markets"])
        g["tags"], g["tag_version"] = tv.get(g["gift_id"], ({}, 0))
        g["price_tier"] = price_tier(g["price_diamonds"])
        out[g["gift_id"]] = g
    return out


def next_gift_id(conn, day):
    prefix = "GIFT_%s_" % day
    r = conn.execute("SELECT gift_id FROM gifts WHERE gift_id LIKE ? ORDER BY gift_id DESC LIMIT 1",
                     (prefix + "%",)).fetchone()
    n = int(r["gift_id"][-4:]) + 1 if r else 1
    return prefix + "%04d" % n


def as_of(conn):
    """数据截止日：真实导入的最后一天（模拟的上架后数据不推动截止日）。"""
    r = conn.execute("SELECT MAX(date) FROM gift_daily WHERE import_id != 'SIM'").fetchone()[0]
    return dt.date.fromisoformat(r) if r else None


# ---------- 大模型 ----------
class LLMError(Exception):
    pass


def get_key(env_name, key_file=None):
    if env_name and os.environ.get(env_name):
        return os.environ[env_name].strip()
    if key_file:
        p = os.path.expanduser(key_file)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return f.read().strip()
    return None


def llm_available():
    c = CFG["llm"]
    return bool(get_key(c.get("key_env"), c.get("key_file")))


def chat_json(messages, max_tokens=12000, timeout=180, retries=1):
    cfg = CFG["llm"]
    key = get_key(cfg.get("key_env"), cfg.get("key_file"))
    if not key:
        raise LLMError("没有找到大模型密钥（DEEPSEEK_API_KEY）")
    body = {"model": cfg["model"], "messages": messages, "max_tokens": max_tokens,
            "response_format": {"type": "json_object"}}
    if cfg.get("effort"):
        body["reasoning_effort"] = cfg["effort"]
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            cfg["base_url"].rstrip("/") + "/chat/completions", json.dumps(body).encode("utf-8"),
            {"Authorization": "Bearer " + key, "content-type": "application/json"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.load(r)
            text = d["choices"][0]["message"].get("content") or ""
            m = re.search(r"\{[\s\S]*\}", text)
            if not m:
                raise LLMError("模型输出不是 JSON")
            return json.loads(m.group(0)), {"secs": round(time.time() - t0, 1)}
        except urllib.error.HTTPError as e:
            last = LLMError("HTTP %s: %s" % (e.code, e.read()[:200].decode("utf-8", "replace")))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = LLMError("网络错误：%s" % e)
        except (LLMError, ValueError) as e:
            last = LLMError(str(e))
        if attempt < retries:
            time.sleep(2)
    raise last
