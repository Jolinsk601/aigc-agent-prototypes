"""礼物生产 Agent：一句话提需 → 规划 → 成本检查 → 并行出多版 → 规格化 → 自检 → 选稿 → 建礼物 → 复审 → 定时上架。

人工只在三个节点介入：选稿、复审、确认上架时间（超预算时多一次确认）。
所有状态存在 data/tasks/<id>.json，重启服务不丢。
"""
import base64
import concurrent.futures as cf
import datetime
import json
import os
import random
import threading
import time
import traceback
import uuid

import imaging
import providers
from common import CFG, FILES, TASKS, DATA, LLMError, chat_json, gen_models, model_by_id

SPEC = CFG["spec"]
N = CFG["variants"]
GIFTS = os.path.join(DATA, "gifts.json")
_locks = {}
_glock = threading.Lock()
_gift_lock = threading.Lock()


# ---------- 存储 ----------

def _now():
    return datetime.datetime.now()


def _ts():
    return _now().strftime("%Y-%m-%d %H:%M:%S")


def _lock(tid):
    with _glock:
        return _locks.setdefault(tid, threading.RLock())


def _path(tid):
    return os.path.join(TASKS, tid + ".json")


def load(tid):
    with open(_path(tid), encoding="utf-8") as f:
        return json.load(f)


def _save(t):
    t["updated_at"] = _ts()
    tmp = _path(t["id"]) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(t, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _path(t["id"]))


def update(tid, fn):
    with _lock(tid):
        t = load(tid)
        r = fn(t)
        _save(t)
        return r


def list_tasks():
    out = []
    for name in os.listdir(TASKS):
        if name.endswith(".json"):
            try:
                t = load(name[:-5])
            except Exception:
                continue
            out.append({k: t.get(k) for k in ("id", "request", "status", "waiting_for", "created_at", "updated_at", "gift_name",
                                       "source")})
    return sorted(out, key=lambda x: x["created_at"], reverse=True)


def _event(t, kind, title, detail=None, status="done"):
    ev = {"id": len(t["events"]) + 1, "ts": _ts(), "kind": kind, "title": title, "detail": detail, "status": status}
    t["events"].append(ev)
    return ev["id"]


def _event_set(t, eid, **kw):
    for ev in t["events"]:
        if ev["id"] == eid:
            ev.update(kw)
            if kw.get("status") in ("done", "failed"):
                ev["end_ts"] = _ts()


def _spawn(fn, *args):
    def run():
        try:
            fn(*args)
        except Exception as e:
            traceback.print_exc()
            tid = args[0]

            def fail(t):
                t["status"] = "failed"
                t["waiting_for"] = None
                _event(t, "error", "流程出错", str(e), "failed")
            update(tid, fail)
    threading.Thread(target=run, daemon=True).start()


def _load_gifts():
    if not os.path.exists(GIFTS):
        return []
    with open(GIFTS, encoding="utf-8") as f:
        return json.load(f)


def _save_gifts(g):
    with open(GIFTS + ".tmp", "w", encoding="utf-8") as f:
        json.dump(g, f, ensure_ascii=False, indent=1)
    os.replace(GIFTS + ".tmp", GIFTS)


def list_gifts():
    with _gift_lock:
        return _load_gifts()


def _gift_update(gift_id, **kw):
    with _gift_lock:
        gifts = _load_gifts()
        for g in gifts:
            if g["gift_id"] == gift_id:
                g.update(kw)
                g["updated_at"] = _ts()
        _save_gifts(gifts)


# ---------- 1. 规划 ----------

