"""礼物归因计算（PRD 模块四 4.2 / 4.3）。

口径：
  面板转化率 = Σ送礼人数 / Σ面板曝光人数
  人均送出   = Σ送出次数 / Σ送礼人数
  7 日复送率 = Σ7日内再次送出人数 / Σ送礼人数
  日均流水   = Σ流水 / 在架天数
  都先求和再相除；按“价位档 × 业务场景”分组算基准；指数 = 实际 / 同组基准。
  活动期（is_event=1）和新品期（上架第 1–6 天）的天数不进基准、不进排行，单独展示。
"""
import datetime as dt
import math
import statistics

from common import CFG, MARKETS, RANK_DIMS, TAXONOMY, TIERS, all_gifts, as_of, db, tier_range

TH = CFG["thresholds"]
NEW_DAYS = CFG["new_product_days"]


def window(end, days):
    return (end - dt.timedelta(days=days - 1)), end


def age_on(g, d):
    """上架第几天（上架当天 = 第 1 天）。"""
    return (d - dt.date.fromisoformat(g["listed_at"][:10])).days + 1


def gift_stats(conn, gifts, start, end, include_new=False):
    """窗口内每个 (礼物, 业务场景) 的汇总。正常天（非活动、非新品期）进主指标，活动 / 新品期单独计数。"""
    out = {}
    q = ("SELECT * FROM gift_daily WHERE gift_id IS NOT NULL AND date BETWEEN ? AND ? AND (flag IS NULL OR flag != 'bad')")
    for r in conn.execute(q, (start.isoformat(), end.isoformat())):
        g = gifts.get(r["gift_id"])
        if not g:
            continue
        d = dt.date.fromisoformat(r["date"])
        k = (r["gift_id"], r["market"])
        s = out.setdefault(k, {"gift_id": r["gift_id"], "market": r["market"], "uv": 0, "senders": 0, "sends": 0,
                               "diamonds": 0, "rep": 0, "days": 0, "event_days": 0, "new_days": 0,
                               "event_diamonds": 0, "new_diamonds": 0, "slots": {}})
        a = age_on(g, d)
        if r["is_event"]:
            s["event_days"] += 1
            s["event_diamonds"] += r["diamonds"]
            continue
        if a <= NEW_DAYS and not include_new:
            s["new_days"] += 1
            s["new_diamonds"] += r["diamonds"]
            continue
        s["uv"] += r["panel_uv"]
        s["senders"] += r["senders"]
        s["sends"] += r["send_count"]
        s["diamonds"] += r["diamonds"]
        s["rep"] += r["repeat_senders_7d"] or 0
        s["days"] += 1
        if r["panel_slot"]:
            s["slots"][r["panel_slot"]] = s["slots"].get(r["panel_slot"], 0) + 1
    for (gid, mk), s in out.items():
        g = gifts[gid]
        s["conv"] = s["senders"] / s["uv"] if s["uv"] else None
        s["sps"] = s["sends"] / s["senders"] if s["senders"] else None
        s["repeat"] = s["rep"] / s["senders"] if s["senders"] >= TH["repeat_min_senders"] else None
        s["daily_rev"] = s["diamonds"] / s["days"] if s["days"] else None
        s["slot"] = max(s["slots"], key=s["slots"].get) if s["slots"] else None
        s["tier"] = g["price_tier"]
        s["age"] = age_on(g, end)
        s["eligible"] = (s["age"] >= TH["gift_min_days_listed"] and s["days"] > 0 and
                         s["uv"] >= TH["gift_min_panel_uv"] and s["senders"] >= TH["gift_min_senders"])
    return out


def baselines(stats):
    """每个 价位档 × 业务场景 组的基准（组内全部礼物正常天汇总）。"""
    g = {}
    for s in stats.values():
        if not s["days"]:
            continue
        b = g.setdefault((s["tier"], s["market"]), {"uv": 0, "senders": 0, "sends": 0, "diamonds": 0, "rep": 0,
                                                     "days": 0, "n": 0})
        for f in ("uv", "senders", "sends", "diamonds", "rep", "days"):
            b[f] += s[f]
        b["n"] += 1
    for b in g.values():
        b["conv"] = b["senders"] / b["uv"] if b["uv"] else None
        b["sps"] = b["sends"] / b["senders"] if b["senders"] else None
        b["repeat"] = b["rep"] / b["senders"] if b["senders"] else None
        b["daily_rev"] = b["diamonds"] / b["days"] if b["days"] else None
    return g


