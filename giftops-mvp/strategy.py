"""礼物建议（PRD 模块四 4.4 / 4.5）+ 一键提需 + 上架后效果（第 5 节）。

这是单独的礼物运营策略线：只读礼物日报，只输出礼物运营策略，只回填礼物生产 Agent。
不读、不引用任何广告 / 投放数据。

分工：规则引擎判断要不要出卡、算好全部数字、定好提需参数；
大模型只把规则结果写成建议卡和一句话提需，不能改数字，也不能给价格建议。
"""
import concurrent.futures as cf
import datetime as dt
import json
import random
import re
import statistics
import urllib.error
import urllib.request
import uuid

import sim
from analytics import NEW_DAYS, TH, age_on, compute, on_shelf, quadrants, tag_table, top_n
from common import (CFG, MARKETS, RANK_DIMS, TAXONOMY, TIERS, LLMError, _lock, all_gifts, as_of, chat_json, db,
                    llm_available, next_gift_id, now_iso, price_tier, tier_range)

R = CFG["rules"]
FX_ORDER = TAXONOMY["fx_level"]["values"]
ACTIONABLE = {"衰退改版", "货架缺口", "节日备货", "尝鲜款增强"}


def _r(x, n=3):
    return None if x is None else round(x, n)


def _brief(s):
    """一个 (礼物, 业务场景) 的指标摘要。"""
    return {"daily_rev": _r(s["daily_rev"], 0), "conv": _r(s["conv"], 4), "repeat": _r(s["repeat"], 3),
            "rev_idx": _r(s.get("rev_idx"), 2), "conv_idx": _r(s.get("conv_idx"), 2),
            "repeat_idx": _r(s.get("repeat_idx"), 2), "panel_uv": s["uv"], "senders": s["senders"],
            "days": s["days"], "panel_slot": s["slot"]}


def _price_ref(gifts, end, tier, mk, theme=None):
    """同档（同题材）在架礼物的价格分布，只作参考，不输出“改成多少钻”。"""
    ps = sorted(g["price_diamonds"] for g in on_shelf(gifts, end, mk)
                if g["price_tier"] == tier and (theme is None or g["tags"]["theme"] == theme))
    return ps


def _best_tag(rows, dim, exclude=None):
    c = [t for t in rows if t["dim"] == dim and t["ranked"] and t["value"] != exclude and t["rev_idx"]]
    return max(c, key=lambda t: t["rev_idx"]) if c else None


def _merge(hits):
    """同一张卡在多个业务场景命中时合并成一张：facts 按业务场景分开写。"""
    out = {}
    for h in hits:
        c = out.setdefault(h["dedupe"], {**h, "facts": {"common": h["common"], "by_market": {}}, "markets": []})
        c["facts"]["by_market"][h["market"]] = h["mk_facts"]
        c["markets"].append(h["market"])
    for c in out.values():
        c["prefill"] = dict(c["prefill"], markets=c["markets"]) if c.get("prefill") else None
        for k in ("common", "mk_facts", "market"):
            c.pop(k, None)
    return list(out.values())