PLAN_SYSTEM = """你是国内秀场直播和语聊房的虚拟礼物生产 Agent 的“策划”环节。运营只给一句话需求，你要：
1. 理解需求：主题、场景或节日（如周年庆、七夕、跨年盛典）、价值（钻）、必须出现的元素、上架时间线索；缺的信息自己做合理假设并写进 assumptions。审美面向国内泛娱乐：国风仙侠、赛博机甲、豪车座驾、心动告白都可以。
2. 按价值定华丽度：100 钻以下“简洁”（小巧、元素少）；100–999 钻“精致”（有点缀光效）；1000 钻及以上“奢华”（金色、宝石、粒子感）。没给价值就按“精致”。
3. 给出 {n} 个差异明显的创意方向：造型或构图不同，不能只换颜色；必须元素每一版都要有。合规：不要国旗、宗教符号、政治符号、低俗内容，也不要未成年人的不当形象。
4. 为每一版从可用模型里选一个，写明理由。可用模型：
{models}
5. 礼物名不超过 {name_max} 个字；按需求给出建议上架时间（现在是 {now}，必须晚于现在）。
6. prompt 用英文，只描述礼物主体本身（造型、材质、配色、点缀），不要描述背景。

只输出一个 JSON 对象，字段如下：
{{
 "understanding": {{"theme": "", "occasion": "", "value_diamonds": 0, "must_have": [""], "launch_hint": ""}},
 "assumptions": [""],
 "gift_name": "",
 "luxury_level": "简洁|精致|奢华",
 "style_guide": "所有版本共用的风格约束（中文一句话，用来保证几版风格统一、主体一致）",
 "plan_steps": ["给运营看的执行计划，4-6 步，中文"],
 "variants": [{{"name": "中文短名", "idea": "中文一句话创意", "prompt": "English prompt", "model": "模型 id", "why_model": "中文一句"}}],
 "suggested_launch": "YYYY-MM-DD HH:MM",
 "launch_reason": "中文一句"
}}"""

FALLBACK_STYLES = [
    ("金色奢华", "gold and gemstone luxury style, glossy metal, sparkles"),
    ("萌系可爱", "cute chibi cartoon style, soft pastel colors, round shapes"),
    ("国潮", "Chinese guochao style, red and gold, auspicious clouds"),
    ("梦幻星光", "dreamy galaxy style, purple and pink glow, stars"),
]


def _models_text():
    lines = []
    for m in gen_models():
        lines.append("- %s（%s）：%s；单张约 %s 元" % (m["id"], m["label"], m.get("strength", ""), m["price_yuan"]))
    return "\n".join(lines)


def _fallback_plan(request):
    first = gen_models()[0]["id"]
    tomorrow = (_now() + datetime.timedelta(days=1)).strftime("%Y-%m-%d 20:00")
    return {
        "understanding": {"theme": request, "occasion": "", "value_diamonds": None, "must_have": [], "launch_hint": ""},
        "assumptions": ["规划模型不可用，按固定模板出 4 个风格"],
        "gift_name": request[:SPEC["gift_name_max_chars"]],
        "luxury_level": "精致",
        "style_guide": "主体与需求一致，游戏道具质感",
        "plan_steps": ["按模板拆 4 个风格", "并行生成", "抠图与规格化", "自检后交给运营选稿"],
        "variants": [{"name": n, "idea": "%s，%s" % (request, n), "prompt": "%s, %s" % (request, s),
                      "model": first, "why_model": "默认模型"} for n, s in FALLBACK_STYLES[:N]],
        "suggested_launch": tomorrow,
        "launch_reason": "默认次日 20:00 晚高峰",
    }


def _normalize_plan(plan, request):
    enabled = {m["id"] for m in gen_models()}
    first = gen_models()[0]["id"]
    vs = [v for v in (plan.get("variants") or []) if isinstance(v, dict)][:N]
    fb = _fallback_plan(request)["variants"]
    while len(vs) < N:
        vs.append(fb[len(vs)])
    notes = []
    for v in vs:
        v.setdefault("name", "方案")
        v.setdefault("idea", request)
        v.setdefault("prompt", request)
        if v.get("model") not in enabled:
            notes.append("“%s”选的模型 %s 当前不可用，改用 %s" % (v["name"], v.get("model"), first))
            v["model"] = first
    plan["variants"] = vs
    name = (plan.get("gift_name") or request)[:SPEC["gift_name_max_chars"]]
    plan["gift_name"] = name
    try:
        s = datetime.datetime.strptime(plan.get("suggested_launch", ""), "%Y-%m-%d %H:%M")
        if s <= _now():
            raise ValueError
    except Exception:
        plan["suggested_launch"] = (_now() + datetime.timedelta(days=1)).strftime("%Y-%m-%d 20:00")
        notes.append("建议上架时间无效，改为次日 20:00")
    return plan, notes


