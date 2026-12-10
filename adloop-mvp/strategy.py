"""AI 策略中心（PRD 3.4）+ 裂变工坊回填 + V2 效果追踪。

分工：规则引擎判断要不要出建议、算好全部数字、定好回填参数；
大模型只把规则结果写成人能读的建议卡和出图提示词，不能改数字和回填值。
"""
import concurrent.futures as cf
import datetime as dt
import json
import random
import re
import uuid

import sim
from analytics import TH, as_of, asset_stats, baselines, has_mmp, quadrants, tag_table, top_n
from common import (CFG, CHANNEL_RATIOS, DIMS, MARKETS, TAXONOMY, LLMError, _lock, all_assets, chat_json, db,
                     extreme_words, llm_available, next_asset_id, now_iso, valid_tags)

FT = CFG["fatigue"]
CB = CFG["combo"]
DIM_CN = {d: TAXONOMY[d]["label"] for d in DIMS}


def _r(x, n=4):
    return None if x is None else round(x, n)


def _tag_index(rows, market):
    """{(dim, value): row}，只含进排行的标签。"""
    return {(t["dim"], t["value"]): t for t in rows if t["ranked"]}


def _best(idx, dim, metric, exclude=None, guard=None):
    """guard=(指标, 下限)：例如冷门高价值组换钩子时，要求新钩子 ROAS 指数不低于 1，避免为了点击牺牲转化。"""
    cands = [t for (d, v), t in idx.items() if d == dim and v != exclude and t.get(metric) is not None]
    if guard:
        g, lo = guard
        cands = [t for t in cands if t.get(g) is None or (t[g] >= lo if g != "cpi_idx" else t[g] <= lo)]
    if not cands:
        return None
    rev = metric != "cpi_idx"
    return sorted(cands, key=lambda t: t[metric], reverse=rev)[0]


def _tag_brief(t):
    return {"dim": DIM_CN[t["dim"]], "value": t["value"], "ctr_idx": _r(t["ctr_idx"], 2),
            "cpi_idx": _r(t["cpi_idx"], 2), "roas_idx": _r(t["roas_idx"], 2), "assets": t["n"]}


# ---------------- 规则 ----------------
def rule_fatigue(conn, end, assets, base14, idx_by_mkt):
    w = FT["window_days"]
    r_start, r_end = (end - dt.timedelta(days=w - 1)).isoformat(), end.isoformat()
    p_end = end - dt.timedelta(days=w)
    p_start = (p_end - dt.timedelta(days=w - 1)).isoformat()
    recent = asset_stats(conn, r_start, r_end)
    prior = asset_stats(conn, p_start, p_end.isoformat())
    # “爆款”：前 7 天（不含近 3 天）消耗在本组排前 20%
    h_end = p_end
    hist = asset_stats(conn, (h_end - dt.timedelta(days=6)).isoformat(), h_end.isoformat())
    groups = {}
    for aid, s in hist.items():
        a = assets.get(aid)
        if a:
            groups.setdefault((a["channel"], a["market"]), []).append((s["spend"], aid))
    tops = set()
    for g, lst in groups.items():
        lst.sort(reverse=True)
        k = top_n(len(lst), FT["spend_top_pct"], 1)
        tops.update(aid for _, aid in lst[:k])
    out = []
    for aid in tops:
        r, p = recent.get(aid), prior.get(aid)
        if not r or not p or not r["eligible"] or not p["eligible"] or not p["ctr"]:
            continue
        spend_drop = 1 - (r["spend"] / w) / (p["spend"] / w)
        ctr_drop = 1 - r["ctr"] / p["ctr"]
        if spend_drop < FT["spend_drop"] or ctr_drop < FT["ctr_drop"]:
            continue
        a = assets[aid]
        idx = idx_by_mkt[a["market"]]
        own = [idx[(d, a["tags"][d])] for d in DIMS if (d, a["tags"][d]) in idx]
        if not own:
            continue
        own.sort(key=lambda t: t["ctr_idx"] or 0)
        weak, strong = own[0], own[-1]
        repl = _best(idx, weak["dim"], "ctr_idx", exclude=weak["value"])
        if not repl or (repl["ctr_idx"] or 0) <= (weak["ctr_idx"] or 0):
            continue
        new_tags = dict(a["tags"])
        new_tags[weak["dim"]] = repl["value"]
        out.append({
            "type": "衰退换血", "actionable": 1, "dedupe": "fatigue:%s" % aid,
            "facts": {
                "asset_id": aid, "channel": a["channel"], "market": a["market"], "tags": a["tags"],
                "prior_window": [p_start, p_end.isoformat()], "recent_window": [r_start, r_end],
                "prior": {"daily_spend": _r(p["spend"] / w, 2), "ctr": _r(p["ctr"]), "imp": p["imp"]},
                "recent": {"daily_spend": _r(r["spend"] / w, 2), "ctr": _r(r["ctr"]), "imp": r["imp"]},
                "spend_drop": _r(spend_drop, 3), "ctr_drop": _r(ctr_drop, 3),
                "rule": "前7天消耗本组前%d%%；近%d天日均消耗降≥%d%%且CTR降≥%d%%" % (
                    FT["spend_top_pct"] * 100, w, FT["spend_drop"] * 100, FT["ctr_drop"] * 100),
                "strong_tag": _tag_brief(strong), "weak_tag": _tag_brief(weak), "replacement": _tag_brief(repl),
                "tag_window_days": 14,
            },
            "prefill": {"channel": a["channel"], "market": a["market"], "tags": new_tags, "parent_asset_id": aid,
                        "variants": 3, "keep": [d for d in DIMS if d != weak["dim"]], "changed": [weak["dim"]]},
        })
    return out


