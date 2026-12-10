"""重置演示数据：建国内渠道素材，并生成渠道报表 + 1 份 MMP 报表（samples/）。

报表只写到 samples/，不直接入库；入库要在网页上“导入”，走和真实报表一样的流程。
用法：python3 seed.py
"""
import csv
import datetime as dt
import json
import os
import random

import sim
from common import CHANNEL_RATIOS, DB_PATH, SAMPLES, TAXONOMY, db, init_db, now_iso

START = dt.date(2026, 11, 12)
AS_OF = dt.date(2026, 12, 9)
SEED = 42


def build_assets(rng):
    assets = []
    counters = {}
    groups = [(c, m) for m in ("SHOW", "VOICE") for c in sim.CHANNEL]

    def new(channel, market, tags, launch, budget, special=None):
        created = launch - dt.timedelta(days=1)
        day = created.strftime("%Y%m%d")
        counters[day] = counters.get(day, 0) + 1
        aid = "MKT_%s_%04d" % (day, counters[day])
        ratio = rng.choice(CHANNEL_RATIOS[channel])
        a = {"asset_id": aid, "channel": channel, "market": market, "aspect_ratio": ratio,
             "language": "zh-CN", "tags": tags, "launch_date": launch.isoformat(), "budget": budget,
             "special": special, "created_at": created.isoformat() + "T10:00:00"}
        assets.append(a)
        return a

    # 两个“爆款进入衰退”的素材：最后 3 天点击率和消耗明显下滑
    decay_from = (AS_OF - dt.timedelta(days=2))
    hit1 = {"subject": "PK 冲榜", "background": "直播间舞台", "color_tone": "暖金",
            "hook_type": "视觉反差-低开高走", "copy_type": "冲榜助力"}
    new("巨量引擎", "SHOW", hit1, dt.date(2026, 11, 14), 420,
        special=((decay_from - dt.date(2026, 11, 14)).days, 0.15))
    hit2 = {"subject": "贵族进场炫耀", "background": "语聊麦位", "color_tone": "紫金",
            "hook_type": "真人反应", "copy_type": "上麦交友"}
    new("腾讯广告", "VOICE", hit2, dt.date(2026, 11, 16), 380,
        special=((decay_from - dt.date(2026, 11, 16)).days, 0.14))

    # 其余素材：主体和文案轮流分配，保证每个标签都有样本。每组 3 张。
    for market in ("SHOW", "VOICE"):
        subj = TAXONOMY["subject"]["values"][:]
        copy = TAXONOMY["copy_type"]["values"][:]
        rng.shuffle(subj)
        rng.shuffle(copy)
        n = 0
        for channel, mk in groups:
            if mk != market:
                continue
            for _ in range(3):
                tags = {"subject": subj[n % len(subj)], "copy_type": copy[(n * 3 + 1) % len(copy)]}
                # 演示“高潜组合”：主播才艺高光 × 特权免费领 从未一起投放过
                if tags["subject"] == "主播才艺高光" and tags["copy_type"] == "特权免费领":
                    tags["copy_type"] = "上麦交友"
                for d in ("background", "color_tone", "hook_type"):
                    tags[d] = rng.choice(TAXONOMY[d]["values"])
                launch = START + dt.timedelta(days=rng.randint(0, 16))
                new(channel, market, tags, launch, rng.uniform(80, 220))
                n += 1
    # 4 个刚上线、样本不足的素材（显示为“观察中”）
    for i in range(4):
        tags = {d: rng.choice(TAXONOMY[d]["values"]) for d in TAXONOMY}
        if tags["subject"] == "主播才艺高光" and tags["copy_type"] == "特权免费领":
            tags["copy_type"] = "进房看才艺"
        ch, mk = groups[i]
        new(ch, mk, tags, AS_OF - dt.timedelta(days=1), rng.uniform(8, 15))
    return assets


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def _store_assets(assets):
    conn = db()
    for a in assets:
        conn.execute(
            "INSERT INTO assets(asset_id,biz_type,channel,market,aspect_ratio,language,base_asset_id,parent_asset_id,"
            "suggestion_id,source,status,launch_date,copy_text,prompt,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (a["asset_id"], "marketing_ad", a["channel"], a["market"], a["aspect_ratio"], a["language"], None, None,
             None, "历史素材", "投放中", a["launch_date"], None, None, a["created_at"]))
        conn.execute("INSERT INTO asset_tag_versions VALUES(?,?,?,?,?,?)",
                     (a["asset_id"], 1, json.dumps(a["tags"], ensure_ascii=False), "系统", "入库自动打标",
                      a["created_at"]))
    conn.commit()
    conn.close()


def ensure_demo_db():
    """没有数据库时写入一份模拟素材（随机种子固定）。已有库则不改、不删。"""
    if os.path.exists(DB_PATH):
        return False
    init_db()
    _store_assets(build_assets(random.Random(SEED)))
    return True


def main():
    rng = random.Random(SEED)
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    import shutil
    shutil.rmtree(os.path.join(os.path.dirname(DB_PATH), "creatives"), ignore_errors=True)  # 旧的出图文件
    init_db()
    os.makedirs(SAMPLES, exist_ok=True)
    for name in os.listdir(SAMPLES):
        if name.endswith(".csv"):
            os.remove(os.path.join(SAMPLES, name))
    assets = build_assets(rng)
    _store_assets(assets)

    plat = {c: [] for c in sim.FORMATS}
    mmp = []
    for a in assets:
        name = sim.ad_name(a)
        for r in sim.daily_rows(a, START, AS_OF, rng, a["budget"], a["special"]):
            plat[a["channel"]].append(sim.platform_row(a["channel"], r["date"], name, r))
            mmp.append(sim.mmp_row(a["channel"], r["date"], name, r))

    # 真实报表里会有的脏数据：广告名没带 Asset_ID、带了但资产库没有、点击大于曝光、同一行重复导出
    extra = [("巨量引擎", "秀场_通投_才艺测试_v3", 110), ("腾讯广告", "语聊 | 再营销 | 2pct", 95),
             ("快手磁力", "SHOW_磁力_MKT_20261101_0099_party", 60)]
    for ch, name, budget in extra:
        fake = {"asset_id": "X", "channel": ch, "market": "SHOW", "launch_date": "2026-11-20",
                "tags": {}, "aspect_ratio": "9:16", "language": "zh-CN"}
        for r in sim.daily_rows(fake, START, AS_OF, rng, budget):
            plat[ch].append(sim.platform_row(ch, r["date"], name, r))
    bad = plat["腾讯广告"][5][:]
    bad[3] = int(bad[2]) + 10  # 点击 > 曝光
    plat["腾讯广告"].append(bad)
    plat["巨量引擎"].append(plat["巨量引擎"][10][:])  # 重复行

    for rows in plat.values():
        rows.sort(key=lambda r: (str(r[0]), r[1]))
    mmp.sort(key=lambda r: (r[0], r[2]))
    s, e = START.strftime("%m%d"), AS_OF.strftime("%m%d")
    for ch, rows in plat.items():
        write_csv(os.path.join(SAMPLES, "%s_ads_%s-%s.csv" % (ch, s, e)), sim.FORMATS[ch], rows)
    write_csv(os.path.join(SAMPLES, "mmp_cohort_%s-%s.csv" % (s, e)), sim.MMP_HEADER, mmp)
    print("素材 %d 张；报表已写入 %s" % (len(assets), SAMPLES))


if __name__ == "__main__":
    main()