def run_planning(tid, feedback=None):
    def begin(t):
        t["status"] = "running"
        t["waiting_for"] = None
        t["round"] += 1
        return _event(t, "step", "第 %d 轮：理解需求、规划创意、选模型" % t["round"], None, "running"), t
    eid, t = update(tid, begin)
    prev = t.get("plan")
    user = "运营需求：" + t["request"]
    if t.get("source"):
        src = t["source"]
        p = {k: v for k, v in src["params"].items() if v not in (None, "", []) and k != "changed"}
        user += ("\n\n这条需求来自礼物运营的 AI 建议卡（%s，类型：%s）。参数：%s\n证据摘要，仅作参考：%s"
                 % (src["suggestion_id"], src["type"], json.dumps(p, ensure_ascii=False), src["evidence"]))
    if feedback and prev:
        user += ("\n\n运营对上一轮不满意，反馈：%s\n上一轮的方向：%s\n请按反馈调整创意方向（可以保留反馈里认可的部分）。"
                 % (feedback, "；".join(v["name"] + "：" + v["idea"] for v in prev.get("variants", []))))
    sys_prompt = PLAN_SYSTEM.format(n=N, models=_models_text(), name_max=SPEC["gift_name_max_chars"],
                                    now=_now().strftime("%Y-%m-%d %H:%M"))
    notes = []
    t0 = time.time()
    try:
        plan, meta = chat_json([{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}],
                               max_tokens=12000, timeout=180)
        source = "DeepSeek"
    except (LLMError, Exception) as e:
        plan, source = _fallback_plan(t["request"]), "模板兜底"
        notes.append("规划模型调用失败（%s），改用模板" % e)
    plan, more = _normalize_plan(plan, t["request"])
    notes += more
    secs = round(time.time() - t0, 1)

    def done(t):
        t["plan"] = plan
        t["gift_name"] = plan["gift_name"]
        rnd = t["round"]
        for i, v in enumerate(plan["variants"]):
            t["variants"].append({
                "vid": len(t["variants"]), "round": rnd, "slot": i, "name": v["name"], "idea": v["idea"],
                "prompt": v["prompt"], "model_planned": v["model"], "why_model": v.get("why_model", ""),
                "status": "pending", "attempts": [], "history": [], "auto_regen": 0,
            })
        u = plan.get("understanding", {})
        detail = {
            "来源": "%s，%s 秒" % (source, secs),
            "理解": "主题：%s；场景：%s；价值：%s 钻；必须元素：%s" % (
                u.get("theme", ""), u.get("occasion", ""), u.get("value_diamonds"), "、".join(u.get("must_have") or [])),
            "假设": plan.get("assumptions", []),
            "华丽度": plan.get("luxury_level"),
            "统一风格": plan.get("style_guide"),
            "计划": plan.get("plan_steps", []),
            "选模型": ["%s → %s（%s）" % (v["name"], v["model"], v.get("why_model", "")) for v in plan["variants"]],
            "礼物名": plan["gift_name"],
            "建议上架": "%s（%s）" % (plan["suggested_launch"], plan.get("launch_reason", "")),
        }
        if notes:
            detail["调整"] = notes
        _event_set(t, eid, status="done", detail=detail)
    update(tid, done)
    cost_gate(tid)


# ---------- 2. 成本检查 ----------

