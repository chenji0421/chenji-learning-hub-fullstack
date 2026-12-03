# -*- coding: utf-8 -*-
"""真实本地 OCR 验证（tesseract + poppler），不联网、不调用任何 AI API。

覆盖：
1. 普通图片 OCR（英文硬断言；若装了中文字体则报告中文识别字符数）；
2. 纯扫描 PDF（整页图片）逐页 OCR，保留页码；
3. 混合 PDF（第 1 页矢量文字 + 第 2 页扫描图），文字页直接提取、图片页 OCR。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="chl_ocr_"))
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/t.db"
os.environ["DATA_DIR"] = str(TMP)
os.environ["AI_ENABLED"] = "false"
os.environ["INGEST_OCR_ENABLED"] = "true"
os.environ["INGEST_OCR_LANG"] = "chi_sim+eng"
os.environ["INGEST_OCR_MAX_PAGES"] = "10"
os.environ["INGEST_OCR_DPI"] = "200"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "backend"))

from app.services import parsing  # noqa: E402

CJK_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]


def _font(size):
    from PIL import ImageFont

    for path in CJK_FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size), True
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size), False
    except TypeError:
        return ImageFont.load_default(), False


def _make_image(path: Path, with_cn: bool):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (1000, 260), "white")
    draw = ImageDraw.Draw(img)
    font, cjk = _font(64)
    draw.text((30, 30), "HELLO OCR 12345", fill="black", font=font)
    if with_cn and cjk:
        draw.text((30, 140), "中文识别测试", fill="black", font=font)
    img.save(path)
    return cjk


def main() -> int:
    ok, reason = parsing.ocr_availability()
    print("ocr availability:", ok, reason)
    if not ok:
        print("FAIL: 本地 OCR 不可用：" + reason)
        return 2

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        from reportlab.lib.utils import ImageReader
    except ImportError:
        print("FAIL: 缺少 reportlab（CI 需要安装）")
        return 2

    result = {}

    # 1) 普通图片
    img_path = TMP / "sample.png"
    cjk = _make_image(img_path, with_cn=True)
    r1 = parsing.parse_file(img_path, "png")
    text1 = r1.text.upper()
    print("image status:", r1.status, "| text:", r1.text[:80].replace("\n", " "))
    if "HELLO" not in text1 or "12345" not in text1:
        print("FAIL: 图片 OCR 未识别出英文测试文字")
        return 1
    cn_chars = sum(1 for ch in r1.text if "一" <= ch <= "鿿")
    result["image"] = {"status": r1.status, "cn_chars": cn_chars, "cjk_font": cjk}

    # 2) 纯扫描 PDF（整页图片）
    scanned_pdf = TMP / "scanned.pdf"
    c = canvas.Canvas(str(scanned_pdf), pagesize=A4)
    c.drawImage(ImageReader(str(img_path)), 60, 500, width=480, height=125)
    c.showPage()
    c.save()
    r2 = parsing.parse_file(scanned_pdf, "pdf")
    print("scanned pdf status:", r2.status, "| note:", r2.note)
    pages2 = [s.page for s in r2.segments]
    if "HELLO" not in r2.text.upper() or pages2 != [1]:
        print("FAIL: 扫描 PDF 未按页 OCR 出文字，pages=", pages2)
        return 1
    result["scanned_pdf"] = {"status": r2.status, "pages": pages2, "note": r2.note}

    # 3) 混合 PDF：第 1 页矢量文字，第 2 页图片
    mixed_pdf = TMP / "mixed.pdf"
    c = canvas.Canvas(str(mixed_pdf), pagesize=A4)
    c.setFont("Helvetica", 24)
    c.drawString(72, 760, "PAGE ONE VECTOR TEXT")
    c.showPage()
    c.drawImage(ImageReader(str(img_path)), 60, 500, width=480, height=125)
    c.showPage()
    c.save()
    r3 = parsing.parse_file(mixed_pdf, "pdf")
    print("mixed pdf status:", r3.status, "| note:", r3.note)
    print("mixed pages:", [(s.page, s.text[:30].replace('\n', ' ')) for s in r3.segments])
    pages3 = [s.page for s in r3.segments]
    if pages3 != [1, 2]:
        print("FAIL: 混合 PDF 页码丢失，pages=", pages3)
        return 1
    joined = r3.text.upper()
    if "PAGE ONE" not in joined or "HELLO" not in joined:
        print("FAIL: 混合 PDF 未同时得到矢量文字与扫描页 OCR 结果")
        return 1
    result["mixed_pdf"] = {"status": r3.status, "pages": pages3, "note": r3.note}

    print("RESULT:", json.dumps(result, ensure_ascii=False))
    print("OCR_PROBE_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
