"""配置、密钥读取和大模型调用。"""
import json
import os
import re
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
FILES = os.path.join(DATA, "files")
TASKS = os.path.join(DATA, "tasks")
for _d in (DATA, FILES, TASKS):
    os.makedirs(_d, exist_ok=True)

with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as _f:
    CFG = json.load(_f)

# 本机私有设置（如密钥文件路径），不进版本库：config.local.json 里的 llm 字段会覆盖 config.json
_local = os.path.join(ROOT, "config.local.json")
if os.path.exists(_local):
    with open(_local, encoding="utf-8") as _f:
        _loc = json.load(_f)
    CFG["llm"].update(_loc.get("llm", {}))


def get_key(env_name, key_file=None):
    """先读环境变量，再读密钥文件；密钥只在内存里用，不写日志。"""
    if env_name and os.environ.get(env_name):
        return os.environ[env_name].strip()
    if key_file:
        path = os.path.expanduser(key_file)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return f.read().strip()
    return None


def model_enabled(m):
    if m.get("enabled") is True:
        return True
    if m.get("enabled") == "auto":
        return bool(get_key(m.get("key_env"), m.get("key_file")))
    return False


def gen_models():
    """可被 Agent 选用的出图模型（不含兜底占位图）。"""
    return [m for m in CFG["models"] if model_enabled(m) and not m.get("fallback_only")]


def model_by_id(mid):
    for m in CFG["models"]:
        if m["id"] == mid:
            return m
    return None


class LLMError(Exception):
    pass


def chat(messages, json_mode=False, max_tokens=20000, timeout=240, effort=None, model=None, retries=1):
    cfg = CFG["llm"]
    key = get_key(cfg.get("key_env"), cfg.get("key_file"))
    if not key:
        raise LLMError("没有找到大模型密钥（DEEPSEEK_API_KEY）")
    body = {"model": model or cfg["model"], "messages": messages, "max_tokens": max_tokens}
    eff = effort or cfg.get("effort")
    if eff:
        body["reasoning_effort"] = eff
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            cfg["base_url"].rstrip("/") + "/chat/completions",
            json.dumps(body).encode("utf-8"),
            {"Authorization": "Bearer " + key, "content-type": "application/json"},
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.load(r)
            msg = d["choices"][0]["message"]
            content = msg.get("content") or ""
            if not content.strip():
                raise LLMError("模型返回为空（finish_reason=%s）" % d["choices"][0].get("finish_reason"))
            return content, {"secs": round(time.time() - t0, 1), "usage": d.get("usage", {})}
        except urllib.error.HTTPError as e:
            last = LLMError("HTTP %s: %s" % (e.code, e.read()[:200].decode("utf-8", "replace")))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = LLMError("网络错误：%s" % e)
        except LLMError as e:
            last = e
        if attempt < retries:
            time.sleep(2)
    raise last


def parse_json(text):
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    raise LLMError("模型输出不是合法 JSON")


def chat_json(messages, parse_retries=1, **kw):
    """偶发输出不合法 JSON 时重新调用一次。"""
    for attempt in range(parse_retries + 1):
        text, meta = chat(messages, json_mode=True, **kw)
        try:
            return parse_json(text), meta
        except LLMError:
            if attempt == parse_retries:
                raise