def _round_variants(t):
    return [v for v in t["variants"] if v["round"] == t["round"]]


def cost_gate(tid, approved=False):
    def check(t):
        vs = [v for v in _round_variants(t) if v["status"] == "pending"]
        est = round(sum(model_by_id(v["model_planned"])["price_yuan"] for v in vs), 2)
        budget = CFG["budget_per_round_yuan"]
        t["cost"]["estimate_round"] = est
        detail = "本轮 %d 张，预估 %.2f 元，单轮预算 %.2f 元" % (len(vs), est, budget)
        if est > budget and not approved:
            t["status"] = "waiting"
            t["waiting_for"] = "budget"
            _event(t, "ask", "预估成本超出预算，等运营确认", detail, "waiting")
            return False
        _event(t, "step", "成本检查通过" if not approved else "运营确认超预算继续", detail)
        return True
    if update(tid, check):
        run_generation(tid)


# ---------- 3. 并行生成 + 规格化 + 自检 ----------

def _chain(planned):
    # 选定的模型先试两次（偶发的输出不完整重试一次就好），再按顺序换其他可用模型，最后兜底占位图
    chain = [model_by_id(planned)] * 2
    chain += [m for m in gen_models() if m["id"] != planned]
    chain += [m for m in CFG["models"] if m.get("fallback_only")]
    return chain


def _gen_one(tid, vid):
    t = load(tid)
    v = t["variants"][vid]
    brief = {"request": t["request"], "style_guide": t["plan"].get("style_guide", "")}
    d = os.path.join(FILES, tid)
    os.makedirs(d, exist_ok=True)
    attempts, result = [], None
    for m in _chain(v["model_planned"]):
        n = len(v["attempts"]) + len(attempts) + 1
        base = os.path.join(d, "v%d_a%d" % (vid, n))
        seed = random.randint(1, 10 ** 6)
        try:
            raw, transparent, secs = providers.generate(m, v, brief, base, seed)
            spec_png = base + "_spec.png"
            keyable = None
            if transparent:
                src = raw
            else:
                src = base + "_keyed.png"
                keyable = imaging.chroma_key(raw, src)
            info = imaging.to_spec(src, spec_png, SPEC)
            attempts.append({"model": m["id"], "ok": True, "secs": secs})
            result = {"model": m, "raw": os.path.relpath(raw, FILES), "spec": os.path.relpath(spec_png, FILES),
                      "spec_info": info, "keyable": keyable}
            break
        except Exception as e:
            attempts.append({"model": m["id"], "ok": False, "error": str(e)[:200]})
    placeholder = result is not None and result["model"].get("fallback_only")

    def save(t):
        v = t["variants"][vid]
        v["attempts"] += attempts
        if result:
            v.update({"model_used": result["model"]["id"], "raw": result["raw"], "spec": result["spec"],
                      "spec_info": result["spec_info"], "keyable": result["keyable"],
                      "status": "failed" if placeholder else "generated"})
            if not placeholder:
                t["cost"]["spent"] = round(t["cost"]["spent"] + result["model"]["price_yuan"], 2)
        else:
            v["status"] = "failed"
    update(tid, save)


QC_SYSTEM = """你是国内秀场直播和语聊房虚拟礼物的设计质检员。看一张礼物图（灰色底代表透明区域，不算背景问题），按需求检查：
1 是否符合需求和这一版创意，必须元素是否齐全；
2 主体是否完整（有无残缺、被裁切、元素互相遮挡导致看不清关键部位）；
3 有无畸形（多指缺指、五官错位、结构扭曲）；
4 有无文字、乱码、水印；
5 作为礼物是否好看，缩小到 80 像素时还能不能认出是什么；
6 合规：出现国旗、宗教符号、政治符号、低俗内容或未成年人不当形象，直接不通过。
只输出 JSON：{"score": 0-10 的整数, "pass": true 或 false, "defects": [{"type": "不符需求|主体残缺|遮挡|畸形|文字水印|辨识度低|合规|其他", "detail": "中文一句"}], "summary": "中文一句"}
score 达到 6 且没有严重缺陷才 pass。合规问题一律不通过。"""