def rule_combo(conn, assets, stats14, idx_by_mkt):
    out = []
    for mk, idx in idx_by_mkt.items():
        subs = sorted([t for (d, _), t in idx.items() if d == "subject" and t["ctr_idx"]],
                      key=lambda t: -t["ctr_idx"])
        cps = sorted([t for (d, _), t in idx.items() if d == "copy_type" and t["cpi_idx"]],
                     key=lambda t: t["cpi_idx"])
        ks, kc = top_n(len(subs), CB["top_pct"], CB["min_top_n"]), top_n(len(cps), CB["top_pct"], CB["min_top_n"])
        tried = {(a["tags"].get("subject"), a["tags"].get("copy_type"))
                 for aid, a in assets.items() if a["market"] == mk and aid in stats14 and stats14[aid]["eligible"]}
        n = 0
        for i, s in enumerate(subs[:ks]):
            for j, c in enumerate(cps[:kc]):
                if (s["value"], c["value"]) in tried or n >= CB["max_cards_per_market"]:
                    continue
                tags = {"subject": s["value"], "copy_type": c["value"]}
                for d in ("background", "color_tone", "hook_type"):
                    b = _best(idx, d, "ctr_idx")
                    tags[d] = b["value"] if b else TAXONOMY[d]["values"][0]
                # 渠道：该主体在本业务场景 CTR 指数最高的渠道
                ch_rank = {}
                for aid in s["assets"]:
                    ch_rank.setdefault(assets[aid]["channel"], 0)
                    ch_rank[assets[aid]["channel"]] += stats14[aid]["spend"]
                channel = max(ch_rank, key=ch_rank.get) if ch_rank else next(iter(sim.CHANNEL))
                out.append({
                    "type": "高潜组合", "actionable": 1, "dedupe": "combo:%s:%s:%s" % (mk, s["value"], c["value"]),
                    "facts": {"market": mk, "subject": _tag_brief(s), "copy": _tag_brief(c),
                              "subject_rank": i + 1, "copy_rank": j + 1, "subjects_ranked": len(subs),
                              "copies_ranked": len(cps), "never_combined": True, "tag_window_days": 14,
                              "rule": "同业务场景主体CTR指数前%d名 × 文案CPA指数前%d名，且从未在同一张达标素材上组合" % (ks, kc),
                              "other_dims_from": "其余三个维度取本业务场景CTR指数最高的标签"},
                    "prefill": {"channel": channel, "market": mk, "tags": tags, "parent_asset_id": None, "variants": 3,
                                "keep": [], "changed": DIMS},
                })
                n += 1
    return out


