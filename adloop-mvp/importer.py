"""报表导入（PRD 3.2）：识别报表类型 → 列名映射 → 提取 Asset_ID → 校验 → 覆盖写入。"""
import csv
import datetime as dt
import io
import json
import re
import uuid

from common import ASSET_ID_RE, db, now_iso, _lock

# 列名别名表：标准字段 → 各平台可能的列名（小写比较）
ALIASES = {
    "date": ["day", "date", "by day", "reporting starts", "stat_time_day", "日期", "统计日期"],
    "ad_name": ["ad name", "ad", "ad_name", "广告名称", "广告名"],
    "impressions": ["paid impressions", "impressions", "impression", "展示数", "曝光", "曝光数", "展示"],
    "clicks": ["swipe ups", "link clicks", "clicks (destination)", "clicks", "点击数", "点击"],
    "spend": ["amount spent (usd)", "amount spent", "cost (usd)", "cost", "spend", "消耗", "花费", "消耗金额"],
    "installs": ["installs", "app install", "mobile app installs", "安装", "激活", "激活数"],
    "video_3s": ["2 second video views", "3-second video views", "video views at 3s", "3秒播放"],
    "room_enters": ["进房上麦人数", "进房人数", "上麦人数", "进房", "上麦"],
    # MMP
    "media_source": ["media source", "media_source", "network", "媒体", "媒体来源"],
    "revenue_d0": ["revenue d0 (usd)", "revenue_d0", "day 0 revenue", "首日收入", "首日回收"],
    "d1_retained": ["d1 retained users", "retained_d1", "day 1 retained", "次日留存人数", "次日留存"],
}
CHANNEL_HINTS = {
    "巨量引擎": ["巨量", "oceanengine", "ocean"],
    "腾讯广告": ["腾讯", "广点通"],
    "快手磁力": ["快手", "磁力"],
    "小红书": ["小红书", "redbook"],
    "端内活动KV": ["端内", "活动kv"],
}
MEDIA_TO_CHANNEL = {
    "巨量": "巨量引擎", "腾讯": "腾讯广告", "广点通": "腾讯广告", "快手": "快手磁力", "磁力": "快手磁力",
    "小红书": "小红书", "端内": "端内活动KV",
}


def _num(v, cast=float):
    v = (v or "").strip().replace(",", "").replace("$", "")
    if v in ("", "-", "--"):
        return cast(0)
    return cast(float(v))


def _date(v):
    v = (v or "").strip().replace("/", "-")[:10]
    return dt.date.fromisoformat(v)


def parse(file_name, raw_bytes):
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise ValueError("文件是空的")
    header = [h.strip() for h in rows[0]]
    low = [h.lower() for h in header]
    mapping = {}
    for field, names in ALIASES.items():
        for i, h in enumerate(low):
            if h in names and field not in mapping:
                mapping[field] = i
    rtype = "mmp" if "revenue_d0" in mapping or "media_source" in mapping else "platform"
    need = ["date", "ad_name", "installs"] + (["impressions", "clicks", "spend"] if rtype == "platform" else [])
    miss = [f for f in need if f not in mapping]
    if miss:
        raise ValueError("缺少必需的列：%s（表头：%s）" % ("、".join(miss), "、".join(header)))
    channel = None
    if rtype == "platform":
        blob = (file_name + " " + " ".join(low)).lower()
        scores = {c: sum(h in blob for h in hints) for c, hints in CHANNEL_HINTS.items()}
        channel = max(scores, key=scores.get) if max(scores.values()) else None
        if not channel:
            raise ValueError("认不出是哪个渠道的报表")
    return rtype, channel, header, mapping, rows[1:]