def _qc_one(tid, vid):
    t = load(tid)
    v = t["variants"][vid]
    if v["status"] != "generated":
        return
    checks = []
    info = v.get("spec_info") or {}
    if v.get("keyable") is not None and v["keyable"] < 0.15:
        checks.append({"type": "背景不纯", "detail": "可抠掉的背景只占 %.0f%%，抠图容易残缺" % (v["keyable"] * 100)})
    if info.get("touches_edge"):
        checks.append({"type": "主体残缺", "detail": "原图主体贴边，可能被裁切"})
    if info.get("subject_ratio", 1) < 0.12:
        checks.append({"type": "辨识度低", "detail": "主体只占画面 %.0f%%" % (info["subject_ratio"] * 100)})
    u = t["plan"].get("understanding", {})
    text = "需求：%s\n必须元素：%s\n这一版创意：%s" % (t["request"], "、".join(u.get("must_have") or []), v["idea"])
    img = base64.b64encode(imaging.preview_jpeg(os.path.join(FILES, v["spec"]))).decode()
    try:
        qc, meta = chat_json([{"role": "system", "content": QC_SYSTEM},
                              {"role": "user", "content": [{"type": "text", "text": text},
                                                           {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + img}}]}],
                             model=CFG["llm"].get("vision_model"), max_tokens=4000, timeout=120)
        qc["source"] = "视觉模型 + 规则"
        qc["secs"] = meta["secs"]
    except Exception as e:
        qc = {"score": None, "pass": True, "defects": [], "summary": "视觉质检不可用（%s），只做了规则检查" % e,
              "source": "仅规则"}
    qc["defects"] = (qc.get("defects") or []) + checks
    try:
        score = int(qc.get("score")) if qc.get("score") is not None else None
    except Exception:
        score = None
    qc["score"] = score
    ok = bool(qc.get("pass")) and not checks and (score is None or score >= CFG["qc_pass_score"])

    def save(t):
        v = t["variants"][vid]
        v["qc"] = qc
        v["pass"] = ok
        v["status"] = "checked"
    update(tid, save)


def run_generation(tid):
    def begin(t):
        t["status"] = "running"
        t["waiting_for"] = None
        vs = [v for v in _round_variants(t) if v["status"] == "pending"]
        for v in vs:
            v["status"] = "generating"
        eid = _event(t, "step", "并行生成 %d 版并按规格输出（%dx%d 透明 PNG）" % (len(vs), SPEC["width"], SPEC["height"]),
                     None, "running")
        return eid, [v["vid"] for v in vs]
    eid, vids = update(tid, begin)
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=max(1, len(vids))) as ex:
        list(ex.map(lambda i: _gen_one(tid, i), vids))

    def gen_done(t):
        lines = []
        for i in vids:
            v = t["variants"][i]
            tries = " → ".join("%s%s" % (a["model"], "" if a["ok"] else "（失败：%s）" % a["error"][:60]) for a in v["attempts"][-3:])
            lines.append("%s：%s" % (v["name"], tries))
        _event_set(t, eid, status="done", detail={"用时": "%.0f 秒" % (time.time() - t0), "各版": lines})
        return _event(t, "step", "自检：视觉质检 + 规则检查（背景、贴边、主体大小）", None, "running")
    qid = update(tid, gen_done)
    with cf.ThreadPoolExecutor(max_workers=max(1, len(vids))) as ex:
        list(ex.map(lambda i: _qc_one(tid, i), vids))

    def qc_done(t):
        lines, redo = [], []
        for i in vids:
            v = t["variants"][i]
            qc = v.get("qc") or {}
            mark = "通过" if v.get("pass") else "不通过"
            lines.append("%s：%s，%s 分。%s" % (v["name"], mark, qc.get("score"), qc.get("summary", "生成失败")))
            if not v.get("pass") and v["auto_regen"] < CFG["max_auto_regen_rounds"]:
                redo.append(i)
        _event_set(t, qid, status="done", detail=lines)
        for i in redo:
            v = t["variants"][i]
            v["history"].append({k: v.get(k) for k in ("model_used", "spec", "qc", "pass")})
            v["fix_hint"] = "；".join(d.get("detail", "") for d in (v.get("qc") or {}).get("defects", [])) or "上次生成失败"
            v["auto_regen"] += 1
            v["status"] = "pending"
            for k in ("spec", "raw", "qc", "pass", "model_used", "spec_info", "keyable"):
                v.pop(k, None)
        if redo:
            _event(t, "info", "%d 版没过自检，带着问题自动重出一次" % len(redo),
                   ["%s：%s" % (t["variants"][i]["name"], t["variants"][i]["fix_hint"]) for i in redo])
        return redo
    redo = update(tid, qc_done)
    if redo:
        cost_gate(tid)
        return
    ask_pick(tid)


