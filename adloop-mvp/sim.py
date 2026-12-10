"""模拟投放效果的隐含模型：只用来造演示数据，归因代码看不到这里的参数。

每个标签对点击率(ctr)、点击到安装(cvr)、单安装首日收入(value)有一个倍数；
素材有随投放天数增加的疲劳衰减。数字都是编的，只为让演示数据有规律可挖。
"""
import datetime as dt
import random

CHANNEL = {  # 基础点击率、千次曝光成本(USD)、点击到安装转化率
    "Snapchat": {"ctr": 0.0065, "cpm": 3.0, "cvr": 0.20},
    "TikTok": {"ctr": 0.0100, "cpm": 4.0, "cvr": 0.15},
    "Meta": {"ctr": 0.0130, "cpm": 6.0, "cvr": 0.12},
}
MARKET = {"SA": {"ctr": 1.0, "cpm": 1.0, "arpi": 0.40}, "AE": {"ctr": 0.92, "cpm": 1.2, "arpi": 0.50}}

EFFECT = {  # (ctr, cvr, value)
    "subject": {"黄金跑车": (1.15, 1.0, 1.2), "奇幻神兽": (1.32, 1.0, 1.0), "贵族徽章": (0.95, 1.0, 1.25),
                "语聊麦位": (0.85, 1.15, 0.9), "礼物宝箱": (1.0, 0.95, 1.0)},
    "background": {"暗夜": (0.86, 1.0, 1.0), "斋月星月宫殿": (1.22, 1.0, 1.05), "沙漠落日": (0.96, 1.0, 1.0),
                   "派对房间": (1.0, 1.05, 1.0)},
    "color_tone": {"暖金": (1.08, 1.0, 1.05), "紫金": (1.0, 1.0, 1.0), "冷蓝": (0.9, 1.0, 0.95)},
    "hook_type": {"视觉反差-低开高走": (1.1, 1.0, 1.1), "真人反应": (1.0, 1.1, 1.0), "特效爆发": (1.3, 0.8, 0.55),
                  "利益直给": (0.9, 1.2, 0.9)},
    "copy_type": {"特权免费领": (1.04, 1.4, 0.85), "同城语音派对": (1.0, 1.0, 1.1), "限时开斋节礼包": (1.05, 1.05, 1.2),
                  "结识新朋友": (0.95, 1.0, 0.9)},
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
        # 平台按效果分配预算：点击率越高、衰减越少，花得越多
        spend = budget * (cq * noise * f) ** 1.6 * rng.lognormvariate(0, 0.12)
        imp = int(spend / (ch["cpm"] * mk["cpm"]) * 1000)
        clicks = int(round(imp * ctr))
        inst = int(round(clicks * ch["cvr"] * vq * rng.lognormvariate(0, 0.1)))
        mmp_inst = int(round(inst * rng.uniform(0.82, 0.92)))
        rev = round(mmp_inst * mk["arpi"] * valq * rng.lognormvariate(0, 0.15), 2)
        d1 = int(round(mmp_inst * 0.3 * rng.uniform(0.85, 1.15)))
        out.append({"date": d.isoformat(), "impressions": imp, "clicks": clicks, "spend": round(spend, 2),
                    "installs": inst, "mmp_installs": mmp_inst, "revenue_d0": rev, "d1": d1})
        d += dt.timedelta(days=1)
    return out


# ---------- 各渠道报表格式（模拟，列名参照各平台常见导出，不保证与真实导出完全一致） ----------
def ad_name(asset):
    aid, r, lang = asset["asset_id"], asset["aspect_ratio"].replace(":", "x"), asset["language"][:2].upper()
    if asset["channel"] == "Snapchat":
        return "[%s]_Snap_%s_%s" % (aid, r, lang)
    if asset["channel"] == "TikTok":
        return "%s_TT_%s_%s_party" % (asset["market"], aid, lang)
    return "Meta | %s | %s | %s" % (asset["market"], aid, r)


FORMATS = {
    "Snapchat": ["Day", "Ad Name", "Paid Impressions", "Swipe Ups", "Amount Spent (USD)", "Installs"],
    "TikTok": ["By Day", "Ad name", "Impression", "Clicks (Destination)", "Cost (USD)", "App Install"],
    "Meta": ["Reporting starts", "Ad name", "Impressions", "Link clicks", "Amount spent (USD)", "Mobile app installs"],
}
MMP_HEADER = ["Date", "Media Source", "Ad", "Installs", "Revenue D0 (USD)", "D1 Retained Users"]
MEDIA_SOURCE = {"Snapchat": "snapchat_int", "TikTok": "bytedanceglobal_int", "Meta": "Facebook Ads"}


def platform_row(channel, date, name, r):
    if channel == "TikTok":
        date = date.replace("-", "/")
    return [date, name, r["impressions"], r["clicks"], "%.2f" % r["spend"], r["installs"]]


def mmp_row(channel, date, name, r):
    return [date, MEDIA_SOURCE[channel], name, r["mmp_installs"], "%.2f" % r["revenue_d0"], r["d1"]]