# ---------------- 规则 ----------------
def rule_decline(conn, gifts, end, s14, b14):
    D = R["decline"]
    w = D["window_days"]
    rs, re_ = end - dt.timedelta(days=w - 1), end
    ps, pe = end - dt.timedelta(days=2 * w - 1), end - dt.timedelta(days=w)
    he = ps - dt.timedelta(days=1)
    hs = he - dt.timedelta(days=D["history_days"] - 1)
    recent, _ = compute(conn, gifts, rs, re_)
    prior, _ = compute(conn, gifts, ps, pe)
    hist, _ = compute(conn, gifts, hs, he)
    groups = {}
    for k, s in hist.items():
        if s["days"] and s["daily_rev"]:
            groups.setdefault((s["tier"], s["market"]), []).append((s["daily_rev"], k))
    tops = set()
    for lst in groups.values():
        lst.sort(reverse=True)
        tops.update(k for _, k in lst[:top_n(len(lst), D["top_pct"])])
    hits = []
    for k in tops:
        gid, mk = k
        g = gifts[gid]
        r, p = recent.get(k), prior.get(k)
        if age_on(g, end) < D["min_days_listed"] or not r or not p:
            continue
        if r["event_days"] or p["event_days"] or not r["eligible"] or not p["eligible"]:
            continue
        rev_drop = 1 - r["daily_rev"] / p["daily_rev"]
        conv_drop = 1 - r["conv"] / p["conv"]
        if rev_drop < D["revenue_drop"] or conv_drop < D["conv_drop"]:
            continue
        rows = tag_table(s14, gifts, b14, market=mk, tier=g["price_tier"], dims=["style", "fx_level"])
        own = next((t for t in rows if t["dim"] == "style" and t["value"] == g["tags"]["style"]), None)
        best = _best_tag(rows, "style", exclude=g["tags"]["style"])
        new = dict(g["tags"])
        change = None
        own_idx = own["rev_idx"] if own and own["ranked"] and own["rev_idx"] else 1.0
        if best and best["rev_idx"] > own_idx:
            new["style"] = best["value"]
            change = "style"
        elif FX_ORDER.index(g["tags"]["fx_level"]) < len(FX_ORDER) - 1:
            new["fx_level"] = FX_ORDER[FX_ORDER.index(g["tags"]["fx_level"]) + 1]
            change = "fx_level"
        if not change:
            continue
        hits.append({
            "type": "衰退改版", "dedupe": "decline:%s" % gid, "gift_id": gid, "market": mk,
            "common": {"gift_id": gid, "name": g["name"], "price_diamonds": g["price_diamonds"],
                       "price_tier": g["price_tier"], "tags": g["tags"], "days_listed": age_on(g, end),
                       "history_window": [hs.isoformat(), he.isoformat()],
                       "prior_window": [ps.isoformat(), pe.isoformat()], "recent_window": [rs.isoformat(), re_.isoformat()],
                       "rule": "上架≥%d天；前%d天日均流水在本组前%d%%；近%d天日均流水比前%d天降≥%d%%且面板转化率降≥%d%%；两个窗口都没有活动期" % (
                           D["min_days_listed"], D["history_days"], D["top_pct"] * 100, w, w, D["revenue_drop"] * 100,
                           D["conv_drop"] * 100),
                       "change": {"dim": TAXONOMY[change]["label"], "from": g["tags"][change], "to": new[change]},
                       "keep": ["题材", "价位"]},
            "mk_facts": {"prior": _brief(p), "recent": _brief(r), "revenue_drop": _r(rev_drop),
                         "conv_drop": _r(conv_drop),
                         "group": "%s × %s" % (g["price_tier"], MARKETS[mk]),
                         "style_index_in_group": {t["value"]: _r(t["rev_idx"], 2) for t in rows
                                                  if t["dim"] == "style" and t["ranked"]},
                         "same_tier_theme_prices": _price_ref(gifts, end, g["price_tier"], mk, g["tags"]["theme"])},
            "prefill": {"theme": new["theme"], "style": new["style"], "price_tier": g["price_tier"],
                        "price_diamonds": g["price_diamonds"], "scene": new["scene"], "fx_level": new["fx_level"],
                        "parent_asset_id": gid, "parent_name": g["name"], "launch_at": None,
                        "changed": [change], "series": "%s 改版" % g["name"]},
        })
    return _merge(hits)


def rule_gap(gifts, end, s14, b14):
    G = R["gap"]
    hits = []
    for mk in MARKETS:
        shelf = on_shelf(gifts, end, mk)
        have = {(g["price_tier"], g["tags"]["theme"]) for g in shelf}
        for i, tier in enumerate(TIERS):
            for theme in TAXONOMY["theme"]["values"]:
                if theme == "节日限定" or (tier, theme) in have:
                    continue
                for j in (i - 1, i + 1):
                    if not 0 <= j < len(TIERS):
                        continue
                    adj = TIERS[j]
                    rows = tag_table(s14, gifts, b14, market=mk, tier=adj, dims=["theme"])
                    t = next((x for x in rows if x["value"] == theme), None)
                    if not t or t["gift_count"] < G["min_gifts"] or (t["rev_idx"] or 0) < G["min_index"]:
                        continue
                    srcs = [gifts[x] for x in t["gifts"]]
                    scene = statistics.mode([g["tags"]["scene"] for g in srcs])
                    trows = tag_table(s14, gifts, b14, market=mk, tier=tier, dims=["style"])
                    bs = _best_tag(trows, "style")
                    fxs = [g["tags"]["fx_level"] for g in shelf if g["price_tier"] == tier]
                    fx = statistics.mode(fxs) if fxs else "小动效"
                    hits.append({
                        "type": "货架缺口", "dedupe": "gap:%s:%s" % (theme, tier), "gift_id": None, "market": mk,
                        "common": {"theme": theme, "target_tier": tier, "target_tier_range": tier_range(tier),
                                   "rule": "相邻价位档该题材流水指数≥%.1f（至少%d个达标礼物），目标价位档没有该题材在架礼物" % (
                                       G["min_index"], G["min_gifts"])},
                        "mk_facts": {"adjacent_tier": adj, "adjacent_theme_rev_idx": _r(t["rev_idx"], 2),
                                     "adjacent_gifts": [{"name": g["name"], "price_diamonds": g["price_diamonds"]}
                                                        for g in srcs],
                                     "target_tier_on_shelf": len([g for g in shelf if g["price_tier"] == tier]),
                                     "target_tier_prices": _price_ref(gifts, end, tier, mk),
                                     "best_style_in_target_tier": {"value": bs["value"], "rev_idx": _r(bs["rev_idx"], 2)}
                                     if bs else None},
                        "prefill": {"theme": theme, "style": bs["value"] if bs else "Q 版卡通", "price_tier": tier,
                                    "price_diamonds": None, "scene": scene, "fx_level": fx, "parent_asset_id": None,
                                    "launch_at": None, "changed": []},
                    })
                    break
    cards = _merge(hits)
    cards.sort(key=lambda c: -max(f["adjacent_theme_rev_idx"] for f in c["facts"]["by_market"].values()))
    return cards[:G["max_cards"]]