def add_index(stats, base):
    for s in stats.values():
        b = base.get((s["tier"], s["market"]))
        s["conv_idx"] = s["conv"] / b["conv"] if b and s["conv"] is not None and b["conv"] else None
        s["sps_idx"] = s["sps"] / b["sps"] if b and s["sps"] is not None and b["sps"] else None
        s["repeat_idx"] = s["repeat"] / b["repeat"] if b and s["repeat"] is not None and b["repeat"] else None
        s["rev_idx"] = s["daily_rev"] / b["daily_rev"] if b and s["daily_rev"] is not None and b["daily_rev"] else None
    return stats


def compute(conn, gifts, start, end):
    st = gift_stats(conn, gifts, start, end)
    base = baselines(st)
    return add_index(st, base), base


def tag_table(stats, gifts, base, market=None, tier=None, dims=None):
    """每个维度每个标签的指数。只用达标礼物；期望值按礼物所在组的基准算。"""
    acc = {}
    for s in stats.values():
        if not s["eligible"] or market and s["market"] != market or tier and s["tier"] != tier:
            continue
        b = base[(s["tier"], s["market"])]
        g = gifts[s["gift_id"]]
        for d in dims or RANK_DIMS:
            v = g["tags"].get(d)
            t = acc.setdefault((d, v), {"dim": d, "value": v, "n": 0, "gifts": set(), "diamonds": 0, "exp_rev": 0.0,
                                        "senders": 0, "exp_senders": 0.0, "rep": 0, "exp_rep": 0.0, "rep_senders": 0})
            t["n"] += 1
            t["gifts"].add(s["gift_id"])
            t["diamonds"] += s["diamonds"]
            t["exp_rev"] += s["days"] * (b["daily_rev"] or 0)
            t["senders"] += s["senders"]
            t["exp_senders"] += s["uv"] * (b["conv"] or 0)
            if s["repeat"] is not None:
                t["rep"] += s["rep"]
                t["exp_rep"] += s["senders"] * (b["repeat"] or 0)
                t["rep_senders"] += s["senders"]
    rows = []
    for t in acc.values():
        t["rev_idx"] = t["diamonds"] / t["exp_rev"] if t["exp_rev"] else None
        t["conv_idx"] = t["senders"] / t["exp_senders"] if t["exp_senders"] else None
        t["repeat_idx"] = t["rep"] / t["exp_rep"] if t["exp_rep"] else None
        t["gift_count"] = len(t["gifts"])
        t["gifts"] = sorted(t["gifts"])
        t["ranked"] = t["gift_count"] >= TH["tag_min_gifts"]
        for f in ("exp_rev", "exp_senders", "exp_rep", "rep_senders"):
            t.pop(f)
        rows.append(t)
    return rows


def quadrants(stats):
    """每个 价位档 × 业务场景 组内按中位数切四象限：横轴面板转化率指数（吸引力），纵轴 7 日复送率指数（粘性）。"""
    groups = {}
    for k, s in stats.items():
        if s["eligible"] and s["repeat_idx"] is not None:
            groups.setdefault((s["tier"], s["market"]), []).append(k)
    out = []
    for (tier, mk), ks in groups.items():
        cm = statistics.median(stats[k]["conv_idx"] for k in ks)
        rm = statistics.median(stats[k]["repeat_idx"] for k in ks)
        for k in ks:
            s = stats[k]
            hx, hy = s["conv_idx"] >= cm, s["repeat_idx"] >= rm
            q = {(True, True): "常青款", (True, False): "尝鲜款", (False, True): "小众忠实款",
                 (False, False): "待下架"}[(hx, hy)]
            out.append({"gift_id": s["gift_id"], "market": mk, "tier": tier, "quadrant": q, "conv_idx": s["conv_idx"],
                        "repeat_idx": s["repeat_idx"], "conv_median": cm, "repeat_median": rm,
                        "x": s["conv_idx"] / cm, "y": s["repeat_idx"] / rm, "daily_rev": s["daily_rev"],
                        "group_size": len(ks)})
    return out


