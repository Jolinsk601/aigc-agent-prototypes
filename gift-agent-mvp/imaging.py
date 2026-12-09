"""图像处理：矢量转 PNG、绿幕抠图、规格化输出、确定性检查。"""
import io
import os
import shutil
import subprocess
import tempfile

from PIL import Image, ImageChops, ImageDraw, ImageFilter

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def svg_to_png(svg_path, png_path, size=512):
    r = subprocess.run(["sips", "-s", "format", "png", svg_path, "--out", png_path],
                       capture_output=True, timeout=60)
    if r.returncode == 0 and os.path.exists(png_path):
        return "sips"
    if os.path.exists(CHROME):
        prof = tempfile.mkdtemp(prefix="gift-svg-")
        try:
            subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                            "--default-background-color=00000000", "--window-size=%d,%d" % (size, size),
                            "--screenshot=" + png_path, "--user-data-dir=" + prof,
                            "file://" + svg_path], capture_output=True, timeout=60)
        finally:
            shutil.rmtree(prof, ignore_errors=True)
        if os.path.exists(png_path):
            return "chrome"
    raise RuntimeError("矢量图转 PNG 失败")


def chroma_key(src, dst):
    """把纯绿底抠成透明；返回背景像素占比（越高说明背景越干净、越好抠）。"""
    im = Image.open(src).convert("RGB")
    r, g, b = im.split()
    mx = ImageChops.lighter(r, b)
    diff = ImageChops.subtract(g, mx)  # 绿色比红/蓝高出多少
    # 高出 20 以下保留，高出 70 以上全透明，中间线性过渡
    alpha = diff.point(lambda v: 255 if v <= 20 else (0 if v >= 70 else int(255 * (70 - v) / 50)))
    # 去绿边：绿通道不超过红蓝中的较大值
    g2 = ImageChops.darker(g, ImageChops.add(mx, Image.new("L", im.size, 10)))
    out = Image.merge("RGBA", (r, g2, b, alpha.filter(ImageFilter.MinFilter(3))))
    out.save(dst)
    hist = alpha.histogram()
    return round(sum(hist[:16]) / float(im.size[0] * im.size[1]), 3)


def to_spec(src_rgba, dst, spec):
    """裁到主体、等比缩放、居中放到规格画布上。"""
    im = Image.open(src_rgba).convert("RGBA")
    raw_w, raw_h = im.size
    bbox = im.getchannel("A").point(lambda v: 255 if v > 24 else 0).getbbox()
    if not bbox:
        raise RuntimeError("图里没有主体（全透明）")
    touches = bbox[0] <= 2 or bbox[1] <= 2 or bbox[2] >= raw_w - 2 or bbox[3] >= raw_h - 2
    sub = im.crop(bbox)
    W, H, M = spec["width"], spec["height"], spec["margin"]
    scale = min((W - 2 * M) / sub.width, (H - 2 * M) / sub.height)
    sub = sub.resize((max(1, int(sub.width * scale)), max(1, int(sub.height * scale))), Image.LANCZOS)
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    canvas.alpha_composite(sub, ((W - sub.width) // 2, (H - sub.height) // 2))
    canvas.save(dst, optimize=True)
    a = canvas.getchannel("A").histogram()
    return {
        "touches_edge": bool(touches),
        "subject_ratio": round(sum(a[128:]) / float(W * H), 3),
        "file_kb": round(os.path.getsize(dst) / 1024, 1),
        "size": [W, H],
    }


def preview_jpeg(png_path, bg=(128, 128, 136)):
    """透明图垫灰底，给视觉质检看。"""
    im = Image.open(png_path).convert("RGBA")
    base = Image.new("RGBA", im.size, bg + (255,))
    base.alpha_composite(im)
    buf = io.BytesIO()
    base.convert("RGB").save(buf, "JPEG", quality=85)
    return buf.getvalue()


def placeholder(dst, text="生成失败"):
    im = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([96, 96, 416, 416], 40, fill=(200, 200, 210, 255), outline=(150, 150, 160, 255), width=6)
    d.line([160, 160, 352, 352], fill=(150, 150, 160, 255), width=10)
    d.line([352, 160, 160, 352], fill=(150, 150, 160, 255), width=10)
    im.save(dst)


def spec_check(path, spec):
    """测试环境自检：尺寸、透明通道、体积。"""
    im = Image.open(path)
    issues = []
    if list(im.size) != [spec["width"], spec["height"]]:
        issues.append("尺寸 %sx%s 不符合 %sx%s" % (im.size + (spec["width"], spec["height"])))
    if im.mode != "RGBA":
        issues.append("没有透明通道")
    else:
        corners = [im.getpixel(p)[3] for p in [(0, 0), (im.width - 1, 0), (0, im.height - 1), (im.width - 1, im.height - 1)]]
        if max(corners) > 0:
            issues.append("四角不透明，背景可能没抠干净")
    kb = os.path.getsize(path) / 1024
    if kb > spec["max_kb"]:
        issues.append("体积 %.0fKB 超过 %sKB" % (kb, spec["max_kb"]))
    return {"pass": not issues, "issues": issues, "file_kb": round(kb, 1)}