def rule_holiday(conn, gifts, end):
    H = R["holiday"]
    hits = []
    for h in CFG["holidays"]:
        day = dt.date.fromisoformat(h["date"])
        to_go = (day - end).days
        if not 0 < to_go <= H["lead_days"] or not h.get("last_date"):
            continue
        last = dt.date.fromisoformat(h["last_date"])
        ws, we = last + dt.timedelta(days=H["holiday_window"][0]), last + dt.timedelta(days=H["holiday_window"][1])
        st, base = compute(conn, gifts, ws, we)
        launch = day - dt.timedelta(days=H["launch_days_before"])
        for mk in h["markets"]:
            shelf = [g for g in on_shelf(gifts, end, mk) if g.get("holiday") == h["name"]]
            if len(shelf) >= H["min_on_shelf"]:
                continue
            fest = [s for (gid, m), s in st.items() if m == mk and gifts[gid].get("holiday") == h["name"]
                    and s["eligible"]]
            if not fest:
                continue
            dia = sum(s["diamonds"] for s in fest)
            exp = sum(s["days"] * (base[(s["tier"], mk)]["daily_rev"] or 0) for s in fest)
            idx = dia / exp if exp else None
            if idx is None or idx < H["last_index_min"]:
                continue
            best = max(fest, key=lambda s: s["rev_idx"] or 0)
            bg = gifts[best["gift_id"]]
            hits.append({
                "type": "节日备货", "dedupe": "holiday:%s:%s" % (h["name"], h["date"]), "gift_id": None, "market": mk,
                "common": {"holiday": h["name"], "holiday_date": h["date"], "days_to_holiday": to_go,
                           "suggested_launch": launch.isoformat() + " " + H["launch_time"],
                           "last_holiday_window": [ws.isoformat(), we.isoformat()],
                           "rule": "节日前%d天内；该节日题材在架礼物少于%d个；上一次同节日期间节日礼物流水指数≥%.1f" % (
                               H["lead_days"], H["min_on_shelf"], H["last_index_min"])},
                "mk_facts": {"on_shelf_for_holiday": len(shelf), "last_holiday_rev_idx": _r(idx, 2),
                             "last_holiday_gifts": [{"name": gifts[s["gift_id"]]["name"],
                                                     "price_diamonds": gifts[s["gift_id"]]["price_diamonds"],
                                                     "style": gifts[s["gift_id"]]["tags"]["style"],
                                                     "rev_idx": _r(s["rev_idx"], 2)} for s in fest]},
                "prefill": {"theme": "节日限定", "style": bg["tags"]["style"], "price_tier": bg["price_tier"],
                            "price_diamonds": None, "scene": "节日", "fx_level": bg["tags"]["fx_level"],
                            "parent_asset_id": None, "holiday": h["name"],
                            "launch_at": launch.isoformat() + " " + H["launch_time"], "changed": []},
            })
    return _merge(hits)


