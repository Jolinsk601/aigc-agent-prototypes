"""裂变工坊的真实出图：背景层 + 主体层由 gift-agent-mvp 的模型链路画（layer_api.py），
文字由本文件的排版引擎叠加（PRD 4.3：不让模型画字），按「比例 × 语言 × 文案」排出成图，再做机器质检。"""
import concurrent.futures as cf
import json
import os
import re
import subprocess
import threading
import time
import uuid

import arabic_reshaper
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat

from common import CFG, DATA, LLMError, _lock, chat_json, db, llm_available, now_iso

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(DATA, "creatives")
os.makedirs(OUT, exist_ok=True)
GIFT_DIR = os.path.abspath(os.path.join(ROOT, CFG.get("gift_agent_dir", "../gift-agent-mvp")))

SIZES = {"9:16": (1080, 1920), "1:1": (1080, 1080), "4:5": (1080, 1350), "16:9": (1920, 1080)}
# 平台界面遮挡区（上、下、左右，占边长比例）：竖版要躲开顶部账号栏和底部按钮栏
SAFE = {"9:16": (0.12, 0.20, 0.06), "1:1": (0.06, 0.06, 0.06), "4:5": (0.06, 0.08, 0.06), "16:9": (0.08, 0.08, 0.05)}
FONT_AR = ("/System/Library/Fonts/GeezaPro.ttc", 1)
FONT_LATIN = ("/System/Library/Fonts/Supplemental/Arial Black.ttf", 0)
FONT_LATIN_CTA = ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 0)
TONE = {"暖金": {"btn": (245, 190, 60), "btn_text": (40, 24, 0), "accent": (255, 214, 120)},
        "紫金": {"btn": (150, 80, 235), "btn_text": (255, 255, 255), "accent": (240, 200, 110)},
        "冷蓝": {"btn": (50, 130, 255), "btn_text": (255, 255, 255), "accent": (150, 210, 255)}}

# 标签 → 英文出图描述（词表固定，所以可以穷举）
EN = {
    "黄金跑车": "a gleaming golden luxury sports car", "奇幻神兽": "a majestic fantasy mythical beast with shimmering fur and elegant horns",
    "贵族徽章": "an ornate royal noble crest badge with jewels", "语聊麦位": "a glowing golden voice-chat microphone seat on a small stage",
    "礼物宝箱": "an open treasure gift chest overflowing with glowing gems",
    "暗夜": "a dark moody night city skyline with soft bokeh lights", "斋月星月宫殿": "a Ramadan night palace courtyard with elegant arches, hanging lanterns, crescent moon and stars",
    "沙漠落日": "golden desert dunes at sunset with a warm glowing sky", "派对房间": "a festive party room with neon lights, balloons and confetti",
    "暖金": "warm gold and amber palette", "紫金": "royal purple and gold palette", "冷蓝": "cool blue and silver palette",
    "视觉反差-低开高走": "dark at the bottom rising into a bright glowing reveal at the top",
    "真人反应": "a spotlight stage glow as if an audience is reacting", "特效爆发": "a dramatic burst of magical light rays and sparkles",
    "利益直给": "floating gift ribbons and sparkling coins",
}
ANGLES = ["three-quarter front view", "side view with dynamic motion streaks", "low-angle heroic view",
          "slightly top-down glamour view"]
SCENE_VAR = ["wide establishing view", "closer view with rich architectural detail", "symmetrical centered composition",
             "dramatic diagonal lighting"]