def run_import(file_name, raw_bytes):
    rtype, channel, header, mapping, body = parse(file_name, raw_bytes)
    import_id = "IMP_" + uuid.uuid4().hex[:8]
    today = dt.date.today()
    ok = bad = unmatched = dup = 0
    spend_total = spend_matched = 0.0
    problems = []
    unmatched_names = {}
    seen = set()
    with _lock:
        conn = db()
        known = {r[0] for r in conn.execute("SELECT asset_id FROM assets")}
        for ln, r in enumerate(body, start=2):
            if not any(c.strip() for c in r):
                continue
            g = lambda f: r[mapping[f]] if f in mapping and mapping[f] < len(r) else ""
            try:
                d = _date(g("date"))
                name = g("ad_name").strip()
                if rtype == "platform":
                    imp, clk = _num(g("impressions"), int), _num(g("clicks"), int)
                    spend, inst = _num(g("spend")), _num(g("installs"), int)
                    v3 = _num(g("video_3s"), int) if "video_3s" in mapping else None
                    room = _num(g("room_enters"), int) if "room_enters" in mapping else None
                    err = None
                    if d > today:
                        err = "日期在未来"
                    elif clk > imp:
                        err = "点击数大于曝光数"
                    elif spend < 0 or imp < 0:
                        err = "出现负数"
                    if err:
                        bad += 1
                        if len(problems) < 20:
                            problems.append("第 %d 行：%s（%s）" % (ln, err, name))
                        continue
                    ch = channel
                else:
                    src = g("media_source").lower()
                    ch = next((v for k, v in MEDIA_TO_CHANNEL.items() if k in src), None)
                    inst, rev, d1 = _num(g("installs"), int), _num(g("revenue_d0")), _num(g("d1_retained"), int)
                    if not ch:
                        bad += 1
                        problems.append("第 %d 行：认不出渠道“%s”" % (ln, g("media_source")))
                        continue
            except (ValueError, IndexError) as e:
                bad += 1
                if len(problems) < 20:
                    problems.append("第 %d 行：格式错误（%s）" % (ln, e))
                continue
            key = (d.isoformat(), ch, name)
            if key in seen:
                dup += 1
            seen.add(key)
            m = ASSET_ID_RE.search(name)
            aid = m.group(0) if m and m.group(0) in known else None
            if rtype == "platform":
                spend_total += spend
                if aid:
                    spend_matched += spend
                else:
                    unmatched += 1
                    u = unmatched_names.setdefault(name, {"ad_name": name, "channel": ch, "spend": 0.0,
                                                           "found_id": m.group(0) if m else None})
                    u["spend"] += spend
                conn.execute("INSERT OR REPLACE INTO ad_perf VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (d.isoformat(), ch, name, aid, imp, clk, spend, inst, v3, room, import_id))
            else:
                if not aid:
                    unmatched += 1
                conn.execute("INSERT OR REPLACE INTO mmp_perf VALUES(?,?,?,?,?,?,?,?)",
                             (d.isoformat(), ch, name, aid, inst, rev, d1, import_id))
            ok += 1
        if dup:
            problems.insert(0, "有 %d 行与同文件内其他行重复（同日期+渠道+广告名），以最后一行为准" % dup)
        conn.execute("INSERT INTO import_logs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (import_id, file_name, rtype, channel, len(body), ok, bad, unmatched, round(spend_total, 2),
                      round(spend_matched, 2), json.dumps({f: header[i] for f, i in mapping.items()},
                                                          ensure_ascii=False),
                      json.dumps({"problems": problems, "unmatched": sorted(unmatched_names.values(),
                                                                             key=lambda x: -x["spend"])},
                                 ensure_ascii=False), now_iso()))
        conn.commit()
        conn.close()
    return {"import_id": import_id, "report_type": rtype, "channel": channel, "rows_total": len(body), "rows_ok": ok,
            "rows_bad": bad, "rows_unmatched": unmatched, "spend_total": round(spend_total, 2),
            "spend_matched": round(spend_matched, 2),
            "coverage": round(spend_matched / spend_total, 4) if spend_total else None,
            "mapping": {f: header[i] for f, i in mapping.items()}, "problems": problems,
            "unmatched": sorted(unmatched_names.values(), key=lambda x: -x["spend"])}


def link_unmatched(ad_name, channel, asset_id):
    """手动把未匹配的广告名关联到某个 Asset_ID。"""
    with _lock:
        conn = db()
        if not conn.execute("SELECT 1 FROM assets WHERE asset_id=?", (asset_id,)).fetchone():
            conn.close()
            raise ValueError("资产库里没有 %s" % asset_id)
        n = conn.execute("UPDATE ad_perf SET asset_id=? WHERE ad_name=? AND channel=?",
                         (asset_id, ad_name, channel)).rowcount
        conn.execute("UPDATE mmp_perf SET asset_id=? WHERE ad_name=? AND channel=?", (asset_id, ad_name, channel))
        conn.commit()
        conn.close()
    return n