def rule_quadrant(conn, gifts, end, s14):
    m = R["quadrant_card_margin"]
    q_now = quadrants(s14)
    prev, _ = compute(conn, gifts, end - dt.timedelta(days=27), end - dt.timedelta(days=14))
    q_prev = {(q["gift_id"], q["market"]): q for q in quadrants(prev)}
    rev_rank = {}
    for k, s in s14.items():
        if s["eligible"]:
            rev_rank.setdefault((s["tier"], s["market"]), []).append((s["daily_rev"], k))
    hits = []
    for q in q_now:
        k = (q["gift_id"], q["market"])
        g, s = gifts[q["gift_id"]], s14[k]
        hi_x, lo_x, hi_y, lo_y = q["x"] >= 1 + m, q["x"] <= 1 - m, q["y"] >= 1 + m, q["y"] <= 1 - m
        common = {"gift_id": g["gift_id"], "name": g["name"], "price_diamonds": g["price_diamonds"],
                  "price_tier": g["price_tier"], "tags": g["tags"], "window_days": 14,
                  "group": "%s × %s" % (g["price_tier"], MARKETS[q["market"]])}
        mkf = {**_brief(s), "conv_idx_vs_median": _r(q["x"], 2), "repeat_idx_vs_median": _r(q["y"], 2),
               "group_size": q["group_size"]}
        if hi_x and lo_y:
            lst = sorted(rev_rank[(q["tier"], q["market"])], reverse=True)
            pos = [kk for _, kk in lst].index(k) + 1
            if pos > top_n(len(lst), R["novelty"]["revenue_top_pct"]):
                continue
            mkf["daily_rev_rank_in_group"] = "%d/%d" % (pos, len(lst))
            nxt = FX_ORDER[min(FX_ORDER.index(g["tags"]["fx_level"]) + 1, len(FX_ORDER) - 1)]
            hits.append({"type": "尝鲜款增强", "dedupe": "novelty:%s" % g["gift_id"], "gift_id": g["gift_id"],
                         "market": q["market"],
                         "common": {**common, "quadrant": "高转化 + 低复送（尝鲜款）",
                                    "rule": "面板转化率指数≥组中位数×%.2f，7日复送率指数≤组中位数×%.2f，日均流水在本组前%d%%" % (
                                        1 + m, 1 - m, R["novelty"]["revenue_top_pct"] * 100)},
                         "mk_facts": mkf,
                         "prefill": {**{d: g["tags"][d] for d in RANK_DIMS}, "fx_level": nxt,
                                     "price_tier": g["price_tier"], "price_diamonds": g["price_diamonds"],
                                     "parent_asset_id": g["gift_id"], "parent_name": g["name"], "launch_at": None,
                                     "changed": ["fx_level"] if nxt != g["tags"]["fx_level"] else [],
                                     "series": "%s 同系列第二款，加连击特效" % g["name"]}})
        elif lo_x and hi_y:
            hits.append({"type": "展示优化", "dedupe": "display:%s" % g["gift_id"], "gift_id": g["gift_id"],
                         "market": q["market"],
                         "common": {**common, "quadrant": "低转化 + 高复送（小众忠实款）",
                                    "rule": "面板转化率指数≤组中位数×%.2f，7日复送率指数≥组中位数×%.2f" % (1 - m, 1 + m)},
                         "mk_facts": mkf, "prefill": None})
        elif lo_x and lo_y:
            p = q_prev.get(k)
            if not p or p["quadrant"] != "待下架":
                continue
            mkf["prev_window_quadrant"] = p["quadrant"]
            mkf["prev_conv_idx_vs_median"] = _r(p["x"], 2)
            mkf["prev_repeat_idx_vs_median"] = _r(p["y"], 2)
            hits.append({"type": "下架预警", "dedupe": "delist:%s" % g["gift_id"], "gift_id": g["gift_id"],
                         "market": q["market"],
                         "common": {**common, "quadrant": "低转化 + 低复送", "prev_window": [
                             (end - dt.timedelta(days=27)).isoformat(), (end - dt.timedelta(days=14)).isoformat()],
                                    "rule": "连续 2 个 14 天窗口都落在“低转化 + 低复送”"},
                         "mk_facts": mkf, "prefill": None})
    return _merge(hits)


# ---------------- 写卡 ----------------
WRITER_SYSTEM = """你是直播礼物运营的策略助手。输入是规则引擎已经算好的一张礼物建议卡的事实（JSON），只来自 App 后台的礼物日报。
把它写成礼物运营一眼能看懂的中文建议卡。严格要求：
1. 只能使用输入里出现的数字，不得自己计算新数字或编造数据；比例可以把小数换算成百分数（0.453 → 45.3%）。
2. 这是礼物运营策略，只谈礼物本身（题材、风格、价位档、场景、特效、面板展示、上下架）。不要提广告、投放、买量、营销素材。
3. 不给价格建议：不能写“改成多少钻”“降价/涨价”；价格只能作为“同档礼物价格分布”的参考出现。
4. 不得改动提需参数（prefill），不得建议直接修改礼物后台的价格、上下架或面板位置，只能建议“人工决定”。
5. 只写数据能直接说明的结论，不要猜原因（例如不要写“风格吸引力下降”这类数据里没有的判断）。
6. 指数含义：流水指数 1.32 = 比同价位档同业务场景平均高 32%。
7. request 字段：把 prefill 写成一句给礼物生产 Agent 的需求（≤70 字），包含题材、风格、价位档、场景、特效等级；只有 prefill 里有 parent_name 时才写“参考 xx 改版”或“xx 同系列”，没有就不要写参考礼物；price_diamonds 为空时不写钻石价；有建议上架时间写上。type 是“展示优化”或“下架预警”时 request 为空字符串。
输出 JSON：{"title": "≤24字标题", "summary": "2-3句话的结论和建议", "reasons": ["依据1（引用数字）", "依据2", "..."], "request": "..."}"""


def _tier_txt(p):
    return "%s（%s）" % (p["price_tier"], tier_range(p["price_tier"]))


def template_request(c):
    p = c["prefill"]
    if not p:
        return ""
    s = "%s题材，%s风格，%s，适用%s，%s" % (p["theme"], p["style"], _tier_txt(p), p["scene"], p["fx_level"])
    if c["type"] == "衰退改版":
        s = "%s改版：%s" % (p["parent_name"], s)
    elif c["type"] == "尝鲜款增强":
        s = "%s同系列第二款，加连击特效：%s" % (p["parent_name"], s)
    elif c["type"] == "节日备货":
        s = "%s限定礼物：%s" % (p["holiday"], s)
    if p.get("launch_at"):
        s += "，%s 上架" % p["launch_at"]
    return s


