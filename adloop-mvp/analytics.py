"""归因计算：样本门槛、渠道×业务场景分组基准、标签指数、四象限。

指数口径：指数 = 实际值 / 期望值，期望值按该标签素材所在分组的基准算。
  CTR 指数      = Σ点击 / Σ(曝光 × 所在组基准CTR)
  CPA 指数      = Σ消耗 / Σ(激活 × 所在组基准CPA)        （越低越好，字段名仍是 cpi）
  首日 ROI 指数 = Σ首日收入 / Σ(消耗 × 所在组基准首日ROI) （字段名仍是 roas）
  进房率/上麦率 = Σ进房或上麦 / Σ点击。秀场直播看进房，语聊房看上麦，算法相同。
这样不同渠道、场景的素材可以放在一起比，不会被渠道占比带偏。
"""
import datetime as dt
import math
import statistics

from common import CFG, DIMS, TAXONOMY, all_assets, db

TH = CFG["thresholds"]


def as_of(conn):
    r = conn.execute("SELECT MAX(date) FROM ad_perf WHERE import_id != 'SIM'").fetchone()[0]
    return dt.date.fromisoformat(r) if r else None


def _window(end, days):
    return (end - dt.timedelta(days=days - 1)).isoformat(), end.isoformat()


def asset_stats(conn, start, end):
    """窗口内每张素材的汇总（只含已匹配 Asset_ID 的行）。"""
    out = {}
    for r in conn.execute(
            "SELECT asset_id, SUM(impressions) imp, SUM(clicks) clk, SUM(spend) spend, SUM(installs) inst, "
            "SUM(room_enters) room FROM ad_perf WHERE asset_id IS NOT NULL AND date BETWEEN ? AND ? "
            "GROUP BY asset_id", (start, end)):
        out[r["asset_id"]] = {"imp": r["imp"] or 0, "clk": r["clk"] or 0, "spend": r["spend"] or 0.0,
                              "inst": r["inst"] or 0, "room": r["room"] or 0, "mmp_inst": 0, "rev": 0.0, "d1": 0}
    for r in conn.execute(
            "SELECT asset_id, SUM(installs) i, SUM(revenue_d0) rev, SUM(d1_retained) d1 FROM mmp_perf "
            "WHERE asset_id IS NOT NULL AND date BETWEEN ? AND ? GROUP BY asset_id", (start, end)):
        s = out.setdefault(r["asset_id"], {"imp": 0, "clk": 0, "spend": 0.0, "inst": 0, "room": 0})
        s.update({"mmp_inst": r["i"] or 0, "rev": r["rev"] or 0.0, "d1": r["d1"] or 0})
    for s in out.values():
        s["ctr"] = s["clk"] / s["imp"] if s["imp"] else None
        s["cpi"] = s["spend"] / s["inst"] if s["inst"] else None
        s["roas"] = s["rev"] / s["spend"] if s["spend"] and s.get("mmp_inst", 0) >= TH["roas_min_installs"] else None
        s["room_rate"] = s.get("room", 0) / s["clk"] if s["clk"] and s.get("room") else None
        s["d1_rate"] = s["d1"] / s["mmp_inst"] if s.get("mmp_inst") else None
        s["eligible"] = s["imp"] >= TH["asset_min_impressions"] and s["spend"] >= TH["asset_min_spend"]
    return out


def has_mmp(conn):
    return conn.execute("SELECT COUNT(*) FROM mmp_perf WHERE asset_id IS NOT NULL").fetchone()[0] > 0


def baselines(stats, assets):
    """每个 渠道×业务场景 组的基准（组内全部已匹配素材汇总）。"""
    g = {}
    for aid, s in stats.items():
        a = assets.get(aid)
        if not a:
            continue
        k = (a["channel"], a["market"])
        b = g.setdefault(k, {"imp": 0, "clk": 0, "spend": 0.0, "inst": 0, "rev": 0.0, "mmp_inst": 0,
                             "room": 0, "n": 0})
        for f in ("imp", "clk", "spend", "inst", "rev", "mmp_inst", "room"):
            b[f] += s.get(f, 0)
        b["n"] += 1
    for b in g.values():
        b["ctr"] = b["clk"] / b["imp"] if b["imp"] else None
        b["cpi"] = b["spend"] / b["inst"] if b["inst"] else None
        b["roas"] = b["rev"] / b["spend"] if b["spend"] and b["mmp_inst"] else None
        b["room_rate"] = b["room"] / b["clk"] if b["clk"] and b["room"] else None
    return g


