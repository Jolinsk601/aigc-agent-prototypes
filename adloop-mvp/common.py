"""配置、数据库、标签词表和大模型调用。"""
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
DB_PATH = os.path.join(DATA, "adloop.db")

with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as _f:
    CFG = json.load(_f)
_local = os.path.join(ROOT, "config.local.json")
if os.path.exists(_local):
    with open(_local, encoding="utf-8") as _f:
        CFG["llm"].update(json.load(_f).get("llm", {}))

# ---------- 固定标签词表（PRD 3.1：只能下拉选择） ----------
TAXONOMY = {
    "subject": {"label": "主体元素", "values": ["主播才艺高光", "PK 冲榜", "同城心动连麦", "贵族进场炫耀", "礼物连击"]},
    "background": {"label": "背景氛围", "values": ["直播间舞台", "语聊麦位", "霓虹夜景", "国风仙境"]},
    "color_tone": {"label": "视觉色调", "values": ["暖金", "紫金", "冷蓝"]},
    "hook_type": {"label": "开篇钩子", "values": ["视觉反差-低开高走", "真人反应", "特效爆发", "利益直给"]},
    "copy_type": {"label": "文案类型", "values": ["特权免费领", "进房看才艺", "上麦交友", "冲榜助力"]},
}
DIMS = list(TAXONOMY.keys())
CHANNELS = ["巨量引擎", "腾讯广告", "快手磁力", "小红书", "端内活动KV"]
# 每个渠道允许的比例。巨量/快手 9:16，腾讯再加 1:1，小红书 3:4 或 4:5，端内活动 KV 16:9。
CHANNEL_RATIOS = {
    "巨量引擎": ["9:16"],
    "腾讯广告": ["9:16", "1:1"],
    "快手磁力": ["9:16"],
    "小红书": ["3:4", "4:5"],
    "端内活动KV": ["16:9"],
}
# 列名仍叫 market。SHOW 秀场直播，VOICE 语聊房。
MARKETS = {"SHOW": "秀场直播", "VOICE": "语聊房"}
RATIOS = ["9:16", "1:1", "3:4", "4:5", "16:9"]
LANGS = {"zh": "中文"}
ASSET_ID_RE = re.compile(r"(MKT|GIFT)_\d{8}_\d{4}")

# 广告法极限词。单字“最”只拦不在白名单里的用法，避免误伤“最近 / 最后 / 最终”。
_EXTREME = ["100%", "国家级", "第一", "绝对", "顶级", "唯一", "首个", "最高", "最低", "最大", "最小", "最佳", "最优", "极致"]
_ZUI_OK = ("最近", "最后", "最终")


def extreme_words(text):
    """返回文案里的极限词。白名单：最近、最后、最终。最爱、最强仍拦截。"""
    if not text:
        return []
    hits = [p for p in _EXTREME if p in text]
    masked = text
    for w in _ZUI_OK:
        masked = masked.replace(w, "\x00" * len(w))
    if "最" in masked:
        hits.append("最")
    return hits


def valid_tags(tags):
    for d in DIMS:
        if tags.get(d) not in TAXONOMY[d]["values"]:
            return False
    return True


# ---------- 数据库 ----------
_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets(
  asset_id TEXT PRIMARY KEY, biz_type TEXT, channel TEXT, market TEXT, aspect_ratio TEXT, language TEXT,
  base_asset_id TEXT, parent_asset_id TEXT, suggestion_id TEXT, source TEXT, status TEXT,
  launch_date TEXT, copy_text TEXT, prompt TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS asset_tag_versions(
  asset_id TEXT, version INTEGER, tags TEXT, changed_by TEXT, reason TEXT, created_at TEXT,
  PRIMARY KEY(asset_id, version));
CREATE TABLE IF NOT EXISTS ad_perf(
  date TEXT, channel TEXT, ad_name TEXT, asset_id TEXT, impressions INTEGER, clicks INTEGER,
  spend REAL, installs INTEGER, video_3s INTEGER, room_enters INTEGER, import_id TEXT,
  PRIMARY KEY(date, channel, ad_name));
CREATE TABLE IF NOT EXISTS mmp_perf(
  date TEXT, channel TEXT, ad_name TEXT, asset_id TEXT, installs INTEGER, revenue_d0 REAL,
  d1_retained INTEGER, import_id TEXT, PRIMARY KEY(date, channel, ad_name));
CREATE TABLE IF NOT EXISTS import_logs(
  import_id TEXT PRIMARY KEY, file_name TEXT, report_type TEXT, channel TEXT, rows_total INTEGER,
  rows_ok INTEGER, rows_bad INTEGER, rows_unmatched INTEGER, spend_total REAL, spend_matched REAL,
  mapping TEXT, problems TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS suggestions(
  suggestion_id TEXT PRIMARY KEY, dedupe_key TEXT, type TEXT, actionable INTEGER, status TEXT,
  facts TEXT, prefill TEXT, title TEXT, summary TEXT, reasons TEXT, prompt TEXT, writer TEXT,
  ignore_reason TEXT, as_of TEXT, created_at TEXT, decided_at TEXT);
CREATE TABLE IF NOT EXISTS badcase_logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT, reason TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS creative_jobs(
  job_id TEXT PRIMARY KEY, suggestion_id TEXT, spec TEXT, status TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS creative_layers(
  base_asset_id TEXT PRIMARY KEY, job_id TEXT, subject_path TEXT, scene_path TEXT, subject_model TEXT,
  scene_model TEXT, secs REAL, cost_yuan REAL, error TEXT, prompts TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS creative_files(
  asset_id TEXT PRIMARY KEY, base_asset_id TEXT, path TEXT, headline TEXT, cta TEXT, qc TEXT, updated_at TEXT,
  review_note TEXT);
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


def current_tags(conn, asset_id):
    r = conn.execute(
        "SELECT tags, version FROM asset_tag_versions WHERE asset_id=? ORDER BY version DESC LIMIT 1",
        (asset_id,)).fetchone()
    return (json.loads(r["tags"]), r["version"]) if r else ({}, 0)


def all_assets(conn):
    """资产 + 最新版本标签。"""
    rows = conn.execute("SELECT * FROM assets ORDER BY asset_id").fetchall()
    tv = {}
    for r in conn.execute("SELECT asset_id, version, tags FROM asset_tag_versions ORDER BY version"):
        tv[r["asset_id"]] = (json.loads(r["tags"]), r["version"])
    out = {}
    for r in rows:
        a = dict(r)
        a["tags"], a["tag_version"] = tv.get(a["asset_id"], ({}, 0))
        out[a["asset_id"]] = a
    return out


def next_asset_id(conn, day):
    """MKT_YYYYMMDD_NNNN，当天流水号。"""
    prefix = "MKT_%s_" % day
    r = conn.execute("SELECT asset_id FROM assets WHERE asset_id LIKE ? ORDER BY asset_id DESC LIMIT 1",
                     (prefix + "%",)).fetchone()
    n = int(r["asset_id"][-4:]) + 1 if r else 1
    return prefix + "%04d" % n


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
            return json.loads(m.group(0)), {"secs": round(time.time() - t0, 1), "usage": d.get("usage", {})}
        except urllib.error.HTTPError as e:
            last = LLMError("HTTP %s: %s" % (e.code, e.read()[:200].decode("utf-8", "replace")))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = LLMError("网络错误：%s" % e)
        except (LLMError, ValueError) as e:
            last = LLMError(str(e))
        if attempt < retries:
            time.sleep(2)
    raise last