# 没有大模型时的内置译文（只覆盖工坊默认文案）
BUILTIN = {
    "免费领贵族座驾": {"ar": "احصل على سيارة النبلاء مجانًا", "en": "Claim Your Royal Ride Free", "tr": "Asil Arabanı Ücretsiz Al"},
    "新人专享贵族特权": {"ar": "امتيازات النبلاء للمستخدمين الجدد", "en": "VIP Perks for New Members", "tr": "Yeni Üyelere VIP Ayrıcalık"},
    "同城语音派对连麦": {"ar": "حفلة صوتية مع أهل مدينتك", "en": "Voice Party in Your City", "tr": "Şehrinde Sesli Parti"},
    "今晚来房间嗨": {"ar": "انضم إلى الحفلة الليلة", "en": "Join the Party Tonight", "tr": "Bu Gece Partiye Katıl"},
    "开斋节限时礼包": {"ar": "باقة العيد لفترة محدودة", "en": "Limited Eid Gift Pack", "tr": "Sınırlı Bayram Paketi"},
    "节日专属礼物免费领": {"ar": "هدية العيد مجانًا لك", "en": "Free Festive Gift for You", "tr": "Sana Özel Bayram Hediyesi"},
    "一句话认识新朋友": {"ar": "تعرّف على أصدقاء جدد بسهولة", "en": "Meet New Friends Instantly", "tr": "Yeni Arkadaşlarla Tanış"},
    "找到聊得来的人": {"ar": "اعثر على من يفهمك", "en": "Find People Who Get You", "tr": "Seni Anlayanları Bul"},
}
CTA = {"ar": "حمّل الآن", "en": "Install Now", "tr": "Hemen İndir"}
AR_RE = re.compile(r"[؀-ۿ]")
CJK_RE = re.compile(r"[㐀-鿿]")

LOC_SYSTEM = """你是中东手游买量广告的本地化文案。把中文广告标题翻译成目标语言，意思不变、口语化、有吸引力。
术语：“新人”指新注册用户（new users / المستخدمين الجدد / yeni kullanıcılar），“贵族”指平台的贵族会员等级（VIP / كبار الشخصيات）。
规则：阿拉伯语用海湾地区也通行的现代标准语，不超过 28 个字符；英语、土耳其语不超过 30 个字符；
阿拉伯语版只用阿拉伯字母，不要夹英文单词或缩写（如 VIP 要译成阿语）；
不加中文没有的数字、价格、承诺；不要引号、表情符号、话题标签。另给每种语言一个 2-3 个词的下载按钮文案。
只输出 JSON：{"copies": [{"zh": "原文", "ar": "...", "en": "...", "tr": "..."}], "cta": {"ar": "...", "en": "...", "tr": "..."}}"""

JOBS = {}  # job_id -> 进度（内存），结果写库


# ---------------- 文案本地化 ----------------
def localize(copies, langs):
    """返回 ({zh: {lang: text}}, {lang: cta}, 来源)。"""
    out = {c: {} for c in copies}
    cta = dict(CTA)
    source = "内置译文"
    if llm_available():
        try:
            d, _ = chat_json([{"role": "system", "content": LOC_SYSTEM},
                              {"role": "user", "content": json.dumps({"copies": copies, "langs": langs}, ensure_ascii=False)}],
                             max_tokens=3000, timeout=90)
            for item in d.get("copies", []):
                if item.get("zh") in out:
                    out[item["zh"]] = {l: str(item.get(l, "")).strip() for l in langs}
            for l in langs:
                if str((d.get("cta") or {}).get(l, "")).strip():
                    cta[l] = str(d["cta"][l]).strip()
            source = "DeepSeek 翻译"
        except (LLMError, ValueError, KeyError, TypeError):
            pass
    for c in copies:
        for l in langs:
            if not out[c].get(l):
                out[c][l] = BUILTIN.get(c, {}).get(l) or c  # 兜底保留原文，质检会拦下
    return out, cta, source


# ---------------- 排版引擎 ----------------
# 阿语字体（Geeza Pro）没有拉丁字母，所以一行文字按文字系统拆成几段，各用各的字体（如阿语里夹的 “VIP”）
_FONTS, _CMAPS = {}, {}


def _font_file(kind, cta=False):
    if kind == "A":
        return FONT_AR
    return FONT_LATIN_CTA if cta else FONT_LATIN


def _font_obj(spec, size):
    k = (spec, size)
    if k not in _FONTS:
        _FONTS[k] = ImageFont.truetype(spec[0], size, index=spec[1])
    return _FONTS[k]


def _cmap(spec):
    if spec not in _CMAPS:
        from fontTools.ttLib import TTCollection, TTFont
        f = TTCollection(spec[0]).fonts[spec[1]] if spec[0].endswith(".ttc") else TTFont(spec[0])
        _CMAPS[spec] = set(f.getBestCmap())
    return _CMAPS[spec]


def _shape(text, lang):
    return get_display(arabic_reshaper.reshape(text), base_dir="R") if lang == "ar" else text