# ---------- 4. 人工节点一：选稿 ----------

def ask_pick(tid, note=None):
    def f(t):
        vs = _round_variants(t)
        good = [v for v in vs if v.get("pass")]
        t["status"] = "waiting"
        t["waiting_for"] = "pick"
        msg = "%d 版里 %d 版通过自检。选一版，或写下意见让 Agent 重出一轮。" % (len(vs), len(good))
        if note:
            msg = note + " " + msg
        _event(t, "ask", "等运营选稿", msg, "waiting")
    update(tid, f)


def pick(tid, vid):
    def f(t):
        if t["waiting_for"] != "pick":
            raise ValueError("现在不在选稿环节")
        v = t["variants"][vid]
        if not v.get("spec") or v.get("model_used") == "placeholder":
            raise ValueError("这一版没有可用图片")
        t["picked"] = vid
        t["waiting_for"] = None
        t["status"] = "running"
        t["human_actions"].append({"ts": _ts(), "node": "选稿", "action": "选了“%s”" % v["name"]})
        _close_waiting(t)
        _event(t, "human", "运营选稿：%s" % v["name"], None if v.get("pass") else "注意：这一版没有通过自检")
    update(tid, f)
    _spawn(run_create_gift, tid)


def redo(tid, feedback):
    def f(t):
        if t["waiting_for"] != "pick":
            raise ValueError("现在不在选稿环节")
        if t["round"] >= CFG["max_rounds"]:
            raise ValueError("已到 %d 轮上限" % CFG["max_rounds"])
        t["human_actions"].append({"ts": _ts(), "node": "选稿", "action": "都不满意：" + feedback})
        _close_waiting(t)
        _event(t, "human", "运营要求重出一轮", feedback)
    update(tid, f)
    _spawn(run_planning, tid, feedback)


def _close_waiting(t):
    for ev in t["events"]:
        if ev["status"] == "waiting":
            ev["status"] = "done"
            ev["end_ts"] = _ts()


# ---------- 5. 建礼物 + 测试环境自检 ----------