def rule_quadrant(assets, quad, idx_by_mkt):
    out = []
    by = {}
    for q in quad:
        by.setdefault((q["market"], q["quadrant"]), []).append(q)
    for (mk, qd), lst in sorted(by.items()):
        lst.sort(key=lambda q: -q["spend"])
        idx = idx_by_mkt[mk]
        if qd == "淘汰":
            out.append({"type": "淘汰预警", "actionable": 0, "dedupe": "kill:%s:%s" % (mk, ",".join(sorted(
                q["asset_id"] for q in lst))),
                        "facts": {"market": mk, "quadrant": qd,
                                  "assets": [{"asset_id": q["asset_id"], "channel": q["channel"],
                                              "ctr": _r(q["ctr"]), q["y_metric"]: _r(q["y"], 3),
                                              "ctr_median": _r(q["ctr_median"]), "y_median": _r(q["y_median"], 3),
                                              "spend_7d": _r(q["spend"], 2)} for q in lst],
                                  "y_metric": lst[0]["y_metric"],
                                  "rule": "同组（渠道×业务场景）CTR 与 %s 都劣于中位数" % (
                                      "首日ROI" if lst[0]["y_metric"] == "roas" else "CPA")},
                        "prefill": None})
            continue
        if qd not in ("标题党/错位", "冷门高价值"):
            continue
        for q in lst[:1]:
            a = assets[q["asset_id"]]
            tags = dict(a["tags"])
            if qd == "冷门高价值":
                g = ("roas_idx", 1.0) if q["y_metric"] == "roas" else ("cpi_idx", 1.0)
                b = _best(idx, "hook_type", "ctr_idx", exclude=tags["hook_type"], guard=g)
                change, why = "hook_type", "保留内核，换前 3 秒钩子提升点击"
            else:
                metric = "roas_idx" if q["y_metric"] == "roas" else "cpi_idx"
                b = _best(idx, "hook_type", metric, exclude=tags["hook_type"], guard=("ctr_idx", 0.9))
                change, why = "hook_type", "收敛夸张度：换成转化更好的钩子"
            if not b:
                continue
            old = idx.get(("hook_type", tags["hook_type"]))
            tags[change] = b["value"]
            out.append({"type": "四象限·" + qd, "actionable": 1, "dedupe": "quad:%s:%s" % (qd, q["asset_id"]),
                        "facts": {"asset_id": q["asset_id"], "channel": q["channel"], "market": mk, "quadrant": qd,
                                  "ctr": _r(q["ctr"]), "ctr_median": _r(q["ctr_median"]), "y_metric": q["y_metric"],
                                  "y": _r(q["y"], 3), "y_median": _r(q["y_median"], 3), "spend_7d": _r(q["spend"], 2),
                                  "tags": a["tags"], "action": why,
                                  "old_hook": _tag_brief(old) if old else None, "new_hook": _tag_brief(b),
                                  "rule": "同组中位数切分：CTR %s中位数，%s %s中位数" % (
                                      "≥" if qd == "标题党/错位" else "<", q["y_metric"].upper(),
                                      "劣于" if qd == "标题党/错位" else "优于")},
                        "prefill": {"channel": q["channel"], "market": mk, "tags": tags,
                                    "parent_asset_id": q["asset_id"], "variants": 3,
                                    "keep": [d for d in DIMS if d != change], "changed": [change]}})
    return out