def _runs(visual, lang, cta=False):
    """[(片段, 字体规格)]，按显示顺序。中性字符（空格、标点）跟着前一段走。"""
    if lang != "ar":
        return [(visual, _font_file("L", cta))]
    runs, cur, kind = [], "", None
    for ch in visual:
        k = "L" if (ch.isascii() and ch.isalnum()) or "\u00C0" <= ch <= "\u024F" else (
            "A" if "\u0600" <= ch <= "\u06FF" or "\uFB50" <= ch <= "\uFEFF" else None)
        if k and kind and k != kind:
            runs.append((cur, _font_file(kind, cta)))
            cur = ""
        kind = k or kind or "A"
        cur += ch
    if cur:
        runs.append((cur, _font_file(kind, cta)))
    return runs


def _missing(logical, lang, cta=False):
    """字体里没有的字（会显示成方框）。"""
    miss = set()
    for t, spec in _runs(_shape(logical, lang), lang, cta):
        cm = _cmap(spec)
        miss |= {c for c in t if not c.isspace() and ord(c) not in cm}
    return miss


def _line_width(logical, lang, size, cta=False):
    return sum(_font_obj(spec, size).getlength(t) for t, spec in _runs(_shape(logical, lang), lang, cta))


def _draw_line(draw, x, y, logical, lang, size, anchor, fill, cta=False, dry=False):
    """anchor 两个字母：水平 l/m/r，垂直 a（y 是顶）或 m（y 是中线）。返回外框。"""
    runs = [(t, _font_obj(spec, size)) for t, spec in _runs(_shape(logical, lang), lang, cta)]
    total = sum(f.getlength(t) for t, f in runs)
    asc = max(f.getmetrics()[0] for _, f in runs)
    desc = max(f.getmetrics()[1] for _, f in runs)
    x0 = x if anchor[0] == "l" else (x - total / 2 if anchor[0] == "m" else x - total)
    base = y + asc if anchor[1] == "a" else y + (asc - desc) / 2
    box, cx = None, x0
    for t, f in runs:
        bb = draw.textbbox((cx, base), t, font=f, anchor="ls")
        box = bb if box is None else (min(box[0], bb[0]), min(box[1], bb[1]), max(box[2], bb[2]), max(box[3], bb[3]))
        if not dry:
            draw.text((cx, base), t, font=f, fill=fill, anchor="ls")
        cx += f.getlength(t)
    return [int(v) for v in box]


def _wrap(text, lang, size, max_w):
    """按词换行（逻辑顺序），每行再做阿语字形连写 + 从右到左。"""
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if _line_width(t, lang, size) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _fit(text, lang, box_w, start, max_lines=2):
    size = start
    while size > 28:
        lines = _wrap(text, lang, size, box_w)
        if len(lines) <= max_lines and all(_line_width(l, lang, size) <= box_w for l in lines):
            return lines, size
        size -= 4
    return _wrap(text, lang, size, box_w), size


def _cover(im, w, h):
    s = max(w / im.width, h / im.height)
    im = im.resize((int(im.width * s + 0.5), int(im.height * s + 0.5)), Image.LANCZOS)
    x, y = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((x, y, x + w, y + h))


def _scrim(canvas, box, top=True):
    """文字区域压暗渐变，保证可读性。"""
    W, H = canvas.size
    x0, y0, x1, y1 = box
    g = Image.new("L", (1, 256))
    for i in range(256):
        g.putpixel((0, i), int(190 * (1 - i / 255) ** 1.4))
    g = g.resize((x1 - x0, y1 - y0))
    if not top:
        g = g.transpose(Image.FLIP_TOP_BOTTOM)
    dark = Image.new("RGBA", (x1 - x0, y1 - y0), (8, 6, 16, 255))
    dark.putalpha(g)
    canvas.alpha_composite(dark, (x0, y0))


def _side_scrim(canvas, x0, x1, rtl):
    W, H = canvas.size
    g = Image.new("L", (256, 1))
    for i in range(256):
        v = int(200 * (1 - i / 255) ** 1.2)
        g.putpixel((255 - i if rtl else i, 0), v)
    g = g.resize((x1 - x0, H))
    dark = Image.new("RGBA", (x1 - x0, H), (8, 6, 16, 255))
    dark.putalpha(g)
    canvas.alpha_composite(dark, (x0, 0))


