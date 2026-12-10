"""礼物日报导入（PRD 模块四 4.1）：列名映射 → 匹配 GIFT_ 编号 → 校验 → 覆盖写入。

只接按“日期 × 礼物 × 业务场景”聚合的数据；表头里出现用户 ID、主播 ID 这类明细列会直接拒绝。
"""
import csv
import datetime as dt
import io
import json
import uuid

from common import GIFT_ID_RE, MARKET_ALIAS, _lock, db, now_iso

ALIASES = {
    "date": ["date", "day", "日期"],
    "gift_id": ["gift_id", "gift id", "礼物id", "礼物 id", "礼物编号"],
    "market": ["market", "scene", "业务场景", "场景", "市场"],
    "panel_uv": ["panel_uv", "panel uv", "面板曝光人数", "面板曝光"],
    "senders": ["senders", "sender_uv", "送礼人数"],
    "send_count": ["send_count", "sends", "送出次数"],
    "diamonds": ["diamonds", "revenue_diamonds", "流水(钻)", "流水（钻）", "流水"],
    "repeat_senders_7d": ["repeat_senders_7d", "7日复送人数", "7 日复送人数"],
    "panel_slot": ["panel_slot", "slot", "面板位置"],
    "is_event": ["is_event", "event", "是否活动"],
}
REQUIRED = ["date", "gift_id", "market", "panel_uv", "senders", "send_count", "diamonds"]
PRIVATE_COLS = ["user_id", "uid", "用户id", "anchor_id", "host_id", "主播id", "receiver_id", "sender_id"]


def _num(v):
    v = (v or "").strip().replace(",", "")
    if v in ("", "-", "--"):
        return 0
    return int(round(float(v)))


def parse(raw_bytes):
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise ValueError("文件是空的")
    header = [h.strip() for h in rows[0]]
    low = [h.lower() for h in header]
    priv = [header[i] for i, h in enumerate(low) if h.replace(" ", "") in PRIVATE_COLS]
    if priv:
        raise ValueError("报表里有用户级明细列（%s）。礼物策略只接聚合数据，请导出按“日期×礼物×业务场景”汇总的日报" % "、".join(priv))
    mapping = {}
    for field, names in ALIASES.items():
        for i, h in enumerate(low):
            if h in names and field not in mapping:
                mapping[field] = i
    miss = [f for f in REQUIRED if f not in mapping]
    if miss:
        raise ValueError("缺少必需的列：%s（表头：%s）" % ("、".join(miss), "、".join(header)))
    return header, mapping, rows[1:]


