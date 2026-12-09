"""出图模型适配。每个模型产出一张原图，返回 (原图路径, 是否已透明)。

新增模型只要在 config.json 里加一项，provider 选下面已有的一种；
openai_images 兼容火山方舟、OpenAI 等“图片生成”接口。
"""
import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import imaging
from common import chat, get_key

GREEN_SUFFIX = (", single centered object, live-stream virtual gift item, game prop style, "
                "isolated on a flat solid pure green (#00FF00) background, no shadow on the background, "
                "whole object fully visible with empty margin around it, no text, no watermark")

SVG_SYSTEM = """你是直播虚拟礼物的矢量插画师。只输出一段完整的 SVG 代码，不要解释、不要 markdown。
硬性要求：
- 根元素 <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512">
- 背景透明：不要铺满画布的底色矩形
- 画面中央只有一个礼物主体，占画面约 70%，四周至少留 30px 空白，主体不要被裁切
- 用渐变、高光、描边、小星光点缀，做出精致的游戏道具质感
- 不要出现任何文字；不要引用外部图片、字体或链接；不要 script、foreignObject
- 总长度不超过 9000 字符"""


class GenError(Exception):
    pass


def _clean_svg(text):
    m = re.search(r"<svg[\s\S]*?</svg>", text)
    if not m:
        raise GenError("模型没有返回 SVG")
    svg = m.group(0)
    svg = re.sub(r"<script[\s\S]*?</script>", "", svg, flags=re.I)
    svg = re.sub(r"<foreignObject[\s\S]*?</foreignObject>", "", svg, flags=re.I)
    svg = re.sub(r"<image\b[^>]*>", "", svg, flags=re.I)
    svg = re.sub(r"\son\w+\s*=\s*\"[^\"]*\"", "", svg, flags=re.I)
    svg = re.sub(r"(xlink:)?href\s*=\s*\"(https?:|javascript:)[^\"]*\"", "", svg, flags=re.I)
    if "xmlns=" not in svg[:200]:
        svg = svg.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    return svg


def gen_llm_svg(model, variant, brief, out_base, seed):
    user = ("礼物需求：%s\n这一版的创意：%s\n画面描述：%s\n统一风格要求：%s\n（变体编号 %s，和其他版本要有明显区别）"
            % (brief.get("request", ""), variant.get("idea", ""), variant.get("prompt", ""),
               brief.get("style_guide", ""), seed))
    if variant.get("fix_hint"):
        user += "\n上一次的问题，这次必须避免：" + variant["fix_hint"]
    text, meta = chat([{"role": "system", "content": SVG_SYSTEM}, {"role": "user", "content": user}],
                      max_tokens=24000, timeout=240)
    svg = _clean_svg(text)
    svg_path = out_base + ".svg"
    with open(svg_path, "w", encoding="utf-8") as f:
        f.write(svg)
    png = out_base + ".png"
    imaging.svg_to_png(svg_path, png)
    return png, True


def gen_openai_images(model, variant, brief, out_base, seed):
    key = get_key(model.get("key_env"), model.get("key_file"))
    if not key:
        raise GenError("没有配置 %s" % model.get("key_env"))
    body = {"model": model["model"], "prompt": variant["prompt"] + GREEN_SUFFIX,
            "size": model.get("size", "1024x1024"), "n": 1}
    if "ark." in model["base_url"]:
        body["response_format"] = "url"
        body["watermark"] = False
    req = urllib.request.Request(model["base_url"].rstrip("/") + "/images/generations",
                                 json.dumps(body).encode(), {"Authorization": "Bearer " + key,
                                                             "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        raise GenError("HTTP %s: %s" % (e.code, e.read()[:200].decode("utf-8", "replace")))
    item = (d.get("data") or [{}])[0]
    raw = out_base + ".src"
    if item.get("b64_json"):
        data = base64.b64decode(item["b64_json"])
    elif item.get("url"):
        with urllib.request.urlopen(item["url"], timeout=120) as r:
            data = r.read()
    else:
        raise GenError("接口没有返回图片")
    with open(raw, "wb") as f:
        f.write(data)
    return raw, False


def gen_pollinations(model, variant, brief, out_base, seed):
    url = "https://image.pollinations.ai/prompt/%s?width=512&height=512&nologo=true&seed=%s&model=%s" % (
        urllib.parse.quote(variant["prompt"] + GREEN_SUFFIX), seed, model.get("model", "sana"))
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
            ctype = r.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        raise GenError("HTTP %s（免费额度每 45 秒 1 张）" % e.code)
    if not ctype.startswith("image/"):
        raise GenError("没有返回图片")
    raw = out_base + ".src"
    with open(raw, "wb") as f:
        f.write(data)
    return raw, False


def gen_placeholder(model, variant, brief, out_base, seed):
    png = out_base + ".png"
    imaging.placeholder(png)
    return png, True


PROVIDERS = {
    "llm_svg": gen_llm_svg,
    "openai_images": gen_openai_images,
    "pollinations": gen_pollinations,
    "placeholder": gen_placeholder,
}


def generate(model, variant, brief, out_base, seed):
    fn = PROVIDERS.get(model["provider"])
    if not fn:
        raise GenError("未知的模型类型 %s" % model["provider"])
    t0 = time.time()
    path, transparent = fn(model, variant, brief, out_base, seed)
    return path, transparent, round(time.time() - t0, 1)