def _template_text(c):
    f, t = c["facts"]["common"], c["type"]
    mk = c["markets"]
    first = c["facts"]["by_market"][mk[0]]
    mtxt = "、".join(MARKETS[m] for m in mk)
    if t == "衰退改版":
        return {"title": "%s 进入衰退，建议改版" % f["name"],
                "summary": "%s：近 7 天日均流水比前 7 天降 %.0f%%。建议保留题材和价位，把%s从「%s」换成「%s」出改版。" % (
                    mtxt, first["revenue_drop"] * 100, f["change"]["dim"], f["change"]["from"], f["change"]["to"]),
                "reasons": [f["rule"]]}
    if t == "货架缺口":
        return {"title": "%s缺%s礼物" % (f["target_tier"], f["theme"]),
                "summary": "%s：相邻的%s里%s流水指数 %.2f，但%s没有在架的%s礼物。" % (
                    mtxt, first["adjacent_tier"], f["theme"], first["adjacent_theme_rev_idx"], f["target_tier"], f["theme"]),
                "reasons": [f["rule"]]}
    if t == "节日备货":
        return {"title": "%s还有 %d 天，节日礼物不足" % (f["holiday"], f["days_to_holiday"]),
                "summary": "%s：在架%s礼物 %d 个，上一次同节日流水指数 %.2f。建议 %s 上架一款节日限定礼物。" % (
                    mtxt, f["holiday"], first["on_shelf_for_holiday"], first["last_holiday_rev_idx"], f["suggested_launch"]),
                "reasons": [f["rule"]]}
    if t == "尝鲜款增强":
        return {"title": "%s 是尝鲜款，建议出同系列" % f["name"],
                "summary": "%s：大家愿意送一次，但很少复送。建议出带连击特效的同系列第二款。" % mtxt, "reasons": [f["rule"]]}
    if t == "展示优化":
        return {"title": "%s 复送高但面板上不显眼" % f["name"],
                "summary": "%s：送过的人很喜欢，但看到的人很少送。建议检查缩略图辨识度和面板位置（当前 %s），由运营调整。" % (
                    mtxt, first["panel_slot"]), "reasons": [f["rule"]]}
    return {"title": "%s 连续两期低转化低复送" % f["name"], "summary": "%s：建议礼物运营评估是否下架。" % mtxt,
            "reasons": [f["rule"]]}


_NUM = re.compile(r"(?<![A-Za-z0-9_.])-?\d+(?:\.\d+)?")
_STRIP = re.compile(r"(GIFT|SUG|G)_[\w]+|\d{4}-\d{2}-\d{2}|\d+:\d+|P\d-\d{2}|\d+/\d+")
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _allowed_numbers(payload):
    vals = set()

    def walk(x):
        if isinstance(x, bool):
            return
        if isinstance(x, (int, float)):
            v = float(x)
            vals.update({v, v * 100, abs(1 - v) * 100, abs(v) * 100})
        elif isinstance(x, str):
            for y, mo, d in _DATE.findall(x):
                vals.update({float(y), float(mo), float(d)})
            for mm in _NUM.findall(_STRIP.sub(" ", x)):
                vals.add(float(mm))
        elif isinstance(x, dict):
            for k, v in x.items():
                walk(k)
                walk(v)
        elif isinstance(x, list):
            vals.add(float(len(x)))
            for v in x:
                walk(v)
    walk(payload)
    for t in CFG["price_tiers"]:
        if t["max"]:
            vals.update({float(t["max"]), float(t["max"] + 1)})
    vals.update({1.0, 2.0, 3.0, 6.0, 7.0, 14.0, 15.0, 20.0, 21.0, 30.0})
    return vals


def check_numbers(text, payload):
    allowed = _allowed_numbers(payload)
    bad = []
    for m in _NUM.findall(_STRIP.sub(" ", text)):
        d = len(m.split(".")[1]) if "." in m else 0
        n = float(m)
        if not any(abs(n - a) <= 0.5 * 10 ** -d + 1e-9 for a in allowed):
            bad.append(m)
    return bad


_BANNED = re.compile(r"广告|投放|买量|营销|素材|CTR|点击率|降价|涨价|改成\s*\d+\s*钻|调价")