def run_create_gift(tid):
    t = load(tid)
    v = t["variants"][t["picked"]]
    plan = t["plan"]
    u = plan.get("understanding", {})
    gift_id = t.get("gift_id") or "G" + _now().strftime("%m%d%H%M%S")
    gift = {"gift_id": gift_id, "name": plan["gift_name"], "value_diamonds": u.get("value_diamonds"),
            "image": v["spec"], "task_id": tid, "env": "测试环境", "status": "待复审", "created_at": _ts()}
    with _gift_lock:
        gifts = [g for g in _load_gifts() if g["gift_id"] != gift_id]
        gifts.append(gift)
        _save_gifts(gifts)
    chk = imaging.spec_check(os.path.join(FILES, v["spec"]), SPEC)
    name_ok = 0 < len(plan["gift_name"]) <= SPEC["gift_name_max_chars"]
    if not name_ok:
        chk["issues"].append("礼物名长度不符合")
        chk["pass"] = False

    def f(t):
        t["gift_id"] = gift_id
        _event(t, "step", "在礼物库创建礼物（测试环境）",
               {"礼物 ID": gift_id, "名称": plan["gift_name"], "价值": "%s 钻" % u.get("value_diamonds"), "素材": v["spec"]})
        _event(t, "step", "测试环境自检：尺寸、透明通道、体积、礼物名",
               "通过（%s KB）" % chk["file_kb"] if chk["pass"] else "不通过：" + "；".join(chk["issues"]),
               "done" if chk["pass"] else "failed")
        if not chk["pass"]:
            t["status"] = "waiting"
            t["waiting_for"] = "pick"
            t["picked"] = None
            _event(t, "ask", "规格不合格，请换一版或重出", None, "waiting")
            return
        t["status"] = "waiting"
        t["waiting_for"] = "review"
        _event(t, "ask", "已流转设计复审，等设计确认", None, "waiting")
    update(tid, f)


# ---------- 6. 人工节点二：设计复审 ----------

def review(tid, approve, comment=""):
    def f(t):
        if t["waiting_for"] != "review":
            raise ValueError("现在不在复审环节")
        _close_waiting(t)
        t["human_actions"].append({"ts": _ts(), "node": "复审", "action": ("通过" if approve else "驳回") + ("：" + comment if comment else "")})
        if approve:
            _event(t, "human", "设计复审通过", comment or None)
            t["status"] = "waiting"
            t["waiting_for"] = "schedule"
            t["schedule"]["suggested"] = t["plan"]["suggested_launch"]
            _event(t, "ask", "等运营确认上架时间",
                   "Agent 建议 %s（%s）" % (t["plan"]["suggested_launch"], t["plan"].get("launch_reason", "")), "waiting")
            return "approved"
        t["review_rejects"] = t.get("review_rejects", 0) + 1
        t["picked"] = None
        _event(t, "human", "设计复审驳回", comment or None)
        return "rejected"
    r = update(tid, f)
    if r == "approved":
        _gift_update(load(tid)["gift_id"], status="复审通过，待定上架时间")
    else:
        _gift_update(load(tid)["gift_id"], status="复审驳回")
        ask_pick(tid, "复审意见：%s。" % (comment or "无"))


# ---------- 7. 人工节点三：确认上架时间 → 定时上架 ----------

def schedule(tid, when):
    when = when.replace("T", " ")[:16]
    dt = datetime.datetime.strptime(when, "%Y-%m-%d %H:%M")
    if dt <= _now():
        raise ValueError("上架时间必须晚于现在")

    def f(t):
        if t["waiting_for"] != "schedule":
            raise ValueError("现在不在确认上架时间环节")
        _close_waiting(t)
        t["schedule"]["time"] = when
        t["status"] = "scheduled"
        t["waiting_for"] = None
        t["human_actions"].append({"ts": _ts(), "node": "确认上架时间", "action": when})
        _event(t, "human", "运营确认上架时间：%s" % when)
        _event(t, "step", "已创建定时上架任务", "到点自动上架", "running")
    update(tid, f)
    _gift_update(load(tid)["gift_id"], status="待上架（%s）" % when)