# ---------------- 文案（大模型） ----------------
WRITER_SYSTEM = """你是国内秀场直播和语聊房买量素材的投放策略助手。输入是规则引擎已经算好的一张建议卡的事实（JSON）。
把它写成优化师一眼能看懂的中文建议卡。严格要求：
1. 只能使用输入里出现的数字，不得自己计算新数字或编造数据；百分比可以把小数换算成百分数（0.153 → 15.3%）。
2. 不得改动回填参数（prefill），不得建议调用广告后台修改预算或关停计划，只能建议“人工决定”。
3. 指数含义：CTR指数 1.25 = 比同渠道同业务场景平均高 25%。CPA（激活成本）越低越好；首日 ROI 越高越好。进房率（秀场）和上麦率（语聊）是进房或上麦人数除以点击。写给人看时不要出现 CPI、ROAS 这两个英文缩写。
4. 遵守广告法：标题、结论、依据和提示词里不要出现极限词。禁止：最、第一、绝对、100%、顶级、国家级、唯一、首个，以及最高、最大、最佳、极致。允许白名单：最近、最后、最终。
5. prompt 字段写一段英文出图提示词，描述画面主体、背景、色调和开篇钩子，面向国内秀场直播或语聊房。不要国旗、宗教、政治、低俗、未成年人不当内容，不要烟酒赌博，并以 "no text, no letters, no logos" 结尾。不适用（如淘汰预警）时为空字符串。
输出 JSON：{"title": "≤24字标题", "summary": "2-3句话的结论和建议", "reasons": ["依据1（引用数字）", "依据2", "..."], "prompt": "..."}"""


def _template_text(c):
    f, t = c["facts"], c["type"]
    if t == "衰退换血":
        return {"title": "%s 进入衰退期" % f["asset_id"],
                "summary": "近 %d 天日均消耗降 %.0f%%、CTR 降 %.0f%%。建议保留%s「%s」，把%s「%s」换成「%s」，生成 3 版变体冷启动。" % (
                    FT["window_days"], f["spend_drop"] * 100, f["ctr_drop"] * 100, f["strong_tag"]["dim"],
                    f["strong_tag"]["value"], f["weak_tag"]["dim"], f["weak_tag"]["value"], f["replacement"]["value"]),
                "reasons": [f["rule"]], "prompt": ""}
    if t == "高潜组合":
        return {"title": "试试「%s」×「%s」" % (f["subject"]["value"], f["copy"]["value"]),
                "summary": "%s两者单项都排前列，但从未组合过。" % MARKETS.get(f["market"], f["market"]),
                "reasons": [f["rule"]], "prompt": ""}
    if t == "淘汰预警":
        return {"title": "%s 有 %d 张素材落入淘汰区" % (MARKETS.get(f["market"], f["market"]), len(f["assets"])),
                "summary": "CTR 和转化都低于同组中位数，建议人工评估是否停投。", "reasons": [f["rule"]], "prompt": ""}
    return {"title": "%s：%s" % (f["asset_id"], f["quadrant"]), "summary": f["action"], "reasons": [f["rule"]],
            "prompt": ""}


_NUM = re.compile(r"(?<![A-Za-z0-9_.])-?\d+(?:\.\d+)?")
_STRIP = re.compile(r"(MKT|GIFT|SUG)_[\w]+|\d{4}-\d{2}-\d{2}|\d{1,2}-\d{2}(?=\D|$)|\d+:\d+")


def _allowed_numbers(payload):
    """事实里出现的所有数字，加上常见换算（小数→百分数、指数→高/低百分之几、列表长度）。"""
    vals = set()

    def walk(x):
        if isinstance(x, bool):
            return
        if isinstance(x, (int, float)):
            v = float(x)
            vals.update({v, v * 100, abs(1 - v) * 100, abs(v) * 100})
        elif isinstance(x, str):
            for m in _NUM.findall(_STRIP.sub(" ", x)):
                vals.add(float(m))
        elif isinstance(x, dict):
            for k, v in x.items():
                walk(k)
                walk(v)
        elif isinstance(x, list):
            vals.add(float(len(x)))
            for v in x:
                walk(v)
    walk(payload)
    vals.update({3.0, 7.0, 14.0})  # 统计窗口天数
    return vals


def check_numbers(text, payload):
    """返回写卡文案里在事实中找不到的数字（防止大模型自己编数或数错）。"""
    allowed = _allowed_numbers(payload)
    bad = []
    for m in _NUM.findall(_STRIP.sub(" ", text)):
        d = len(m.split(".")[1]) if "." in m else 0
        n = float(m)
        if not any(abs(n - a) <= 0.5 * 10 ** -d + 1e-9 for a in allowed):
            bad.append(m)
    return bad