def write_card(c):
    tmpl = dict(_template_text(c), request=template_request(c))
    if not llm_available():
        return tmpl, "模板（无大模型密钥）"
    payload = {"type": c["type"], "markets": c["markets"], "facts": c["facts"], "prefill": c["prefill"]}
    msgs = [{"role": "system", "content": WRITER_SYSTEM},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
    note, problems = "", []
    for attempt in range(2):
        try:
            out, meta = chat_json(msgs)
            res = {"title": str(out.get("title", ""))[:40], "summary": str(out.get("summary", "")),
                   "reasons": [str(x) for x in out.get("reasons", [])][:6],
                   "request": str(out.get("request", "")) if c["type"] in ACTIONABLE else ""}
            if not res["title"] or not res["summary"] or (c["type"] in ACTIONABLE and not res["request"]):
                raise LLMError("缺字段")
            text = " ".join([res["title"], res["summary"], res["request"]] + res["reasons"])
            bad = check_numbers(text, payload)
            banned = sorted(set(_BANNED.findall(text)))
            if not bad and not banned:
                return res, "DeepSeek（%ss%s）" % (meta["secs"], note)
            note = "，第 2 次通过核对"
            problems = (["数字 " + "、".join(bad)] if bad else []) + (["越界用词 " + "、".join(banned)] if banned else [])
            msgs = msgs + [{"role": "assistant", "content": json.dumps(out, ensure_ascii=False)},
                           {"role": "user", "content": "核对没通过：%s。数字只能用输入里有的；只谈礼物本身，不提广告、投放、营销，"
                                                       "不给价格调整建议。请重写。" % "；".join(problems)}]
        except Exception as e:  # noqa
            return tmpl, "模板（大模型失败：%s）" % str(e)[:60]
    return tmpl, "模板（大模型两次都没通过核对：%s）" % "；".join(problems)[:80]


# ---------------- 扫描 ----------------
def scan():
    t0 = dt.datetime.now()
    conn = db()
    try:
        end = as_of(conn)
        if not end:
            return {"error": "还没有导入礼物日报"}
        gifts = all_gifts(conn)
        s14, b14 = compute(conn, gifts, end - dt.timedelta(days=13), end)
        cards = (rule_decline(conn, gifts, end, s14, b14) + rule_gap(gifts, end, s14, b14) +
                 rule_holiday(conn, gifts, end) + rule_quadrant(conn, gifts, end, s14))
        since = (end - dt.timedelta(days=R["dedupe_days"] - 1)).isoformat()
        existing = {r[0] for r in conn.execute("SELECT dedupe_key FROM suggestions WHERE as_of >= ?", (since,))}
    finally:
        conn.close()
    new = [c for c in cards if c["dedupe"] not in existing]
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        texts = list(ex.map(write_card, new))
    with _lock:
        conn = db()
        for c, (txt, writer) in zip(new, texts):
            sid = "SUG_G%s_%s" % (end.strftime("%m%d"), uuid.uuid4().hex[:4])
            conn.execute("INSERT INTO suggestions(suggestion_id,dedupe_key,type,gift_id,market,actionable,status,facts,"
                         "prefill,title,summary,reasons,request,writer,as_of,created_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (sid, c["dedupe"], c["type"], c.get("gift_id"), ",".join(c["markets"]),
                          1 if c["type"] in ACTIONABLE else 0, "待处理", json.dumps(c["facts"], ensure_ascii=False),
                          json.dumps(c["prefill"], ensure_ascii=False) if c["prefill"] else None, txt["title"],
                          txt["summary"], json.dumps(txt["reasons"], ensure_ascii=False), txt["request"], writer,
                          end.isoformat(), now_iso()))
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
        for f in ("facts", "prefill", "reasons", "final_params"):
            r[f] = json.loads(r[f]) if r[f] else None
    return rows


def _get(sid):
    s = [x for x in list_suggestions() if x["suggestion_id"] == sid]
    if not s:
        raise ValueError("没有这张建议卡")
    return s[0]


def decide(sid, action, reason=None):
    s = _get(sid)
    with _lock:
        conn = db()
        try:
            if action == "adopt":
                if not s["actionable"]:
                    raise ValueError("这张卡只是提示，由礼物运营自己操作")
                if s["status"] == "已忽略":
                    raise ValueError("已忽略的卡不能再采纳")
                if s["status"] == "待处理":
                    conn.execute("UPDATE suggestions SET status='已采纳', decided_at=? WHERE suggestion_id=?",
                                 (now_iso(), sid))
            else:
                if s["status"] in ("已采纳", "已提需"):
                    raise ValueError("已采纳的卡不能忽略")
                if not reason:
                    raise ValueError("忽略需要选原因")
                conn.execute("UPDATE suggestions SET status='已忽略', ignore_reason=?, decided_at=? WHERE suggestion_id=?",
                             (reason, now_iso(), sid))
            conn.commit()
        finally:
            conn.close()
    return _get(sid)


def _evidence(s):
    """给礼物 Agent 的证据摘要（规划时作参考，不是硬性要求）。"""
    out = []
    for mk, f in s["facts"]["by_market"].items():
        bits = []
        for k, label in (("revenue_drop", "日均流水降"), ("conv_drop", "转化率降")):
            if f.get(k) is not None:
                bits.append("%s %.0f%%" % (label, f[k] * 100))
        if f.get("adjacent_theme_rev_idx"):
            bits.append("相邻档同题材流水指数 %.2f" % f["adjacent_theme_rev_idx"])
        if f.get("last_holiday_rev_idx"):
            bits.append("上次同节日流水指数 %.2f" % f["last_holiday_rev_idx"])
        if f.get("style_index_in_group"):
            bits.append("同组风格指数 " + "、".join("%s %.2f" % kv for kv in f["style_index_in_group"].items()))
        if f.get("conv_idx_vs_median"):
            bits.append("转化率为组中位数 %.2f 倍、复送率 %.2f 倍" % (f["conv_idx_vs_median"], f["repeat_idx_vs_median"]))
        out.append("%s：%s" % (MARKETS[mk], "；".join(bits)))
    return "；".join(out)


