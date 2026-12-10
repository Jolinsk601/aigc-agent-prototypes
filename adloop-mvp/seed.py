"""重置演示数据：建 36 张已打标素材，并生成 3 份渠道报表 + 1 份 MMP 报表（samples/）。

报表只写到 samples/，不直接入库；入库要在网页上“导入”，走和真实报表一样的流程。
用法：python3 seed.py
"""
import csv
import datetime as dt
import json
import os
import random

import sim
from common import DB_PATH, SAMPLES, TAXONOMY, db, init_db, now_iso

START = dt.date(2026, 11, 12)
AS_OF = dt.date(2026, 12, 9)
SEED = 42


def build_assets(rng):
    assets = []
    counters = {}
    groups = [(c, m) for m in ("SA", "AE") for c in ("Snapchat", "TikTok", "Meta")]

    def new(channel, market, tags, launch, budget, special=None, lang=None):
        created = launch - dt.timedelta(days=1)
        day = created.strftime("%Y%m%d")
        counters[day] = counters.get(day, 0) + 1
        aid = "MKT_%s_%04d" % (day, counters[day])
        ratio = {"Snapchat": "9:16", "TikTok": "9:16", "Meta": rng.choice(["1:1", "4:5"])}[channel]
        a = {"asset_id": aid, "channel": channel, "market": market, "aspect_ratio": ratio,
             "language": lang or ("ar-" + market if rng.random() < 0.7 else "en-US"), "tags": tags,
             "launch_date": launch.isoformat(), "budget": budget, "special": special,
             "created_at": created.isoformat() + "T10:00:00"}
        assets.append(a)
        return a

    # 两个“爆款进入衰退”的素材：最后 3 天点击率和消耗明显下滑
    decay_from = (AS_OF - dt.timedelta(days=2))
    hit1 = {"subject": "黄金跑车", "background": "暗夜", "color_tone": "暖金",
            "hook_type": "视觉反差-低开高走", "copy_type": "特权免费领"}
    new("Snapchat", "SA", hit1, dt.date(2026, 11, 14), 420,
        special=((decay_from - dt.date(2026, 11, 14)).days, 0.15), lang="ar-SA")
    hit2 = {"subject": "贵族徽章", "background": "沙漠落日", "color_tone": "紫金",
            "hook_type": "真人反应", "copy_type": "同城语音派对"}
    new("TikTok", "AE", hit2, dt.date(2026, 11, 16), 380,
        special=((decay_from - dt.date(2026, 11, 16)).days, 0.14), lang="ar-AE")

    # 其余素材：主体和文案轮流分配，保证每个标签都有样本
    for market in ("SA", "AE"):
        subj = TAXONOMY["subject"]["values"][:]
        copy = TAXONOMY["copy_type"]["values"][:]
        rng.shuffle(subj)
        rng.shuffle(copy)
        n = 0
        for channel, mk in groups:
            if mk != market:
                continue
            for _ in range(5):
                tags = {"subject": subj[n % len(subj)], "copy_type": copy[(n * 3 + 1) % len(copy)]}
                # 演示“高潜组合”：奇幻神兽 × 特权免费领 从未一起投放过
                if tags["subject"] == "奇幻神兽" and tags["copy_type"] == "特权免费领":
                    tags["copy_type"] = "结识新朋友"
                for d in ("background", "color_tone", "hook_type"):
                    tags[d] = rng.choice(TAXONOMY[d]["values"])
                launch = START + dt.timedelta(days=rng.randint(0, 16))
                new(channel, market, tags, launch, rng.uniform(70, 200))
                n += 1
    # 4 个刚上线、样本不足的素材（显示为“观察中”）
    for i in range(4):
        tags = {d: rng.choice(TAXONOMY[d]["values"]) for d in TAXONOMY}
        if tags["subject"] == "奇幻神兽" and tags["copy_type"] == "特权免费领":
            tags["copy_type"] = "同城语音派对"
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
    extra = [("Snapchat", "SA_Broad_Ramadan_Test_v3", 110), ("Meta", "Meta | AE | retarget_lal_2pct", 95),
             ("TikTok", "SA_TT_MKT_20261101_0099_AR_party", 60)]
    for ch, name, budget in extra:
        fake = {"asset_id": "X", "channel": ch, "market": "SA", "launch_date": "2026-11-20",
                "tags": {}, "aspect_ratio": "9:16", "language": "ar"}
        for r in sim.daily_rows(fake, START, AS_OF, rng, budget):
            plat[ch].append(sim.platform_row(ch, r["date"], name, r))
    bad = plat["Meta"][5][:]
    bad[3] = int(bad[2]) + 10  # 点击 > 曝光
    plat["Meta"].append(bad)
    plat["Snapchat"].append(plat["Snapchat"][10][:])  # 重复行

    for rows in plat.values():
        rows.sort(key=lambda r: (str(r[0]), r[1]))
    mmp.sort(key=lambda r: (r[0], r[2]))
    s, e = START.strftime("%m%d"), AS_OF.strftime("%m%d")
    write_csv(os.path.join(SAMPLES, "snapchat_ads_%s-%s.csv" % (s, e)), sim.FORMATS["Snapchat"], plat["Snapchat"])
    write_csv(os.path.join(SAMPLES, "tiktok_ads_%s-%s.csv" % (s, e)), sim.FORMATS["TikTok"], plat["TikTok"])
    write_csv(os.path.join(SAMPLES, "meta_ads_%s-%s.csv" % (s, e)), sim.FORMATS["Meta"], plat["Meta"])
    write_csv(os.path.join(SAMPLES, "mmp_cohort_%s-%s.csv" % (s, e)), sim.MMP_HEADER, mmp)
    print("素材 %d 张；报表已写入 %s" % (len(assets), SAMPLES))


if __name__ == "__main__":
    main()