def run_import(file_name, raw_bytes):
    header, mapping, body = parse(raw_bytes)
    import_id = "IMP_" + uuid.uuid4().hex[:8]
    today = dt.date.today()
    ok = bad = flagged = unmatched = dup = 0
    total = matched = 0
    problems, flags = [], []
    unmatched_ids = {}
    seen = set()
    with _lock:
        conn = db()
        price = {r[0]: r[1] for r in conn.execute("SELECT gift_id, price_diamonds FROM gifts WHERE is_sim=0")}
        for ln, r in enumerate(body, start=2):
            if not any(c.strip() for c in r):
                continue
            g = lambda f: r[mapping[f]] if f in mapping and mapping[f] < len(r) else ""
            try:
                d = dt.date.fromisoformat(g("date").strip().replace("/", "-")[:10])
                raw_id = g("gift_id").strip()
                raw_mk = g("market").strip()
                mk = MARKET_ALIAS.get(raw_mk) or MARKET_ALIAS.get(raw_mk.upper())
                uv, snd, cnt, dia = _num(g("panel_uv")), _num(g("senders")), _num(g("send_count")), _num(g("diamonds"))
                rep = _num(g("repeat_senders_7d")) if "repeat_senders_7d" in mapping else None
                slot = g("panel_slot").strip() or None
                ev = 1 if g("is_event").strip().lower() in ("1", "true", "yes", "是") else 0
            except (ValueError, IndexError) as e:
                bad += 1
                if len(problems) < 20:
                    problems.append("第 %d 行：格式错误（%s）" % (ln, e))
                continue
            err = None
            if d > today:
                err = "日期在未来"
            elif not mk:
                err = "认不出业务场景“%s”" % raw_mk
            elif min(uv, snd, cnt, dia) < 0:
                err = "出现负数"
            elif snd > uv:
                err = "送礼人数 %d 大于面板曝光 %d" % (snd, uv)
            elif cnt < snd:
                err = "送出次数 %d 小于送礼人数 %d" % (cnt, snd)
            elif rep is not None and rep > snd:
                err = "复送人数大于送礼人数"
            if err:
                bad += 1
                if len(problems) < 20:
                    problems.append("第 %d 行：%s（%s %s %s）" % (ln, err, d, raw_id, mk))
                continue
            key = (d.isoformat(), raw_id, mk)
            if key in seen:
                dup += 1
            seen.add(key)
            m = GIFT_ID_RE.fullmatch(raw_id)
            gid = raw_id if m and raw_id in price else None
            flag = None
            if gid and cnt:
                expect = cnt * price[gid]
                if expect and abs(dia - expect) / expect > 0.5:
                    flag = "warn"
                    flagged += 1
                    if len(flags) < 10:
                        flags.append("第 %d 行：%s %s 流水 %s，按送出次数 × 单价应约 %s，差 %.0f%%（已入库，标红）" % (
                            ln, d, gid, f"{dia:,}", f"{expect:,}", abs(dia - expect) / expect * 100))
            total += dia
            if gid:
                matched += dia
            else:
                unmatched += 1
                u = unmatched_ids.setdefault(raw_id, {"raw_id": raw_id, "diamonds": 0, "rows": 0,
                                                     "reason": "编号不是 GIFT_ 格式" if not m else "礼物库里没有这个编号"})
                u["diamonds"] += dia
                u["rows"] += 1
            conn.execute("INSERT OR REPLACE INTO gift_daily VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (d.isoformat(), raw_id, mk, gid, uv, snd, cnt, dia, rep, slot, ev, flag, import_id))
            ok += 1
        if dup:
            problems.insert(0, "有 %d 行与文件内其他行重复（同日期+礼物+业务场景），以最后一行为准，不累加" % dup)
        ulist = sorted(unmatched_ids.values(), key=lambda x: -x["diamonds"])
        for u in ulist:
            u["share"] = u["diamonds"] / total if total else None
        conn.execute("INSERT INTO import_logs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                     (import_id, file_name, len(body), ok, bad, flagged, unmatched, total, matched,
                      json.dumps({f: header[i] for f, i in mapping.items()}, ensure_ascii=False),
                      json.dumps({"problems": problems, "flags": flags, "unmatched": ulist}, ensure_ascii=False),
                      now_iso()))
        conn.commit()
        conn.close()
    return {"import_id": import_id, "rows_total": len(body), "rows_ok": ok, "rows_bad": bad, "rows_flagged": flagged,
            "rows_unmatched": unmatched, "diamonds_total": total, "diamonds_matched": matched,
            "coverage": round(matched / total, 4) if total else None,
            "mapping": {f: header[i] for f, i in mapping.items()}, "problems": problems, "flags": flags,
            "unmatched": ulist}


def link_unmatched(raw_id, gift_id):
    """手动把未匹配的编号指定到礼物库里的某个礼物。"""
    with _lock:
        conn = db()
        if not conn.execute("SELECT 1 FROM gifts WHERE gift_id=? AND is_sim=0", (gift_id,)).fetchone():
            conn.close()
            raise ValueError("礼物库里没有 %s" % gift_id)
        n = conn.execute("UPDATE gift_daily SET gift_id=? WHERE raw_id=?", (gift_id, raw_id)).rowcount
        conn.commit()
        conn.close()
    return n


def import_logs():
    conn = db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM import_logs ORDER BY created_at DESC")]
    conn.close()
    for r in rows:
        r["mapping"] = json.loads(r["mapping"])
        r["problems"] = json.loads(r["problems"])
    return rows