def submit(sid, request, params):
    """一键提需：把建议（可能被运营改过）交给礼物生产 Agent，任务带 suggestion_id。"""
    s = _get(sid)
    if s["status"] not in ("已采纳", "待处理") or not s["actionable"]:
        raise ValueError("这张卡现在不能提需（状态：%s）" % s["status"])
    request = (request or "").strip()
    if not request:
        raise ValueError("需求不能为空")
    params = dict(s["prefill"], **{k: v for k, v in (params or {}).items() if k in s["prefill"] or k == "note"})
    body = {"request": request, "source": {"suggestion_id": sid, "type": s["type"], "params": params,
                                           "evidence": _evidence(s), "edited": request != s["request"]}}
    url = CFG["gift_agent_url"].rstrip("/") + "/api/tasks"
    try:
        req = urllib.request.Request(url, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                     {"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            task_id = json.load(r)["id"]
    except urllib.error.HTTPError as e:
        raise ValueError("礼物生产 Agent 拒绝了：%s" % e.read()[:200].decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError) as e:
        raise ValueError("连不上礼物生产 Agent（%s）：先启动 gift-agent-mvp 的服务。%s" % (CFG["gift_agent_url"], e))
    with _lock:
        conn = db()
        conn.execute("UPDATE suggestions SET status='已提需', final_request=?, final_params=?, task_id=?, "
                     "decided_at=COALESCE(decided_at, ?) WHERE suggestion_id=?",
                     (request, json.dumps(params, ensure_ascii=False), task_id, now_iso(), sid))
        conn.commit()
        conn.close()
    return _get(sid)


def agent_task(task_id):
    url = CFG["gift_agent_url"].rstrip("/") + "/api/tasks/" + task_id
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            t = json.load(r)
    except Exception as e:  # noqa
        return {"error": "连不上礼物生产 Agent：%s" % e}
    return {k: t.get(k) for k in ("id", "status", "waiting_for", "gift_name", "round", "metrics", "schedule",
                                  "created_at", "listed_at", "source")}


# ---------------- 上架后效果（模拟） ----------------
def simulate_after_launch():
    """给已提需的建议各造一个上架的新礼物，模拟上架后 15 天日报；每个 价位档×业务场景 组再造 3 个同期非建议新礼物作对照。
    数据标记为 SIM，不推动数据截止日，也不进覆盖率。"""
    rng = random.Random()
    path = __import__("os").path
    with _lock:
        conn = db()
        end = as_of(conn)
        done = {r[0] for r in conn.execute("SELECT suggestion_id FROM gifts WHERE suggestion_id IS NOT NULL")}
        todo = [s for s in list_suggestions() if s["status"] == "已提需" and s["suggestion_id"] not in done]
        if not todo:
            conn.close()
            return {"simulated": 0, "msg": "没有待模拟的提需：先在“礼物建议”里一键提需"}
        launch = end + dt.timedelta(days=1)
        made, groups = [], set()
        for s in todo:
            p = s["final_params"] or s["prefill"]
            t = agent_task(s["task_id"]) if s["task_id"] else {}
            name = t.get("gift_name") or (p.get("series") or p["theme"])[:8]
            price = p.get("price_diamonds")
            if not price:
                ps = [g["price_diamonds"] for g in all_gifts(conn).values() if g["price_tier"] == p["price_tier"]]
                price = int(statistics.median(ps)) if ps else 100
            mks = p.get("markets") or list(MARKETS)
            tags = {d: p[d] for d in RANK_DIMS}
            made.append(_sim_gift(conn, launch, name, price, tags, mks, p.get("holiday"), p.get("parent_asset_id"),
                                  s["suggestion_id"], "建议触发（模拟上架）"))
            for mk in mks:
                groups.add((price_tier(price), mk, price))
        for tier, mk, price in sorted(groups):
            for i in range(3):
                tags = {d: rng.choice([v for v in TAXONOMY[d]["values"] if v != "节日限定"]) for d in RANK_DIMS}
                tags["scene"] = rng.choice(TAXONOMY["scene"]["values"][:4])
                made.append(_sim_gift(conn, launch, "对照礼物%d" % (i + 1), price, tags, [mk], None, None, None,
                                      "对照（同期非建议新礼物）"))
        e = launch + dt.timedelta(days=14)
        n = 0
        for g in made:
            prof = {"slot": (1, 10), "shrink": 0.5, "repeat": rng.uniform(0.27, 0.33),
                    "conv": rng.lognormvariate(0, 0.12)}
            for r in sim.rows_for(g, prof, launch, e, rng, CFG["holidays"]):
                conn.execute("INSERT OR REPLACE INTO gift_daily VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (r["date"], g["gift_id"], r["market"], g["gift_id"], r["panel_uv"], r["senders"],
                              r["send_count"], r["diamonds"], r["repeat_senders_7d"], r["panel_slot"], r["is_event"],
                              None, "SIM"))
                n += 1
        conn.commit()
        conn.close()
    return {"simulated": len(made), "rows": n, "window": [launch.isoformat(), e.isoformat()]}


def _sim_gift(conn, launch, name, price, tags, markets, holiday, parent, sid, source):
    gid = next_gift_id(conn, launch.strftime("%Y%m%d"))
    conn.execute("INSERT INTO gifts(gift_id,name,price_diamonds,markets,holiday,parent_asset_id,suggestion_id,source,"
                 "is_sim,listed_at,delisted_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (gid, name, price, json.dumps(markets), holiday, parent, sid, source, 1,
                  launch.isoformat() + "T20:00:00", None, now_iso()))
    conn.execute("INSERT INTO gift_tag_versions VALUES(?,?,?,?,?,?)",
                 (gid, 1, json.dumps(tags, ensure_ascii=False), "系统", "上架打标（模拟）", now_iso()))
    return {"gift_id": gid, "name": name, "price_diamonds": price, "price_tier": price_tier(price), "tags": tags,
            "markets": markets, "holiday": holiday, "listed_at": launch.isoformat()}


