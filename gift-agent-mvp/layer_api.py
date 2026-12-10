"""给其他系统（如 adloop-mvp 买量素材工坊）调用的出图接口：复用本项目的模型链路，产出一层图。

用法：echo '{"mode": "subject", "prompt": "...", "out_base": "/abs/path/x"}' | python3 layer_api.py
- mode=subject：透明底主体（礼物/道具），裁到主体后放在 size×size 透明画布中央
- mode=scene：整幅场景背景，size×size，不透明
输出一行 JSON：{"ok", "path", "model", "secs", "price_yuan", "attempts"}
模型顺序：config.json 里可用的模型（选定的先试两次），全部失败返回 ok=false，不拿占位图冒充成品。
"""
import json
import os
import random
import re
import sys
import time

from PIL import Image

import imaging
import providers
from common import gen_models, model_by_id


def _hi_res_svg(svg_path, png_path, size):
    """矢量图按目标尺寸重新栅格化，避免 512 图放大发糊。"""
    with open(svg_path, encoding="utf-8") as f:
        svg = f.read()
    head, rest = svg.split(">", 1)
    head = re.sub(r'\s(width|height)="[^"]*"', "", head)
    head += ' width="%d" height="%d"' % (size, size)
    hi = svg_path.replace(".svg", "_hi.svg")
    with open(hi, "w", encoding="utf-8") as f:
        f.write(head + ">" + rest)
    imaging.svg_to_png(hi, png_path, size)
    return png_path


def make_layer(req):
    mode = req.get("mode", "subject")
    size = int(req.get("size", 1024))
    out_base = req["out_base"]
    os.makedirs(os.path.dirname(out_base), exist_ok=True)
    brief = {"request": req.get("request", ""), "style_guide": req.get("style", ""), "mode": mode}
    variant = {"idea": req.get("idea", ""), "prompt": req["prompt"], "fix_hint": req.get("fix_hint")}
    models = gen_models()
    first = model_by_id(req["model"]) if req.get("model") else (models[0] if models else None)
    chain = ([first] * 2 if first else []) + [m for m in models if not first or m["id"] != first["id"]]
    attempts = []
    for i, m in enumerate(chain):
        base = "%s_a%d" % (out_base, i + 1)
        try:
            raw, transparent, secs = providers.generate(m, variant, brief, base, random.randint(1, 10 ** 6))
            if os.path.exists(base + ".svg"):
                raw = _hi_res_svg(base + ".svg", base + "_hi.png", size)
            out = out_base + ".png"
            if mode == "scene":
                im = Image.open(raw).convert("RGB")
                s = min(im.size)
                im = im.crop(((im.width - s) // 2, (im.height - s) // 2, (im.width + s) // 2, (im.height + s) // 2))
                im.resize((size, size), Image.LANCZOS).save(out)
                info = {"size": [size, size]}
            else:
                src = raw
                if not transparent:
                    src = base + "_keyed.png"
                    imaging.chroma_key(raw, src)
                info = imaging.to_spec(src, out, {"width": size, "height": size, "margin": size // 32})
            attempts.append({"model": m["id"], "ok": True, "secs": secs})
            return {"ok": True, "path": out, "model": m["id"], "model_label": m.get("label"), "secs": secs,
                    "price_yuan": m.get("price_yuan", 0), "info": info, "attempts": attempts}
        except Exception as e:
            attempts.append({"model": m["id"], "ok": False, "error": str(e)[:200]})
    return {"ok": False, "path": None, "model": None, "secs": 0, "price_yuan": 0, "attempts": attempts,
            "error": "所有出图模型都失败了" if chain else "没有可用的出图模型"}


if __name__ == "__main__":
    t0 = time.time()
    try:
        res = make_layer(json.load(sys.stdin))
    except Exception as e:
        res = {"ok": False, "error": "参数错误：%s" % e, "attempts": []}
    res["total_secs"] = round(time.time() - t0, 1)
    print(json.dumps(res, ensure_ascii=False))