def _writer_payload(obj):
    """给大模型看的事实：内部键 cpi / roas 换成页面上的叫法，避免建议卡写回旧指标名。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "y_metric":
                out[k] = {"roas": "首日ROI", "cpi": "CPA"}.get(v, v)
            elif k == "cpi_idx":
                out["cpa_idx"] = _writer_payload(v)
            elif k == "roas_idx":
                out["roi_idx"] = _writer_payload(v)
            else:
                out[k] = _writer_payload(v)
        return out
    if isinstance(obj, list):
        return [_writer_payload(v) for v in obj]
    return obj


def write_card(c):
    if not llm_available():
        return _template_text(c), "模板（无大模型密钥）"
    payload = _writer_payload({"type": c["type"], "facts": c["facts"], "prefill": c["prefill"]})
    msgs = [{"role": "system", "content": WRITER_SYSTEM},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
    note = ""
    for attempt in range(2):
        try:
            out, meta = chat_json(msgs)
            res = {"title": str(out.get("title", ""))[:40], "summary": str(out.get("summary", "")),
                   "reasons": [str(x) for x in out.get("reasons", [])][:6], "prompt": str(out.get("prompt", ""))}
            if not res["title"] or not res["summary"]:
                raise LLMError("缺字段")
            blob = " ".join([res["title"], res["summary"]] + res["reasons"] + [res["prompt"]])
            bad = check_numbers(" ".join([res["title"], res["summary"]] + res["reasons"]), payload)
            banned = extreme_words(blob)
            if not bad and not banned:
                return res, "DeepSeek（%ss%s）" % (meta["secs"], note)
            bits = []
            if bad:
                bits.append("这些数字在输入事实里找不到：%s。请只用输入里的数字重写，数量请数清楚列表长度。" % "、".join(bad))
            if banned:
                bits.append("含有广告法极限词：%s。请删掉。单字“最”不要用，最近、最后、最终可以保留。" % "、".join(banned))
            note = "，第 2 次通过核对"
            msgs = msgs + [{"role": "assistant", "content": json.dumps(out, ensure_ascii=False)},
                           {"role": "user", "content": " ".join(bits)}]
        except Exception as e:  # noqa
            return _template_text(c), "模板（大模型失败：%s）" % str(e)[:60]
    why = []
    if bad:
        why.append("数字 " + "、".join(bad[:5]))
    if banned:
        why.append("极限词 " + "、".join(banned))
    return _template_text(c), "模板（大模型两次都没通过：%s）" % "；".join(why)


# ---------------- 扫描 ----------------
def scan():
    t0 = dt.datetime.now()
    conn = db()
    try:
        end = as_of(conn)
        if not end:
            return {"error": "还没有导入投放数据"}
        assets = all_assets(conn)
        s14 = asset_stats(conn, (end - dt.timedelta(days=13)).isoformat(), end.isoformat())
        b14 = baselines(s14, assets)
        idx_by_mkt = {mk: _tag_index(tag_table(s14, assets, b14, market=mk), mk) for mk in MARKETS}
        s7 = asset_stats(conn, (end - dt.timedelta(days=6)).isoformat(), end.isoformat())
        quad = quadrants(s7, assets, has_mmp(conn))
        cards = rule_fatigue(conn, end, assets, b14, idx_by_mkt) + rule_combo(conn, assets, s14, idx_by_mkt) + \
            rule_quadrant(assets, quad, idx_by_mkt)
        existing = {r[0] for r in conn.execute("SELECT dedupe_key FROM suggestions WHERE as_of=?", (end.isoformat(),))}
    finally:
        conn.close()
    new = [c for c in cards if c["dedupe"] not in existing]
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        texts = list(ex.map(write_card, new))
    with _lock:
        conn = db()
        for c, (txt, writer) in zip(new, texts):
            sid = "SUG_%s_%s" % (end.strftime("%m%d"), uuid.uuid4().hex[:4])
            conn.execute("INSERT INTO suggestions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (sid, c["dedupe"], c["type"], c["actionable"], "待处理",
                          json.dumps(c["facts"], ensure_ascii=False),
                          json.dumps(c["prefill"], ensure_ascii=False) if c["prefill"] else None,
                          txt["title"], txt["summary"], json.dumps(txt["reasons"], ensure_ascii=False),
                          txt["prompt"], writer, None, end.isoformat(), now_iso(), None))
        conn.commit()
        conn.close()
    return {"as_of": end.isoformat(), "rules_hit": len(cards), "new_cards": len(new),
            "skipped_existing": len(cards) - len(new), "secs": round((dt.datetime.now() - t0).total_seconds(), 1),
            "by_type": {t: sum(1 for c in new if c["type"] == t) for t in {c["type"] for c in new}}}


def list_suggestions():
    conn = db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM suggestions ORDER BY created_at DESC, suggestion_id")]
    conn.close()
    for r in rows:
        for f in ("facts", "prefill", "reasons"):
            r[f] = json.loads(r[f]) if r[f] else None
    return rows


def decide(sid, action, reason=None):
    with _lock:
        conn = db()
        r = conn.execute("SELECT * FROM suggestions WHERE suggestion_id=?", (sid,)).fetchone()
        if not r:
            conn.close()
            raise ValueError("没有这张建议卡")
        if action == "adopt":
            if not r["actionable"]:
                conn.close()
                raise ValueError("这张卡只是预警，不能一键生成")
            if r["status"] == "已忽略":
                conn.close()
                raise ValueError("已忽略的卡不能再采纳")
            st = r["status"] if r["status"] in ("已采纳", "已生成") else "已采纳"
            conn.execute("UPDATE suggestions SET status=?, decided_at=COALESCE(decided_at, ?) WHERE suggestion_id=?",
                         (st, now_iso(), sid))
        else:
            if r["status"] in ("已采纳", "已生成"):
                conn.close()
                raise ValueError("已采纳的卡不能忽略")
            if not reason:
                conn.close()
                raise ValueError("忽略需要选原因")
            conn.execute("UPDATE suggestions SET status='已忽略', ignore_reason=?, decided_at=? WHERE suggestion_id=?",
                         (reason, now_iso(), sid))
        conn.commit()
        conn.close()
    return [s for s in list_suggestions() if s["suggestion_id"] == sid][0]


# ---------------- 裂变工坊 ----------------
def workshop_submit(form):
    tags = form.get("tags") or {}
    if not valid_tags(tags):
        raise ValueError("标签必须从词表里选，五个维度都要填")
    ratios = [r for r in form.get("ratios", []) if r in CHANNEL_RATIOS.get(form.get("channel"), [])]
    langs = ["zh"]
    copies = [c.strip() for c in form.get("copies", []) if c and c.strip()][:3]
    if not ratios or not copies:
        raise ValueError("比例和文案至少各选一个，且比例要符合该渠道")
    if len(ratios) * len(copies) > 24:
        raise ValueError("单张底图最多 24 张成图（比例 × 文案）")
    channel, market = form.get("channel"), form.get("market")
    if channel not in sim.CHANNEL or market not in sim.MARKET:
        raise ValueError("渠道或业务场景不对")
    bases = max(1, min(int(form.get("variants", 1)), 4))
    sid, parent = form.get("suggestion_id") or None, form.get("parent_asset_id") or None
    with _lock:
        conn = db()
        if sid:
            r = conn.execute("SELECT status, prefill FROM suggestions WHERE suggestion_id=?", (sid,)).fetchone()
            if not r or r["status"] not in ("已采纳", "已生成"):
                conn.close()
                raise ValueError("建议卡未采纳")
        end = as_of(conn) or dt.date.today()
        launch = end + dt.timedelta(days=1)
        day = end.strftime("%Y%m%d")
        created, spec = [], {"suggestion_id": sid, "tags": tags, "copies": copies, "prompt": form.get("prompt"),
                             "channel": channel, "market": market, "bases": []}
        for b in range(bases):
            base_id = next_asset_id(conn, day)
            _insert(conn, base_id, channel, market, "1:1", "none", None, parent, sid, "底图（AI 建议）" if sid else "底图",
                    "出图中", launch, None, form.get("prompt"), tags)
            outs = []
            for ratio in ratios:
                for lang in langs:
                    for ci, copy in enumerate(copies):
                        aid = next_asset_id(conn, day)
                        _insert(conn, aid, channel, market, ratio, "zh-CN",
                                base_id, parent, sid, "AI 建议裂变" if sid else "人工裂变", "出图中", launch,
                                "文案%d：%s" % (ci + 1, copy), form.get("prompt"), tags)
                        created.append(aid)
                        outs.append({"asset_id": aid, "ratio": ratio, "lang": lang, "copy": copy})
            spec["bases"].append({"base_id": base_id, "k": b, "outputs": outs})
        if sid:
            conn.execute("UPDATE suggestions SET status='已生成' WHERE suggestion_id=?", (sid,))
        conn.commit()
        conn.close()
    import creative
    job_id = creative.start(spec)
    return {"job_id": job_id, "created": created, "count": len(created), "bases": bases,
            "layers": bases * 2, "launch_date": launch.isoformat()}


def _insert(conn, aid, ch, mk, ratio, lang, base, parent, sid, source, status, launch, copy, prompt, tags):
    conn.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (aid, "marketing_ad", ch, mk, ratio, lang, base, parent, sid, source, status, launch.isoformat(),
                  copy, prompt, now_iso()))
    conn.execute("INSERT INTO asset_tag_versions VALUES(?,?,?,?,?,?)",
                 (aid, 1, json.dumps(tags, ensure_ascii=False), "系统", "裂变自动打标", now_iso()))


def edit_tags(aid, tags, reason, who="优化师"):
    if not valid_tags(tags):
        raise ValueError("标签必须从词表里选")
    if not reason:
        raise ValueError("改标签要写原因")
    with _lock:
        conn = db()
        from common import current_tags
        _, v = current_tags(conn, aid)
        if not v:
            conn.close()
            raise ValueError("没有这个素材")
        conn.execute("INSERT INTO asset_tag_versions VALUES(?,?,?,?,?,?)",
                     (aid, v + 1, json.dumps(tags, ensure_ascii=False), who, reason, now_iso()))
        conn.commit()
        conn.close()
    return v + 1


# ---------------- 模拟 V2 上线 7 天 + KPI ----------------
def simulate_v2(days=7):
    """给还没有投放数据的新素材（非底图）模拟 7 天投放；同时为每个组造 4 张同期人工素材作对照。
    数据标记为 SIM，不计入覆盖率，也不会推动“数据截止日”。"""
    rng = random.Random()
    with _lock:
        conn = db()
        end = as_of(conn)
        assets = all_assets(conn)
        has = {r[0] for r in conn.execute("SELECT DISTINCT asset_id FROM ad_perf WHERE asset_id IS NOT NULL")}
        todo = [a for a in assets.values() if a["status"] in ("已通过", "已通过（模拟）") and a["asset_id"] not in has]
        if not todo:
            conn.close()
            return {"simulated": 0, "msg": "没有审核通过、待上线的新素材：先在裂变工坊出图并审核通过"}
        groups = {(a["channel"], a["market"]) for a in todo}
        day = end.strftime("%Y%m%d")
        launch = end + dt.timedelta(days=1)
        for ch, mk in groups:
            for _ in range(4):
                tags = {d: rng.choice(TAXONOMY[d]["values"]) for d in DIMS}
                aid = next_asset_id(conn, day)
                _insert(conn, aid, ch, mk, "9:16" if ch != "Meta" else "1:1", "ar-" + mk, None, None, None,
                        "人工新素材（模拟对照）", "已通过（模拟）", launch, None, None, tags)
                todo.append({"asset_id": aid, "channel": ch, "market": mk, "tags": tags, "launch_date":
                             launch.isoformat(), "aspect_ratio": "9:16", "language": "ar"})
        s, e = launch, launch + dt.timedelta(days=days - 1)
        n = 0
        exec_noise = {}
        for a in todo:
            # 新素材：标签效应减半（新组合不一定复现历史效果），同一底图的裂变共享一个“执行质量”随机数
            key = a.get("base_asset_id") or a["asset_id"]
            if key not in exec_noise:
                exec_noise[key] = rng.lognormvariate(0, 0.18)
            for r in sim.daily_rows(a, s, e, rng, 60, noise=exec_noise[key], shrink=0.5):
                name = sim.ad_name(a)
                conn.execute("INSERT OR REPLACE INTO ad_perf VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (r["date"], a["channel"], name, a["asset_id"], r["impressions"], r["clicks"], r["spend"],
                              r["installs"], None, "SIM"))
                conn.execute("INSERT OR REPLACE INTO mmp_perf VALUES(?,?,?,?,?,?,?,?)",
                             (r["date"], a["channel"], name, a["asset_id"], r["mmp_installs"], r["revenue_d0"],
                              r["d1"], "SIM"))
            n += 1
        conn.commit()
        conn.close()
    return {"simulated": n, "window": [s.isoformat(), e.isoformat()]}


def kpis():
    from analytics import coverage
    conn = db()
    try:
        cov = coverage(conn)
        sug = [dict(r) for r in conn.execute("SELECT * FROM suggestions")]
        shown = [s for s in sug if s["actionable"]]
        adopted = [s for s in shown if s["status"] in ("已采纳", "已生成")]
        ignored = [s for s in shown if s["status"] == "已忽略"]
        ign_reasons = {}
        for s in ignored:
            ign_reasons[s["ignore_reason"]] = ign_reasons.get(s["ignore_reason"], 0) + 1
        # 迭代有效性：V2（带 suggestion_id 的裂变）上线 7 天 CTR vs 父素材衰退窗口 CTR
        rows = []
        for s in sug:
            if s["status"] != "已生成":
                continue
            facts = json.loads(s["facts"])
            r = conn.execute(
                "SELECT SUM(p.clicks) c, SUM(p.impressions) i, COUNT(DISTINCT p.asset_id) n FROM ad_perf p "
                "JOIN assets a ON a.asset_id=p.asset_id WHERE a.suggestion_id=? AND p.import_id='SIM'",
                (s["suggestion_id"],)).fetchone()
            v2 = r["c"] / r["i"] if r["i"] else None
            parent_ctr = facts.get("recent", {}).get("ctr") if s["type"] == "衰退换血" else facts.get("ctr")
            pa = json.loads(s["prefill"]) if s["prefill"] else {}
            c = conn.execute(
                "SELECT SUM(p.clicks) c, SUM(p.impressions) i FROM ad_perf p JOIN assets a ON a.asset_id=p.asset_id "
                "WHERE a.source='人工新素材（模拟对照）' AND a.channel=? AND a.market=? AND p.import_id='SIM'",
                (pa.get("channel"), pa.get("market"))).fetchone()
            ctrl = c["c"] / c["i"] if c["i"] else None
            rows.append({"suggestion_id": s["suggestion_id"], "type": s["type"], "title": s["title"],
                         "parent_asset_id": pa.get("parent_asset_id"), "channel": pa.get("channel"),
                         "market": pa.get("market"), "v2_assets": r["n"], "v2_ctr": v2,
                         "parent_ctr": parent_ctr,
                         "lift": (v2 / parent_ctr - 1) if v2 and parent_ctr else None,
                         "control_ctr": ctrl, "vs_control": (v2 / ctrl - 1) if v2 and ctrl else None})
        return {"coverage": cov, "suggestions_total": len(sug), "actionable_shown": len(shown),
                "adopted": len(adopted), "ignored": len(ignored), "ignore_reasons": ign_reasons,
                "adoption_rate": len(adopted) / len(shown) if shown else None, "effect": rows,
                "targets": {"coverage": 0.9, "adoption_rate": 0.3, "lift": 0.15}}
    finally:
        conn.close()