def _scheduler():
    while True:
        try:
            for name in os.listdir(TASKS):
                if not name.endswith(".json"):
                    continue
                tid = name[:-5]
                t = load(tid)
                if t["status"] != "scheduled":
                    continue
                dt = datetime.datetime.strptime(t["schedule"]["time"], "%Y-%m-%d %H:%M")
                if dt > _now():
                    continue

                def f(t):
                    for ev in t["events"]:
                        if ev["status"] == "running":
                            _event_set(t, ev["id"], status="done")
                    t["status"] = "done"
                    t["listed_at"] = _ts()
                    created = datetime.datetime.strptime(t["created_at"], "%Y-%m-%d %H:%M:%S")
                    first_pass = t["round"] == 1 and not t.get("review_rejects")
                    t["metrics"] = {
                        "提需到上架": "%.1f 分钟" % ((_now() - created).total_seconds() / 60),
                        "人工介入次数": len(t["human_actions"]),
                        "出图轮数": t["round"],
                        "选稿一次通过": "是" if first_pass else "否",
                        "生成花费": "%.2f 元" % t["cost"]["spent"],
                    }
                    _event(t, "step", "定时上架完成，礼物已上线（模拟）", t["metrics"])
                update(tid, f)
                _gift_update(t["gift_id"], status="已上架", env="线上（模拟）", listed_at=_ts())
        except Exception:
            traceback.print_exc()
        time.sleep(3)


# ---------- 入口 ----------

def _clean_source(source):
    """礼物策略线（giftops-mvp）的建议卡来源：只留下这几个字段，证据只给规划时参考。"""
    if not isinstance(source, dict) or not source.get("suggestion_id"):
        return None
    return {"suggestion_id": str(source["suggestion_id"])[:40], "type": str(source.get("type") or "")[:20],
            "params": source.get("params") if isinstance(source.get("params"), dict) else {},
            "evidence": str(source.get("evidence") or "")[:600], "edited": bool(source.get("edited"))}


def create_task(request, source=None):
    request = (request or "").strip()
    if not request:
        raise ValueError("需求不能为空")
    if not gen_models():
        raise ValueError("没有可用的出图模型，请检查 config.json")
    tid = _now().strftime("%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    t = {"id": tid, "request": request, "created_at": _ts(), "status": "running", "waiting_for": None,
         "round": 0, "plan": None, "variants": [], "picked": None, "gift_id": None, "gift_name": None,
         "schedule": {}, "cost": {"spent": 0.0, "estimate_round": 0.0}, "events": [], "human_actions": []}
    src = _clean_source(source)
    if src:
        t["source"] = src
    with _lock(tid):
        _event(t, "human", "运营提需（来自礼物建议卡 %s）" % src["suggestion_id"] if src else "运营提需", request)
        _save(t)
    _spawn(run_planning, tid)
    return tid


def approve_budget(tid, ok):
    def f(t):
        if t["waiting_for"] != "budget":
            raise ValueError("现在不在预算确认环节")
        _close_waiting(t)
        t["human_actions"].append({"ts": _ts(), "node": "预算确认", "action": "继续" if ok else "取消"})
        if not ok:
            t["status"] = "failed"
            t["waiting_for"] = None
            _event(t, "human", "运营取消（超预算）")
    update(tid, f)
    if ok:
        _spawn(cost_gate, tid, True)


def resume(tid):
    t = load(tid)
    if t["status"] != "interrupted":
        raise ValueError("任务没有中断")

    def f(t):
        for v in _round_variants(t):
            if v["status"] in ("generating", "generated"):
                v["status"] = "pending"
        _event(t, "info", "继续执行被中断的任务")
    update(tid, f)
    t = load(tid)
    if not t["plan"]:
        t["round"] -= 1
        _save(t)
        _spawn(run_planning, tid)
    elif any(v["status"] == "pending" for v in _round_variants(t)):
        _spawn(cost_gate, tid)
    else:
        ask_pick(tid)


def recover_on_start():
    for name in os.listdir(TASKS):
        if name.endswith(".json"):
            tid = name[:-5]

            def f(t):
                if t["status"] == "running":
                    t["status"] = "interrupted"
                    for ev in t["events"]:
                        if ev["status"] == "running":
                            ev["status"] = "failed"
                    _event(t, "error", "服务重启，任务中断，可点“继续”", None, "failed")
            update(tid, f)
    threading.Thread(target=_scheduler, daemon=True).start()
