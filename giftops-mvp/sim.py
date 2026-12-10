"""模拟礼物日报的隐含模型：只用来造演示数据，归因和规则代码看不到这里的参数。

每个标签对面板转化率有一个倍数；新礼物前几天有新鲜感加成；节日题材在节日前后走高；
活动期打折、转化率翻倍。数字都是编的，只为让演示数据有规律可挖。
"""
import datetime as dt

BASE_CONV = {"入门": 0.040, "中档": 0.012, "高档": 0.0028, "豪华": 0.0006}   # 面板转化率
SENDS = {"入门": 2.6, "中档": 1.6, "高档": 1.25, "豪华": 1.05}              # 人均送出
PAGE_UV = {1: 38000, 2: 21000, 3: 9000}                                       # 面板第几页 → 日曝光人数
MARKET_UV = {"SHOW": 1.0, "VOICE": 0.62}

THEME = {"豪车座驾": 1.05, "国风仙侠": 1.0, "心动告白": 1.38, "节日限定": 1.0, "赛博机甲": 0.97,
         "舞台应援": 0.9, "城市地标": 0.88}
STYLE = {"Q 版卡通": 1.0, "写实奢华": 1.0, "新中式": 1.16, "国潮": 0.86, "梦幻星光": 1.0}
FX = {"静态": 0.93, "小动效": 1.0, "全屏特效": 1.06}


def tag_mult(tags, shrink=1.0):
    m = THEME.get(tags.get("theme"), 1) * STYLE.get(tags.get("style"), 1) * FX.get(tags.get("fx_level"), 1)
    return m ** shrink


def novelty(age):
    """上架第 age 天（第 1 天 = 上架当天）的新鲜感倍数。"""
    if age <= 6:
        return 1.0 + 0.8 * (7 - age) / 6
    return max(0.88, 1 - 0.0015 * age)


def daily_row(g, market, d, rng, prof, holidays):
    """g：礼物（含 tags、price_diamonds、price_tier、listed_at、holiday）；prof：隐含参数。"""
    listed = dt.date.fromisoformat(g["listed_at"][:10])
    age = (d - listed).days + 1
    tier = g["price_tier"]
    page, pos = prof.get("slot", (1, 5))
    uv = int(PAGE_UV[page] * MARKET_UV[market] * rng.lognormvariate(0, 0.07))
    conv = BASE_CONV[tier] * tag_mult(g["tags"], prof.get("shrink", 1.0)) * prof.get("conv", 1.0) * novelty(age)
    conv *= rng.lognormvariate(0, 0.09)
    # 节日：本节日前 7 天到后 3 天走高；不在季的节日礼物偏冷
    if g["tags"].get("theme") == "节日限定":
        hit = False
        for h in holidays:
            if h["name"] == g.get("holiday"):
                for hd in (h["date"], h.get("last_date")):
                    if hd and -7 <= (d - dt.date.fromisoformat(hd)).days <= 3:
                        hit = True
        conv *= 1.7 if hit else 0.8
    dec = prof.get("decline")  # (开始日期, 转化率倍数)：造“衰退”
    if dec and d >= dec[0]:
        conv *= dec[1]
    event = any(a <= d <= b for a, b in prof.get("events", []))
    if event:
        conv *= 1.8
    senders = max(0, int(round(uv * conv)))
    sends = max(senders, int(round(senders * SENDS[tier] * prof.get("sps", 1.0) * rng.lognormvariate(0, 0.08))))
    price = g["price_diamonds"] * (0.7 if event else 1.0)
    diamonds = int(round(sends * price))
    rep_rate = prof.get("repeat", 0.30) * rng.lognormvariate(0, 0.12)
    rep = min(senders, int(round(senders * rep_rate)))
    return {"date": d.isoformat(), "gift_id": g["gift_id"], "market": market, "panel_uv": uv, "senders": senders,
            "send_count": sends, "diamonds": diamonds, "repeat_senders_7d": rep,
            "panel_slot": "P%d-%02d" % (page, pos), "is_event": 1 if event else 0}


def rows_for(g, prof, start, end, rng, holidays, markets=None):
    listed = dt.date.fromisoformat(g["listed_at"][:10])
    delisted = dt.date.fromisoformat(g["delisted_at"][:10]) if g.get("delisted_at") else None
    out = []
    for mk in markets or g["markets"]:
        d = max(start, listed)
        while d <= end and (not delisted or d < delisted):
            out.append(daily_row(g, mk, d, rng, prof, holidays))
            d += dt.timedelta(days=1)
    return out


HEADER_EN = ["date", "gift_id", "market", "panel_uv", "senders", "send_count", "diamonds", "repeat_senders_7d",
             "panel_slot", "is_event"]
HEADER_CN = ["日期", "礼物ID", "业务场景", "面板曝光人数", "送礼人数", "送出次数", "流水(钻)", "7日复送人数", "面板位置", "是否活动"]
