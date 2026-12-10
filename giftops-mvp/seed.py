"""重置演示数据：建约 30 个已打标礼物，生成两份礼物日报（samples/）。

- gift_daily_1012-1210.csv：最近 60 天，英文列名。
- gift_daily_2025跨年.csv：去年跨年前后 11 天，中文列名（给“节日备货”规则看上一次同节日的表现）。
日报只写到 samples/，不直接入库；入库要在网页上“导入”，走和真实报表一样的流程。
内置的可被规则识别的情况：一个衰退的常青款、一个货架缺口、一个临近的节日、一个尝鲜款、
一个低曝光高复送款、一个两期都低的待下架款，外加活动期、新品期和几行脏数据。
用法：python3 seed.py
"""
import csv
import datetime as dt
import json
import os
import random

import sim
from common import CFG, DATA, DB_PATH, SAMPLES, db, init_db, now_iso, price_tier

START = dt.date(2026, 10, 12)
AS_OF = dt.date(2026, 12, 10)
LAST_NY = (dt.date(2025, 12, 24), dt.date(2026, 1, 3))
SEED = 7
WHITE_FRIDAY = (dt.date(2026, 11, 27), dt.date(2026, 11, 29))
BOTH = ["SA", "AE"]

# 名称, 钻石价, 题材, 风格, 场景, 特效, 上架日, 市场, 隐含参数
CATALOG = [
    # 入门
    ("玫瑰花", 9, "浪漫告白", "Q 版卡通", "告白", "静态", "2025-06-01", BOTH, {"slot": (1, 1)}),
    ("阿拉伯咖啡", 19, "美食饮品", "阿拉伯宫廷", "打招呼", "静态", "2025-06-01", BOTH, {"slot": (1, 2)}),
    ("椰枣甜心", 29, "美食饮品", "Q 版卡通", "打招呼", "小动效", "2025-09-10", BOTH, {"slot": (1, 3)}),
    ("小骆驼", 49, "神兽萌宠", "Q 版卡通", "打招呼", "小动效", "2025-08-01", BOTH, {"slot": (1, 4)}),
    ("小金冠", 59, "宫廷珠宝", "Q 版卡通", "PK 助力", "小动效", "2025-11-01", BOTH, {"slot": (1, 6)}),
    ("爱心气球", 66, "浪漫告白", "梦幻星光", "告白", "小动效", "2025-07-15", BOTH, {"slot": (1, 5)}),
    ("椰枣奶茶", 59, "美食饮品", "Q 版卡通", "打招呼", "小动效", "2026-12-07", BOTH, {"slot": (1, 7)}),  # 新品期
    # 中档
    ("粉胖熊抱玫瑰", 520, "浪漫告白", "Q 版卡通", "告白", "小动效", "2025-05-20", BOTH,
     {"slot": (1, 8), "conv": 1.15, "events": [WHITE_FRIDAY]}),
    ("告白信封", 299, "浪漫告白", "梦幻星光", "告白", "小动效", "2025-09-01", BOTH, {"slot": (2, 1), "conv": 1.2}),
    ("猎鹰", 399, "神兽萌宠", "写实奢华", "进场炫耀", "小动效", "2025-10-01", BOTH, {"slot": (2, 2)}),
    ("沙漠跑车", 666, "奢华载具", "写实奢华", "进场炫耀", "小动效", "2025-08-20", BOTH, {"slot": (2, 3)}),
    ("宫廷宝石戒指", 888, "宫廷珠宝", "阿拉伯宫廷", "告白", "小动效", "2025-10-15", BOTH,
     {"slot": (2, 4), "events": [WHITE_FRIDAY]}),
    ("哈利法塔", 199, "地标建筑", "写实奢华", "PK 助力", "静态", "2025-04-01", BOTH, {"slot": (2, 5)}),
    ("甜品塔", 128, "美食饮品", "Q 版卡通", "生日", "小动效", "2025-12-01", BOTH, {"slot": (2, 6)}),
    # 高档
    ("黄金跑车", 3000, "奢华载具", "写实奢华", "进场炫耀", "全屏特效", "2025-08-01", BOTH,
     {"slot": (1, 9), "conv": 1.6, "decline": ("2026-12-04", 0.55)}),
    ("魔法飞毯", 1999, "奢华载具", "阿拉伯宫廷", "进场炫耀", "全屏特效", "2025-09-20", BOTH, {"slot": (2, 7)}),
    ("星光独角兽", 2888, "神兽萌宠", "梦幻星光", "进场炫耀", "全屏特效", "2026-09-15", BOTH,
     {"slot": (2, 8), "conv": 1.7, "repeat": 0.12}),
    ("宫廷王冠", 5200, "宫廷珠宝", "阿拉伯宫廷", "PK 助力", "全屏特效", "2025-07-01", BOTH,
     {"slot": (2, 9), "events": [WHITE_FRIDAY]}),
    ("摩天轮之夜", 1314, "地标建筑", "梦幻星光", "生日", "全屏特效", "2026-05-01", BOTH,
     {"slot": (3, 2), "conv": 0.62, "repeat": 0.13}),
    ("招财金龙", 1688, "神兽萌宠", "国潮", "PK 助力", "全屏特效", "2026-03-01", BOTH,
     {"slot": (3, 1), "conv": 0.7, "repeat": 0.55}),
    # 豪华
    ("皇家游艇", 10000, "奢华载具", "写实奢华", "进场炫耀", "全屏特效", "2025-06-15", BOTH, {"slot": (3, 3)}),
    ("沙漠城堡", 18888, "地标建筑", "阿拉伯宫廷", "进场炫耀", "全屏特效", "2025-10-01", BOTH, {"slot": (3, 4)}),
    ("神龙降临", 13140, "神兽萌宠", "梦幻星光", "PK 助力", "全屏特效", "2025-12-12", BOTH, {"slot": (3, 5)}),
    ("钻石宫殿", 29999, "宫廷珠宝", "写实奢华", "进场炫耀", "全屏特效", "2026-02-01", BOTH, {"slot": (3, 6)}),
]
# 节日礼物：(名称, 价, 风格, 特效, 上架, 下架, 市场, 节日)
FESTIVAL = [
    ("跨年烟花", 520, "梦幻星光", "全屏特效", "2025-12-20", "2026-01-05", BOTH, "新年跨年"),
    ("新年水晶球", 99, "Q 版卡通", "小动效", "2025-12-22", "2026-01-05", BOTH, "新年跨年"),
    ("国庆猎鹰旗", 1000, "阿拉伯宫廷", "全屏特效", "2026-11-25", "2026-12-06", ["AE"], "阿联酋国庆日"),
]


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def main():
    rng = random.Random(SEED)
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    init_db()
    os.makedirs(SAMPLES, exist_ok=True)
    counters = {}
    gifts, profiles = [], {}

    def add(name, price, tags, listed, markets, prof, holiday=None, delisted=None):
        day = listed.replace("-", "")
        counters[day] = counters.get(day, 0) + 1
        gid = "GIFT_%s_%04d" % (day, counters[day])
        g = {"gift_id": gid, "name": name, "price_diamonds": price, "markets": markets, "holiday": holiday,
             "listed_at": listed + "T20:00:00", "delisted_at": delisted + "T00:00:00" if delisted else None,
             "tags": tags, "price_tier": price_tier(price)}
        prof.setdefault("repeat", round(rng.uniform(0.28, 0.32), 3))
        gifts.append(g)
        profiles[gid] = prof
        return g

    for name, price, theme, style, scene, fx, listed, mks, prof in CATALOG:
        add(name, price, {"theme": theme, "style": style, "scene": scene, "fx_level": fx}, listed, mks, dict(prof))
    for name, price, style, fx, listed, delisted, mks, hol in FESTIVAL:
        add(name, price, {"theme": "节日限定", "style": style, "scene": "节日", "fx_level": fx}, listed, mks,
            {"slot": (1, 1)}, holiday=hol, delisted=delisted)

    conn = db()
    for g in gifts:
        conn.execute("INSERT INTO gifts(gift_id,name,price_diamonds,markets,holiday,parent_asset_id,suggestion_id,source,"
                     "is_sim,listed_at,delisted_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                     (g["gift_id"], g["name"], g["price_diamonds"], json.dumps(g["markets"]), g["holiday"], None,
                      None, "历史礼物", 0, g["listed_at"], g["delisted_at"], now_iso()))
        conn.execute("INSERT INTO gift_tag_versions VALUES(?,?,?,?,?,?)",
                     (g["gift_id"], 1, json.dumps(g["tags"], ensure_ascii=False), "系统", "入库打标", now_iso()))
    conn.commit()
    conn.close()

    # 隐含参数只给模拟器用（“模拟上架后数据”时继续生成），归因和规则代码不读
    def ser(p):
        q = dict(p)
        if "decline" in q:
            q["decline"] = list(q["decline"])
        if "events" in q:
            q["events"] = [[a.isoformat(), b.isoformat()] for a, b in q["events"]]
        return q
    with open(os.path.join(DATA, "sim_profiles.json"), "w", encoding="utf-8") as f:
        json.dump({k: ser(v) for k, v in profiles.items()}, f, ensure_ascii=False, indent=1)

    def live(p):
        q = dict(p)
        if "decline" in q:
            q["decline"] = (dt.date.fromisoformat(q["decline"][0]), q["decline"][1])
        return q

    hol = CFG["holidays"]
    recent, last_ny = [], []
    for g in gifts:
        recent += sim.rows_for(g, live(profiles[g["gift_id"]]), START, AS_OF, rng, hol)
        last_ny += sim.rows_for(g, live(profiles[g["gift_id"]]), LAST_NY[0], LAST_NY[1], rng, hol)

    def to_row(r):
        return [r[k] for k in sim.HEADER_EN]

    rows = [to_row(r) for r in recent]
    # 真实日报里会有的脏数据
    d0 = START
    for i in range(60):
        d = (d0 + dt.timedelta(days=i)).isoformat()
        rows.append([d, "G_LEGACY_0007", "SA", 3000, 41, 60, 60 * 99, 9, "P3-08", 0])  # 老礼物，没有 GIFT_ 编号
    rows.append([AS_OF.isoformat(), "GIFT_20250101_0099", "AE", 1200, 15, 20, 20 * 299, 3, "P3-09", 0])  # 编号不在礼物库
    bad = rows[40][:]
    bad[4] = bad[3] + 50  # 送礼人数 > 面板曝光
    rows.append(bad)
    odd = rows[120][:]
    odd[6] = int(odd[6] * 2.2)  # 流水和 送出次数 × 单价 对不上
    rows[120] = odd
    rows.append(rows[200][:])  # 同一行重复导出
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    write_csv(os.path.join(SAMPLES, "gift_daily_%s-%s.csv" % (START.strftime("%m%d"), AS_OF.strftime("%m%d"))),
              sim.HEADER_EN, rows)
    ny = sorted([to_row(r) for r in last_ny], key=lambda r: (r[0], r[1], r[2]))
    write_csv(os.path.join(SAMPLES, "gift_daily_2025跨年.csv"), sim.HEADER_CN, ny)
    print("礼物 %d 个；日报 %d + %d 行已写入 %s" % (len(gifts), len(rows), len(ny), SAMPLES))


if __name__ == "__main__":
    main()