def tag_table(stats, assets, base, market=None, channel=None):
    """五个维度每个标签的原始值和指数。只用达标素材。"""
    acc = {}
    for aid, s in stats.items():
        a = assets.get(aid)
        if not a or not s["eligible"]:
            continue
        if market and a["market"] != market or channel and a["channel"] != channel:
            continue
        b = base[(a["channel"], a["market"])]
        for d in DIMS:
            v = a["tags"].get(d)
            t = acc.setdefault((d, v), {"dim": d, "value": v, "n": 0, "imp": 0, "clk": 0, "spend": 0.0, "inst": 0,
                                        "rev": 0.0, "mmp_inst": 0, "exp_clk": 0.0, "exp_cost": 0.0, "exp_rev": 0.0,
                                        "assets": []})
            t["n"] += 1
            t["assets"].append(aid)
            for f in ("imp", "clk", "spend", "inst", "rev", "mmp_inst"):
                t[f] += s.get(f, 0)
            t["exp_clk"] += s["imp"] * (b["ctr"] or 0)
            t["exp_cost"] += s["inst"] * (b["cpi"] or 0)
            if b["roas"] is not None and s.get("mmp_inst"):
                t["exp_rev"] += s["spend"] * b["roas"]
    rows = []
    for t in acc.values():
        t["ctr"] = t["clk"] / t["imp"] if t["imp"] else None
        t["cpi"] = t["spend"] / t["inst"] if t["inst"] else None
        t["roas"] = t["rev"] / t["spend"] if t["spend"] and t["mmp_inst"] >= TH["roas_min_installs"] else None
        t["ctr_idx"] = t["clk"] / t["exp_clk"] if t["exp_clk"] else None
        t["cpi_idx"] = t["spend"] / t["exp_cost"] if t["exp_cost"] else None
        t["roas_idx"] = t["rev"] / t["exp_rev"] if t["exp_rev"] and t["roas"] is not None else None
        t["ranked"] = t["n"] >= TH["tag_min_assets"]
        for f in ("exp_clk", "exp_cost", "exp_rev"):
            t.pop(f)
        rows.append(t)
    return rows


def quadrants(stats, assets, use_roas):
    """每组内按中位数切四象限。有 MMP 时纵轴用首日 ROI（高为好），否则用 CPA（低为好）。"""
    groups = {}
    for aid, s in stats.items():
        a = assets.get(aid)
        if a and s["eligible"]:
            groups.setdefault((a["channel"], a["market"]), []).append(aid)
    out = []
    for (ch, mk), ids in groups.items():
        ctr_med = statistics.median(stats[i]["ctr"] for i in ids)
        vals = [stats[i]["roas"] for i in ids if stats[i]["roas"] is not None] if use_roas else []
        y_metric = "roas" if use_roas and vals else "cpi"
        if y_metric == "cpi":
            vals = [stats[i]["cpi"] for i in ids if stats[i]["cpi"] is not None]
        y_med = statistics.median(vals) if vals else None
        for i in ids:
            s = stats[i]
            y = s[y_metric]
            hi_ctr = s["ctr"] >= ctr_med
            if y is None or y_med is None:
                q = "样本不足"
            else:
                hi_y = y >= y_med if y_metric == "roas" else y <= y_med
                q = {(True, True): "爆款潜力", (True, False): "标题党/错位", (False, True): "冷门高价值",
                     (False, False): "淘汰"}[(hi_ctr, hi_y)]
            out.append({"asset_id": i, "channel": ch, "market": mk, "ctr": s["ctr"], "y": y, "y_metric": y_metric,
                        "ctr_median": ctr_med, "y_median": y_med, "quadrant": q, "spend": s["spend"],
                        "tags": assets[i]["tags"]})
    return out


def dashboard(days=7, market=None, channel=None):
    conn = db()
    try:
        end = as_of(conn)
        if not end:
            return {"empty": True}
        start, end_s = _window(end, days)
        assets = all_assets(conn)
        stats = asset_stats(conn, start, end_s)
        base = baselines(stats, assets)
        use_roas = has_mmp(conn)
        tags = tag_table(stats, assets, base, market, channel)
        quad = [q for q in quadrants(stats, assets, use_roas)
                if (not market or q["market"] == market) and (not channel or q["channel"] == channel)]
        watching = [aid for aid, s in stats.items()
                    if aid in assets and not s["eligible"] and (not market or assets[aid]["market"] == market)
                    and (not channel or assets[aid]["channel"] == channel)]
        return {
            "as_of": end.isoformat(), "window": [start, end_s], "days": days, "use_roas": use_roas,
            "thresholds": TH,
            "baselines": [{"channel": k[0], "market": k[1],
                           **{f: v[f] for f in ("ctr", "cpi", "roas", "room_rate", "n", "spend")}}
                          for k, v in sorted(base.items())
                          if (not market or k[1] == market) and (not channel or k[0] == channel)],
            "tags": tags, "quadrants": quad,
            "watching": [{"asset_id": a, **{f: stats[a][f] for f in ("imp", "spend")}} for a in watching],
            "taxonomy": TAXONOMY,
        }
    finally:
        conn.close()


def coverage(conn):
    r = conn.execute("SELECT SUM(spend), SUM(CASE WHEN asset_id IS NOT NULL THEN spend ELSE 0 END) FROM ad_perf "
                     "WHERE import_id != 'SIM'").fetchone()
    tot, m = r[0] or 0, r[1] or 0
    return {"spend_total": round(tot, 2), "spend_matched": round(m, 2), "rate": m / tot if tot else None}


def top_n(n, pct, minimum):
    return max(minimum, math.ceil(n * pct))
