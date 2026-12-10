"""模拟投放效果的隐含模型：只用来造演示数据，归因代码看不到这里的参数。

每个标签对点击率(ctr)、点击到激活(cvr)、单激活首日收入(value)有一个倍数；
素材有随投放天数增加的疲劳衰减。数字都是编的，只为让演示数据有规律可挖。
消耗单位是元。进房 / 上麦人数按点击的一个比例生成，秀场看进房、语聊看上麦，列是同一个。
"""
import datetime as dt

CHANNEL = {  # 基础点击率、千次曝光成本(元)、点击到激活转化率
    "巨量引擎": {"ctr": 0.012, "cpm": 28.0, "cvr": 0.18},
    "腾讯广告": {"ctr": 0.010, "cpm": 32.0, "cvr": 0.16},
    "快手磁力": {"ctr": 0.014, "cpm": 20.0, "cvr": 0.15},
    "小红书": {"ctr": 0.018, "cpm": 36.0, "cvr": 0.10},
    "端内活动KV": {"ctr": 0.008, "cpm": 8.0, "cvr": 0.25},
}
# ctr / cpm 倍数、单激活首日收入(元)、进房或上麦 / 点击
MARKET = {
    "SHOW": {"ctr": 1.0, "cpm": 1.0, "arpi": 8.0, "room": 0.42},
    "VOICE": {"ctr": 0.90, "cpm": 0.85, "arpi": 6.2, "room": 0.28},
}

EFFECT = {  # (ctr, cvr, value)
    "subject": {"主播才艺高光": (1.32, 1.0, 1.0), "PK 冲榜": (1.15, 1.0, 1.2), "同城心动连麦": (0.85, 1.15, 0.9),
                "贵族进场炫耀": (0.95, 1.0, 1.25), "礼物连击": (1.0, 0.95, 1.0)},
    "background": {"直播间舞台": (1.05, 1.0, 1.05), "语聊麦位": (0.92, 1.1, 0.95), "霓虹夜景": (1.0, 1.0, 1.0),
                   "国风仙境": (1.08, 1.0, 1.08)},
    "color_tone": {"暖金": (1.08, 1.0, 1.05), "紫金": (1.0, 1.0, 1.0), "冷蓝": (0.9, 1.0, 0.95)},
    "hook_type": {"视觉反差-低开高走": (1.1, 1.0, 1.1), "真人反应": (1.0, 1.1, 1.0), "特效爆发": (1.3, 0.8, 0.55),
                  "利益直给": (0.9, 1.2, 0.9)},
    "copy_type": {"特权免费领": (1.04, 1.4, 0.85), "进房看才艺": (1.0, 1.0, 1.1), "上麦交友": (0.95, 1.0, 0.9),
                  "冲榜助力": (1.05, 1.05, 1.2)},
}


def quality(tags, shrink=1.0):
    """shrink<1 把标签效应向 1 收缩：历史上表现好的标签换到新组合里，效果通常打折。"""
    c = v = val = 1.0
    for d, t in tags.items():
        e = EFFECT.get(d, {}).get(t)
        if e:
            c *= e[0] ** shrink
            v *= e[1] ** shrink
            val *= e[2] ** shrink
    return c, v, val


def fatigue(age, special=None):
    """投放第 age 天的点击率衰减。special=(起始天, 每天衰减) 用于造“爆款衰退”。"""
    m = max(0.75, 1 - 0.008 * age)
    if special and age >= special[0]:
        m *= max(0.45, 1 - special[1] * (age - special[0] + 1))
    return m


def daily_rows(asset, start, end, rng, budget, special=None, noise=None, shrink=1.0):
    """生成一个素材在 [start, end] 每天的平台数据和 MMP 数据。"""
    ch, mk = CHANNEL[asset["channel"]], MARKET[asset["market"]]
    cq, vq, valq = quality(asset["tags"], shrink)
    noise = noise if noise is not None else rng.lognormvariate(0, 0.08)
    launch = dt.date.fromisoformat(asset["launch_date"])
    out = []
    d = max(start, launch)
    while d <= end:
        age = (d - launch).days
        f = fatigue(age, special)
        ctr = ch["ctr"] * mk["ctr"] * cq * noise * f * rng.lognormvariate(0, 0.05)
        spend = budget * (cq * noise * f) ** 1.6 * rng.lognormvariate(0, 0.12)
        imp = int(spend / (ch["cpm"] * mk["cpm"]) * 1000)
        clicks = int(round(imp * ctr))
        inst = int(round(clicks * ch["cvr"] * vq * rng.lognormvariate(0, 0.1)))
        room = int(round(clicks * mk["room"] * rng.uniform(0.9, 1.1)))
        mmp_inst = int(round(inst * rng.uniform(0.82, 0.92)))
        rev = round(mmp_inst * mk["arpi"] * valq * rng.lognormvariate(0, 0.15), 2)
        d1 = int(round(mmp_inst * 0.3 * rng.uniform(0.85, 1.15)))
        out.append({"date": d.isoformat(), "impressions": imp, "clicks": clicks, "spend": round(spend, 2),
                    "installs": inst, "room": room, "mmp_installs": mmp_inst, "revenue_d0": rev, "d1": d1})
        d += dt.timedelta(days=1)
    return out


def ad_name(asset):
    aid, r = asset["asset_id"], asset["aspect_ratio"].replace(":", "x")
    ch = asset["channel"]
    if ch == "巨量引擎":
        return "[%s]_巨量_%s" % (aid, r)
    if ch == "腾讯广告":
        return "%s_腾讯_%s_%s" % (asset["market"], aid, r)
    if ch == "快手磁力":
        return "%s_磁力_%s" % (aid, r)
    if ch == "小红书":
        return "小红书 | %s | %s | %s" % (asset["market"], aid, r)
    return "端内KV | %s | %s" % (aid, r)


_CN = ["日期", "广告名称", "曝光", "点击", "消耗", "激活", "进房上麦人数"]
FORMATS = {c: list(_CN) for c in CHANNEL}
MMP_HEADER = ["日期", "媒体", "广告名称", "激活", "首日收入", "次日留存人数"]
MEDIA_SOURCE = {c: c for c in CHANNEL}


def platform_row(channel, date, name, r):
    return [date, name, r["impressions"], r["clicks"], "%.2f" % r["spend"], r["installs"], r["room"]]


def mmp_row(channel, date, name, r):
    return [date, MEDIA_SOURCE[channel], name, r["mmp_installs"], "%.2f" % r["revenue_d0"], r["d1"]]