def kpis():
    from analytics import coverage
    lo, hi = CFG["effect_window"]
    conn = db()
    try:
        cov = coverage(conn)
        sug = list_suggestions()
        shown = [s for s in sug if s["actionable"]]
        adopted = [s for s in shown if s["status"] in ("已采纳", "已提需")]
        submitted = [s for s in shown if s["status"] == "已提需"]
        ignored = [s for s in sug if s["status"] == "已忽略"]
        reasons = {}
        for s in ignored:
            reasons[s["ignore_reason"]] = reasons.get(s["ignore_reason"], 0) + 1
        end = as_of(conn)
        rows, ctrl_rows = [], []
        if end:
            real = all_gifts(conn)
            _, base = compute(conn, real, end - dt.timedelta(days=13), end)
            simg = {gid: g for gid, g in all_gifts(conn, include_sim=True).items() if g["is_sim"]}

            def eff(g, mk):
                listed = dt.date.fromisoformat(g["listed_at"][:10])
                out = {}
                for name, a, b in (("new", 1, NEW_DAYS), ("eff", lo, hi)):
                    s, e = listed + dt.timedelta(days=a - 1), listed + dt.timedelta(days=b - 1)
                    r = conn.execute("SELECT SUM(diamonds), COUNT(*) FROM gift_daily WHERE gift_id=? AND market=? AND "
                                     "is_event=0 AND date BETWEEN ? AND ?", (g["gift_id"], mk, s.isoformat(),
                                                                             e.isoformat())).fetchone()
                    bd = base.get((g["price_tier"], mk), {}).get("daily_rev")
                    days_have = r[1] or 0
                    out[name] = {"daily_rev": r[0] / r[1] if r[1] else None, "days": days_have,
                                 "idx": (r[0] / r[1]) / bd if r[1] and bd else None}
                return out
            ctrl = {}
            for g in simg.values():
                if g["source"].startswith("对照"):
                    for mk in g["markets"]:
                        e = eff(g, mk)
                        c = ctrl.setdefault((g["price_tier"], mk), [])
                        if e["eff"]["idx"] is not None:
                            c.append(e["eff"]["idx"])
                        ctrl_rows.append({"gift_id": g["gift_id"], "name": g["name"], "market": mk,
                                          "tier": g["price_tier"], "tags": g["tags"], **e})
            by_sid = {s["suggestion_id"]: s for s in sug}
            for g in simg.values():
                if not g["suggestion_id"]:
                    continue
                s = by_sid.get(g["suggestion_id"], {})
                for mk in g["markets"]:
                    e = eff(g, mk)
                    c = ctrl.get((g["price_tier"], mk)) or []
                    parent = None
                    if s.get("type") == "衰退改版":
                        f = s["facts"]["by_market"].get(mk)
                        if f and e["eff"]["daily_rev"]:
                            parent = {"daily_rev": f["prior"]["daily_rev"],
                                      "ratio": e["eff"]["daily_rev"] / f["prior"]["daily_rev"]}
                    rows.append({"suggestion_id": g["suggestion_id"], "type": s.get("type"), "title": s.get("title"),
                                 "gift_id": g["gift_id"], "name": g["name"], "market": mk, "tier": g["price_tier"],
                                 "edited": (s.get("final_request") or "") != (s.get("request") or ""),
                                 **e, "control_idx": sum(c) / len(c) if c else None, "parent": parent})
        return {"coverage": cov, "suggestions_total": len(sug), "actionable_shown": len(shown),
                "adopted": len(adopted), "submitted": len(submitted), "ignored": len(ignored),
                "ignore_reasons": reasons, "adoption_rate": len(adopted) / len(shown) if shown else None,
                "effect": rows, "control": ctrl_rows, "effect_window": [lo, hi], "new_days": NEW_DAYS,
                "targets": {"coverage": 0.95, "adoption_rate": 0.3, "effect_idx": 1.1}}
    finally:
        conn.close()