def on_shelf(gifts, d, market=None):
    out = []
    for g in gifts.values():
        if dt.date.fromisoformat(g["listed_at"][:10]) > d:
            continue
        if g.get("delisted_at") and dt.date.fromisoformat(g["delisted_at"][:10]) <= d:
            continue
        if market and market not in g["markets"]:
            continue
        out.append(g)
    return out


def coverage(conn):
    r = conn.execute("SELECT SUM(diamonds), SUM(CASE WHEN gift_id IS NOT NULL THEN diamonds ELSE 0 END) FROM gift_daily "
                     "WHERE import_id != 'SIM' AND (flag IS NULL OR flag != 'bad')").fetchone()
    tot, m = r[0] or 0, r[1] or 0
    return {"diamonds_total": tot, "diamonds_matched": m, "rate": m / tot if tot else None}


def dashboard(days=14, market=None):
    conn = db()
    try:
        end = as_of(conn)
        if not end:
            return {"empty": True}
        gifts = all_gifts(conn)
        start, _ = window(end, days)
        stats, base = compute(conn, gifts, start, end)
        shelf = on_shelf(gifts, end, market)
        rows = []
        for g in shelf:
            for mk in g["markets"]:
                if market and mk != market:
                    continue
                s = stats.get((g["gift_id"], mk))
                a = age_on(g, end)
                if a <= NEW_DAYS:
                    status = "新品期"
                elif not s or not s["eligible"]:
                    status = "观察中"
                elif s["event_days"]:
                    status = "正常（含活动期 %d 天）" % s["event_days"]
                else:
                    status = "正常"
                rows.append({"gift_id": g["gift_id"], "name": g["name"], "market": mk, "price": g["price_diamonds"],
                             "tier": g["price_tier"], "tags": g["tags"], "age": a, "status": status,
                             "parent_asset_id": g.get("parent_asset_id"), "suggestion_id": g.get("suggestion_id"),
                             **({f: s.get(f) for f in ("conv", "sps", "repeat", "daily_rev", "conv_idx", "sps_idx",
                                                        "repeat_idx", "rev_idx", "slot", "days", "event_days",
                                                        "new_days", "new_diamonds", "event_diamonds", "uv",
                                                        "senders")} if s else {})})
        tags = tag_table(stats, gifts, base, market)
        # 货架覆盖图：价位档 × 题材，格子里是在架礼物数和流水指数（该格达标礼物汇总）
        cover = {}
        for g in shelf:
            for mk in g["markets"]:
                if market and mk != market:
                    continue
                c = cover.setdefault((g["price_tier"], g["tags"]["theme"]),
                                     {"tier": g["price_tier"], "theme": g["tags"]["theme"], "gifts": set(),
                                      "diamonds": 0, "exp": 0.0})
                c["gifts"].add(g["gift_id"])
                s = stats.get((g["gift_id"], mk))
                if s and s["eligible"]:
                    c["diamonds"] += s["diamonds"]
                    c["exp"] += s["days"] * (base[(s["tier"], mk)]["daily_rev"] or 0)
        cells = [{"tier": c["tier"], "theme": c["theme"], "count": len(c["gifts"]),
                  "rev_idx": c["diamonds"] / c["exp"] if c["exp"] else None} for c in cover.values()]
        quad = [q for q in quadrants(stats) if not market or q["market"] == market]
        for q in quad:
            q["name"] = gifts[q["gift_id"]]["name"]
        return {"as_of": end.isoformat(), "window": [start.isoformat(), end.isoformat()], "days": days,
                "thresholds": TH, "new_days": NEW_DAYS,
                "baselines": [{"tier": k[0], "market": k[1], "tier_range": tier_range(k[0]),
                               **{f: v[f] for f in ("conv", "sps", "repeat", "daily_rev", "n")}}
                              for k, v in sorted(base.items(), key=lambda x: (x[0][1], TIERS.index(x[0][0])))
                              if not market or k[1] == market],
                "gifts": sorted(rows, key=lambda r: (r["market"], TIERS.index(r["tier"]), -(r.get("daily_rev") or 0))),
                "tags": tags, "cover": cells, "quadrants": quad, "tiers": TIERS,
                "themes": TAXONOMY["theme"]["values"], "coverage": coverage(conn)}
    finally:
        conn.close()


def top_n(n, pct, minimum=1):
    return max(minimum, math.ceil(n * pct))