def _lum(c):
    def ch(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(c[0]) + 0.7152 * ch(c[1]) + 0.0722 * ch(c[2])


def _contrast(a, b):
    la, lb = sorted([_lum(a), _lum(b)], reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _draw_cta(draw, canvas, text, lang, tone, cx, y, max_w, rtl, anchor="center"):
    size = 54 if canvas.width >= 1080 else 40
    tw = _line_width(text, lang, size, cta=True)
    arrow = 34
    pad = 48
    bw = min(int(tw + arrow + pad * 2 + 18), max_w)
    bh = 112
    if anchor == "center":
        x0 = int(cx - bw / 2)
    elif anchor == "right":
        x0 = int(cx - bw)
    else:
        x0 = int(cx)
    sh = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle([x0, y + 10, x0 + bw, y + bh + 10], bh // 2, fill=(0, 0, 0, 110))
    canvas.alpha_composite(sh.filter(ImageFilter.GaussianBlur(10)))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([x0, y, x0 + bw, y + bh], bh // 2, fill=tone["btn"] + (255,))
    ty = y + bh // 2
    # 箭头跟阅读方向走：从左到右的语言箭头在右、朝右；阿语镜像
    if rtl:
        ax = x0 + pad
        draw.polygon([(ax, ty), (ax + arrow, ty - 20), (ax + arrow, ty + 20)], fill=tone["btn_text"])
        tx = x0 + pad + arrow + 18
    else:
        ax = x0 + bw - pad
        draw.polygon([(ax, ty), (ax - arrow, ty - 20), (ax - arrow, ty + 20)], fill=tone["btn_text"])
        tx = x0 + pad
    _draw_line(draw, tx, ty, text, lang, size, "lm", tone["btn_text"], cta=True)
    return [x0, y, x0 + bw, y + bh]


def _text_block(canvas, lines, size, lh, x, y, anchor, lang, color):
    """先在文字后面垫一块柔和的暗底（防止压在月亮、灯光等亮处看不清），再写字。
    返回每行的框、结束位置、每行背后的背景色（写字之前量，质检算对比度用）。"""
    draw = ImageDraw.Draw(canvas)
    boxes = [_draw_line(draw, x, y + i * lh, l, lang, size, anchor + "a", color, dry=True) for i, l in enumerate(lines)]
    pad = int(lh * 0.35)
    band = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    bd = ImageDraw.Draw(band)
    for b in boxes:
        bd.rounded_rectangle([b[0] - pad, b[1] - pad // 2, b[2] + pad, b[3] + pad // 2], pad, fill=(10, 6, 20, 150))
    canvas.alpha_composite(band.filter(ImageFilter.GaussianBlur(pad // 2)))
    bgs = []
    for b in boxes:
        region = canvas.crop(tuple(b)).convert("RGB")
        st = ImageStat.Stat(region)
        # 取背景里较亮的那部分（均值 + 1 个标准差）作为最不利情况
        bgs.append(tuple(min(255, int(m + sd)) for m, sd in zip(st.mean, st.stddev)))
    draw = ImageDraw.Draw(canvas)
    for i, l in enumerate(lines):
        _draw_line(draw, x + 3, y + i * lh + 4, l, lang, size, anchor + "a", (0, 0, 0, 150))
        _draw_line(draw, x, y + i * lh, l, lang, size, anchor + "a", color)
    return boxes, y + len(lines) * lh, bgs


def compose(scene_path, subject_path, headline, cta, ratio, lang, tone_name, out_path):
    W, H = SIZES[ratio]
    st, sb, ss = SAFE[ratio]
    safe = [int(W * ss), int(H * st), int(W * (1 - ss)), int(H * (1 - sb))]
    rtl = lang == "ar"
    tone = TONE.get(tone_name, TONE["暖金"])
    canvas = _cover(Image.open(scene_path).convert("RGB"), W, H).convert("RGBA")
    subj = Image.open(subject_path).convert("RGBA")
    a = subj.getchannel("A").histogram()
    subj_clear = sum(a[:16]) / float(subj.width * subj.height)  # 主体层透明区域占比
    draw = ImageDraw.Draw(canvas)
    text_color = (255, 255, 255)
    boxes = []
    if ratio == "16:9":
        # 横版：文字一侧、主体一侧；阿语镜像（文字在右，主体在左）
        half = W // 2
        tx0, tx1 = (half, safe[2]) if rtl else (safe[0], half)
        _side_scrim(canvas, *((half - 120, W) if rtl else (0, half + 120)), rtl=rtl)
        sz = int(min(H * 0.78, half * 0.92))
        sx = (int(W * 0.06) if rtl else W - int(W * 0.06) - sz)
        canvas.alpha_composite(subj.resize((sz, sz), Image.LANCZOS), (sx, (H - sz) // 2 + 20))
        lines, fs = _fit(headline, lang, tx1 - tx0 - 40, 104, 3)
        lh = int(fs * 1.28)
        boxes, y, bgs = _text_block(canvas, lines, fs, lh, tx1 - 20 if rtl else tx0 + 20, int(H * 0.30),
                                    "r" if rtl else "l", lang, text_color)
        draw = ImageDraw.Draw(canvas)
        cta_box = _draw_cta(draw, canvas, cta, lang, tone, (tx1 - 20) if rtl else (tx0 + 20), y + 40,
                            tx1 - tx0 - 40, rtl, anchor="right" if rtl else "left")
    else:
        # 竖版/方版：标题在上（安全区内），主体居中，按钮在安全区底部
        _scrim(canvas, (0, 0, W, int(H * 0.45)), top=True)
        _scrim(canvas, (0, int(H * 0.68), W, H), top=False)
        box_w = safe[2] - safe[0]
        lines, fs = _fit(headline, lang, box_w - 60, 112 if ratio == "9:16" else (96 if ratio == "4:5" else 84),
                         3 if ratio == "9:16" else 2)
        lh = int(fs * 1.28)
        boxes, y, bgs = _text_block(canvas, lines, fs, lh, W // 2, safe[1] + 30, "m", lang, text_color)
        top = y + 20
        cta_y = safe[3] - 112
        avail = cta_y - 30 - top
        sz = int(min(avail, W * 0.86))
        canvas.alpha_composite(subj.resize((sz, sz), Image.LANCZOS), ((W - sz) // 2, top + (avail - sz) // 2))
        draw = ImageDraw.Draw(canvas)
        cta_box = _draw_cta(draw, canvas, cta, lang, tone, W // 2, cta_y, box_w, rtl)
    img = canvas.convert("RGB")
    img.save(out_path, "JPEG", quality=88, optimize=True)
    q = _qc(img, boxes, cta_box, safe, headline, lang, ratio, out_path, text_color, bgs)
    miss = _missing(headline, lang) | _missing(cta, lang, cta=True)
    if miss:
        q["issues"].append("字体缺字，会显示成方框：%s" % " ".join(sorted(miss)))
        q["pass"] = False
    if subj_clear < 0.15:
        q["issues"].append("主体层几乎没有透明区域（抠图失败或图层放反），会挡住背景")
        q["pass"] = False
    q["subject_clear"] = round(subj_clear, 2)
    return q


def _qc(img, boxes, cta_box, safe, headline, lang, ratio, path, text_color, bgs):
    issues = []
    if img.size != SIZES[ratio]:
        issues.append("尺寸不对")
    for b in boxes + [cta_box]:
        if b[0] < safe[0] - 2 or b[1] < safe[1] - 2 or b[2] > safe[2] + 2 or b[3] > safe[3] + 2:
            issues.append("文字或按钮超出平台安全区")
            break
    if lang == "ar" and not AR_RE.search(headline):
        issues.append("阿语版没有阿语文字")
    if CJK_RE.search(headline):
        issues.append("文案没有本地化（还是中文）")
    worst = None
    for bg in bgs:
        c = _contrast(text_color, bg)
        worst = c if worst is None else min(worst, c)
    if worst is not None and worst < 3.0:
        issues.append("文字对比度 %.1f 偏低" % worst)
    kb = os.path.getsize(path) / 1024
    if kb > 1500:
        issues.append("体积 %.0fKB 过大" % kb)
    return {"pass": not issues, "issues": issues, "contrast": round(worst, 1) if worst else None,
            "file_kb": round(kb), "size": list(img.size), "safe_area": safe}


# ---------------- 出图任务 ----------------
def _layer(mode, prompt, idea, request, out_base, hint=None):
    req = {"mode": mode, "prompt": prompt, "idea": idea, "request": request, "out_base": out_base, "size": 1024}
    if hint:
        req["fix_hint"] = hint
    r = subprocess.run(["python3", "layer_api.py"], cwd=GIFT_DIR, input=json.dumps(req), capture_output=True,
                       text=True, timeout=900)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        return {"ok": False, "error": (r.stderr or "出图进程没有返回结果")[-300:], "attempts": []}


def _prompts(tags, k, card_prompt):
    tone, hook = EN[tags["color_tone"]], EN[tags["hook_type"]]
    subj = "%s, %s, %s, polished mobile-game prop style, single object" % (EN[tags["subject"]], ANGLES[k % 4], tone)
    scene = "%s, %s, %s, %s, cinematic lighting" % (EN[tags["background"]], tone, hook, SCENE_VAR[k % 4])
    return subj, scene, (card_prompt or "")[:600]


def _job_set(jid, **kw):
    with _lock:
        JOBS.setdefault(jid, {}).update(kw)


def _job_log(job_id, text):
    with _lock:
        JOBS[job_id].setdefault("log", []).append({"t": time.strftime("%H:%M:%S"), "text": text})


def start(job_spec):
    """job_spec：workshop_submit 建好的记录。立即返回 job_id，后台出图。"""
    job_id = "JOB_" + uuid.uuid4().hex[:6]
    total = sum(len(b["outputs"]) for b in job_spec["bases"])
    _job_set(job_id, job_id=job_id, status="出图中", total=total, done=0, layers_done=0,
             layers_total=2 * len(job_spec["bases"]), started=time.time(), log=[], cost_yuan=0.0,
             suggestion_id=job_spec.get("suggestion_id"), bases=[b["base_id"] for b in job_spec["bases"]])
    with _lock:
        conn = db()
        conn.execute("INSERT INTO creative_jobs VALUES(?,?,?,?,?)",
                     (job_id, job_spec.get("suggestion_id"), json.dumps(job_spec, ensure_ascii=False), "出图中",
                      now_iso()))
        conn.commit()
        conn.close()
    threading.Thread(target=_run, args=(job_id, job_spec), daemon=True).start()
    return job_id


def _set_status(ids, status):
    with _lock:
        conn = db()
        conn.executemany("UPDATE assets SET status=? WHERE asset_id=?", [(status, i) for i in ids])
        conn.commit()
        conn.close()


def _run(job_id, spec, only_base=None, hint=None):
    try:
        langs = sorted({o["lang"] for b in spec["bases"] for o in b["outputs"]})
        if "loc" not in spec:
            _job_log(job_id, "本地化文案：%s" % "、".join(spec["copies"]))
            spec["loc"], spec["cta"], src = localize(spec["copies"], langs)
            _job_log(job_id, "文案本地化完成（%s）" % src)
            with _lock:
                conn = db()
                conn.execute("UPDATE creative_jobs SET spec=? WHERE job_id=?", (json.dumps(spec, ensure_ascii=False), job_id))
                conn.commit()
                conn.close()
        bases = [b for b in spec["bases"] if not only_base or b["base_id"] == only_base]

        def one_base(b):
            d = os.path.join(OUT, b["base_id"])
            os.makedirs(d, exist_ok=True)
            subj_p, scene_p, ctx = _prompts(spec["tags"], b["k"], spec.get("prompt"))
            _job_log(job_id, "%s：画背景层和主体层（gift-agent 模型链路）" % b["base_id"])
            with cf.ThreadPoolExecutor(2) as ex:
                fs = ex.submit(_layer, "subject", subj_p, "第 %d 版主体" % (b["k"] + 1), ctx, os.path.join(d, "subject"), hint)
                fb = ex.submit(_layer, "scene", scene_p, "第 %d 版背景" % (b["k"] + 1), ctx, os.path.join(d, "scene"), hint)
                rs, rb = fs.result(), fb.result()
            cost = (rs.get("price_yuan") or 0) + (rb.get("price_yuan") or 0)
            with _lock:
                JOBS[job_id]["layers_done"] += 2
                JOBS[job_id]["cost_yuan"] = round(JOBS[job_id]["cost_yuan"] + cost, 2)
            err = None if rs.get("ok") and rb.get("ok") else "；".join(
                "%s：%s" % (n, r.get("error") or "；".join(a.get("error", "") for a in r.get("attempts", [])))
                for n, r in (("主体", rs), ("背景", rb)) if not r.get("ok"))
            with _lock:
                conn = db()
                conn.execute("INSERT OR REPLACE INTO creative_layers VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (b["base_id"], job_id, rs.get("path"), rb.get("path"), rs.get("model_label"),
                              rb.get("model_label"), max(rs.get("total_secs") or 0, rb.get("total_secs") or 0), cost,
                              err, json.dumps({"subject": subj_p, "scene": scene_p}, ensure_ascii=False), now_iso()))
                conn.commit()
                conn.close()
            if err:
                _job_log(job_id, "%s：出图失败（%s）" % (b["base_id"], err[:120]))
                _set_status([b["base_id"]] + [o["asset_id"] for o in b["outputs"]], "出图失败")
                with _lock:
                    JOBS[job_id]["done"] += len(b["outputs"])
                return
            _job_log(job_id, "%s：两层完成（主体 %ss、背景 %ss），开始排版 %d 张" % (
                b["base_id"], rs.get("secs"), rb.get("secs"), len(b["outputs"])))
            _set_status([b["base_id"]], "已出图")
            rows = []
            for o in b["outputs"]:
                headline = spec["loc"][o["copy"]][o["lang"]]
                path = os.path.join(d, "%s.jpg" % o["asset_id"])
                qc = compose(rb["path"], rs["path"], headline, spec["cta"][o["lang"]], o["ratio"], o["lang"],
                             spec["tags"]["color_tone"], path)
                rows.append((o["asset_id"], b["base_id"], path, headline, spec["cta"][o["lang"]],
                             json.dumps(qc, ensure_ascii=False), now_iso(), None))
                with _lock:
                    JOBS[job_id]["done"] += 1
            with _lock:
                conn = db()
                conn.executemany("INSERT OR REPLACE INTO creative_files VALUES(?,?,?,?,?,?,?,?)", rows)
                for r in rows:
                    conn.execute("UPDATE assets SET status=? WHERE asset_id=?",
                                 ("待审核" if json.loads(r[5])["pass"] else "质检未过", r[0]))
                conn.commit()
                conn.close()
            bad = sum(1 for r in rows if not json.loads(r[5])["pass"])
            _job_log(job_id, "%s：排版完成，机器质检 %d 张通过、%d 张未过" % (b["base_id"], len(rows) - bad, bad))

        with cf.ThreadPoolExecutor(4) as ex:
            list(ex.map(one_base, bases))
        _job_set(job_id, status="已完成", secs=round(time.time() - JOBS[job_id]["started"], 1))
    except Exception as e:  # 任务出错不拖垮服务
        _job_log(job_id, "任务出错：%s" % e)
        _job_set(job_id, status="出错")
    with _lock:
        conn = db()
        conn.execute("UPDATE creative_jobs SET status=? WHERE job_id=?", (JOBS[job_id]["status"], job_id))
        conn.commit()
        conn.close()


def regenerate(base_id, hint=None):
    """驳回后重出一张底图（两层都重画），沿用原来的 Asset_ID 和文案。"""
    with _lock:
        conn = db()
        r = conn.execute("SELECT spec FROM creative_jobs WHERE spec LIKE ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                         ('%"' + base_id + '"%',)).fetchone()
        busy = conn.execute("SELECT status FROM assets WHERE asset_id=?", (base_id,)).fetchone()
        conn.close()
    if not r:
        raise ValueError("这张底图没有出图记录")
    if busy and busy["status"] == "出图中":
        raise ValueError("这张底图正在出图")
    spec = json.loads(r["spec"])
    b = [x for x in spec["bases"] if x["base_id"] == base_id][0]
    job_id = "JOB_" + uuid.uuid4().hex[:6]
    _job_set(job_id, job_id=job_id, status="出图中", total=len(b["outputs"]), done=0, layers_done=0, layers_total=2,
             started=time.time(), log=[], cost_yuan=0.0, suggestion_id=spec.get("suggestion_id"), bases=[base_id])
    with _lock:
        conn = db()
        conn.execute("INSERT INTO creative_jobs VALUES(?,?,?,?,?)",
                     (job_id, spec.get("suggestion_id"), json.dumps(spec, ensure_ascii=False), "出图中", now_iso()))
        conn.commit()
        conn.close()
    _set_status([base_id] + [o["asset_id"] for o in b["outputs"]], "出图中")
    threading.Thread(target=_run, args=(job_id, spec, base_id, hint), daemon=True).start()
    return job_id


def job_view(job_id):
    j = dict(JOBS.get(job_id) or {})
    if not j:
        conn = db()
        r = conn.execute("SELECT * FROM creative_jobs WHERE job_id=?", (job_id,)).fetchone()
        conn.close()
        if not r:
            raise ValueError("没有这个任务")
        spec = json.loads(r["spec"])
        j = {"job_id": job_id, "status": r["status"] if r["status"] != "出图中" else "已中断（服务重启）",
             "bases": [b["base_id"] for b in spec["bases"]], "log": [], "suggestion_id": r["suggestion_id"]}
    j["elapsed"] = round(time.time() - j["started"], 1) if j.get("started") else None
    j["gallery"] = gallery(j["bases"])
    return j


def gallery(base_ids):
    conn = db()
    try:
        out = []
        for bid in base_ids:
            l = conn.execute("SELECT * FROM creative_layers WHERE base_asset_id=?", (bid,)).fetchone()
            b = conn.execute("SELECT status FROM assets WHERE asset_id=?", (bid,)).fetchone()
            items = []
            for r in conn.execute("SELECT a.asset_id, a.aspect_ratio, a.language, a.copy_text, a.status, f.path, f.headline, "
                                  "f.qc, f.updated_at, f.review_note FROM assets a LEFT JOIN creative_files f ON f.asset_id=a.asset_id "
                                  "WHERE a.base_asset_id=? ORDER BY a.asset_id", (bid,)):
                d = dict(r)
                d["qc"] = json.loads(d["qc"]) if d["qc"] else None
                d["url"] = _url(d.pop("path"), d["updated_at"])
                items.append(d)
            out.append({"base_id": bid, "status": b["status"] if b else None,
                        "subject_url": _url(l["subject_path"], l["updated_at"]) if l else None,
                        "scene_url": _url(l["scene_path"], l["updated_at"]) if l else None,
                        "subject_model": l["subject_model"] if l else None, "scene_model": l["scene_model"] if l else None,
                        "secs": l["secs"] if l else None, "cost_yuan": l["cost_yuan"] if l else None,
                        "error": l["error"] if l else None, "items": items})
        return out
    finally:
        conn.close()


def _url(path, ver=None):
    if not path or not os.path.exists(path):
        return None
    rel = os.path.relpath(path, OUT)
    if rel.startswith(".."):
        return None
    return "/creatives/" + rel + ("?v=" + re.sub(r"\D", "", ver or "") if ver else "")


def review(asset_ids, approve, note=None):
    if not asset_ids:
        raise ValueError("没有选素材")
    if not approve and not note:
        raise ValueError("驳回要写原因")
    with _lock:
        conn = db()
        ok = 0
        for aid in asset_ids:
            r = conn.execute("SELECT status FROM assets WHERE asset_id=?", (aid,)).fetchone()
            if not r or r["status"] not in ("待审核", "质检未过", "已通过", "已驳回"):
                continue
            if approve and r["status"] == "质检未过":
                continue  # 机器质检没过的不能直接通过，要重出
            conn.execute("UPDATE assets SET status=? WHERE asset_id=?", ("已通过" if approve else "已驳回", aid))
            conn.execute("UPDATE creative_files SET review_note=? WHERE asset_id=?", (note, aid))
            ok += 1
        conn.commit()
        conn.close()
    return {"updated": ok, "skipped": len(asset_ids) - ok}


def recover_on_start():
    with _lock:
        conn = db()
        conn.execute("UPDATE creative_jobs SET status='已中断（服务重启）' WHERE status='出图中'")
        conn.execute("UPDATE assets SET status='出图失败' WHERE status='出图中'")
        conn.commit()
        conn.close()
